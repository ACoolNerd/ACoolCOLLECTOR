"""Market data sync worker.

    python -m app.workers.sync_market scryfall          # daily Scryfall price snapshot for MTG items
    python -m app.workers.sync_market ebay --limit 50   # eBay comps for the catalog
    python -m app.workers.sync_market all

eBay
  * OAuth2 client-credentials token (cached until expiry) from EBAY_CLIENT_ID / EBAY_CLIENT_SECRET.
  * SOLD comps: Marketplace Insights API (/buy/marketplace_insights/v1_beta/item_sales/search). This API is
    restricted — your eBay app must be approved for it. Sold comps are written to MarketSale.
  * ACTIVE listings: Browse API (/buy/browse/v1/item_summary/search). Asking prices are NOT sales, so they
    are reported (ask depth / lowest ask) but never written to MarketSale, keeping FMV sales-only.
  * Every title is run through the normalizer; lots, repacks and grade mismatches are dropped.

Scryfall
  * For items with attributes.scryfall_id, fetches /cards/{id} and records today's `usd` price as a
    RAW_NM MarketSale from source "scryfall" (one per item per day, idempotent).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import and_, select

from app.config import get_settings
from app.database import get_sessionmaker, init_db
from app.models import CollectibleItem, MarketSale
from app.security import kv
from app.services.normalizer import parse_listing_title

log = logging.getLogger("sync_market")

EBAY_API = "https://api.ebay.com"
EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
EBAY_INSIGHTS_SCOPE = "https://api.ebay.com/oauth/api_scope/buy.marketplace.insights"
SCRYFALL_API = "https://api.scryfall.com"
HEADERS = {"User-Agent": "OmniCardSync/0.1", "Accept": "application/json"}


# --------------------------------------------------------------------------- eBay


@dataclass
class _Token:
    value: str
    expires_at: float


class EbayClient:
    def __init__(self, client: httpx.AsyncClient, client_id: str, client_secret: str) -> None:
        self.client = client
        self.client_id = client_id
        self.client_secret = client_secret
        self._tokens: dict[str, _Token] = {}

    async def token(self, scope: str = EBAY_SCOPE) -> str:
        cached = self._tokens.get(scope)
        if cached and cached.expires_at - 60 > time.time():
            return cached.value
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        r = await self.client.post(
            f"{EBAY_API}/identity/v1/oauth2/token",
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials", "scope": scope},
        )
        r.raise_for_status()
        body = r.json()
        self._tokens[scope] = _Token(body["access_token"], time.time() + int(body.get("expires_in", 7200)))
        return body["access_token"]

    async def _get(self, path: str, params: dict, scope: str) -> dict:
        r = await self.client.get(
            f"{EBAY_API}{path}", params=params,
            headers={"Authorization": f"Bearer {await self.token(scope)}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
        )
        r.raise_for_status()
        return r.json()

    async def sold_comps(self, query: str, limit: int = 50) -> list[dict]:
        data = await self._get("/buy/marketplace_insights/v1_beta/item_sales/search",
                               {"q": query, "limit": limit, "category_ids": "183454,261328,212"}, EBAY_INSIGHTS_SCOPE)
        return data.get("itemSales", [])

    async def active_listings(self, query: str, limit: int = 50) -> list[dict]:
        data = await self._get("/buy/browse/v1/item_summary/search",
                               {"q": query, "limit": limit, "filter": "buyingOptions:{FIXED_PRICE}"}, EBAY_SCOPE)
        return data.get("itemSummaries", [])


def _query_for(item: CollectibleItem) -> str:
    parts = [str(item.release_year or ""), item.set_name or "", item.name, item.variant_or_parallel or "",
             item.card_number or ""]
    return " ".join(p for p in parts if p).strip()


async def sync_ebay(limit_items: int = 50, category: str | None = None) -> dict:
    settings = get_settings()
    if not (settings.ebay_client_id and settings.ebay_client_secret):
        log.warning("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET not set; skipping eBay sync")
        return {"skipped": "missing eBay credentials"}

    stats = {"items": 0, "sold_inserted": 0, "sold_rejected": 0, "active_seen": 0, "insights_available": True}
    sm = get_sessionmaker()
    async with httpx.AsyncClient(timeout=30.0) as http, sm() as session:
        ebay = EbayClient(http, settings.ebay_client_id, settings.ebay_client_secret)
        stmt = select(CollectibleItem).order_by(CollectibleItem.created_at).limit(limit_items)
        if category:
            stmt = stmt.where(CollectibleItem.category == category)
        for item in (await session.execute(stmt)).scalars():
            stats["items"] += 1
            q = _query_for(item)
            if stats["insights_available"]:
                try:
                    for sale in await ebay.sold_comps(q):
                        title = sale.get("title", "")
                        parsed = await parse_listing_title(title)
                        if parsed.is_lot or parsed.is_repack:
                            stats["sold_rejected"] += 1
                            continue
                        if item.card_number and parsed.card_number and parsed.card_number.upper() != item.card_number.upper():
                            stats["sold_rejected"] += 1
                            continue
                        price = float((sale.get("lastSoldPrice") or {}).get("value") or 0)
                        sold_at = sale.get("lastSoldDate")
                        if price <= 0 or not sold_at:
                            continue
                        when = datetime.fromisoformat(sold_at.replace("Z", "+00:00"))
                        url = sale.get("itemWebUrl")
                        dup = await session.execute(select(MarketSale.id).where(and_(
                            MarketSale.item_id == item.id, MarketSale.external_url == url, MarketSale.sold_at == when)))
                        if url and dup.first():
                            continue
                        session.add(MarketSale(item_id=item.id, source="ebay", condition_or_grade=parsed.condition_or_grade,
                                               price_usd=price, sold_at=when, listing_title=title, external_url=url))
                        stats["sold_inserted"] += 1
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (401, 403):
                        log.warning("Marketplace Insights not authorized for this eBay app; sold sync disabled")
                        stats["insights_available"] = False
                    else:
                        log.warning("eBay sold search failed for %s: %s", q, exc)
            try:
                active = await ebay.active_listings(q)
                stats["active_seen"] += len(active)
                asks = [float(a["price"]["value"]) for a in active if (a.get("price") or {}).get("value")]
                if asks:
                    log.info("%s — %d active asks, lowest $%.2f", q, len(asks), min(asks))
            except httpx.HTTPError as exc:
                log.warning("eBay browse failed for %s: %s", q, exc)
            await session.commit()
            await kv.delete_prefix(f"valuation:{item.id}:")
    return stats


# --------------------------------------------------------------------------- Scryfall


async def sync_scryfall() -> dict:
    stats = {"items": 0, "inserted": 0, "skipped_today": 0, "errors": 0}
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    sm = get_sessionmaker()
    async with httpx.AsyncClient(timeout=20.0, headers=HEADERS) as http, sm() as session:
        items = (await session.execute(select(CollectibleItem).where(CollectibleItem.category == "mtg"))).scalars().all()
        for item in items:
            sid = (item.attributes or {}).get("scryfall_id")
            if not sid:
                continue
            stats["items"] += 1
            exists = await session.execute(select(MarketSale.id).where(and_(
                MarketSale.item_id == item.id, MarketSale.source == "scryfall",
                MarketSale.sold_at >= today, MarketSale.sold_at < today + timedelta(days=1))))
            if exists.first():
                stats["skipped_today"] += 1
                continue
            try:
                r = await http.get(f"{SCRYFALL_API}/cards/{sid}")
                r.raise_for_status()
                card = r.json()
                usd = (card.get("prices") or {}).get("usd")
                if usd:
                    session.add(MarketSale(item_id=item.id, source="scryfall", condition_or_grade="RAW_NM",
                                           price_usd=float(usd), sold_at=datetime.now(UTC),
                                           listing_title=f"Scryfall daily price: {card.get('name')} ({card.get('set')})",
                                           external_url=card.get("scryfall_uri")))
                    stats["inserted"] += 1
            except httpx.HTTPError as exc:
                stats["errors"] += 1
                log.warning("Scryfall fetch failed for %s: %s", sid, exc)
            await asyncio.sleep(0.1)  # Scryfall asks for 50-100ms between requests
        await session.commit()
        for item in items:
            await kv.delete_prefix(f"valuation:{item.id}:")
    return stats


async def run(target: str, limit: int, category: str | None) -> dict:
    await init_db()
    out: dict = {}
    if target in ("scryfall", "all"):
        out["scryfall"] = await sync_scryfall()
    if target in ("ebay", "all"):
        out["ebay"] = await sync_ebay(limit, category)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync market comps")
    parser.add_argument("target", choices=["ebay", "scryfall", "all"])
    parser.add_argument("--limit", type=int, default=50, help="Max catalog items to sync from eBay")
    parser.add_argument("--category", default=None, help="Restrict eBay sync to one category")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    print(asyncio.run(run(args.target, args.limit, args.category)))


if __name__ == "__main__":
    main()
