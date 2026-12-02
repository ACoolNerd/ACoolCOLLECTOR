"""Seed the catalog with canonical items, market history, graded certs and dev API keys.

    python -m app.workers.seed_catalog              # live pulls + curated samples (keeps existing data)
    python -m app.workers.seed_catalog --reset      # drop & recreate all tables first
    python -m app.workers.seed_catalog --offline    # curated samples only, no network

Live sources (free, no auth): Pokemon TCG API and Scryfall. If either is unreachable, the curated
offline fallback for that category is used instead so every endpoint still returns rich data.

NOTE: canonical card metadata comes from the live APIs / curated list, but the MarketSale history is
SYNTHETIC (seeded random walk around a realistic base price, with a few injected shill-bid / lowball
outliers). Items record this in attributes["sales_history"] = "synthetic_seed". Replace it with real
comps via app.workers.sync_market or POST /v1/admin/ingest/sale.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import math
import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from PIL import Image, ImageDraw
from sqlalchemy import delete

from app.config import get_settings
from app.database import Base, get_engine, get_sessionmaker, init_db
from app.models import ApiKey, CollectibleItem, GradedCert, MarketSale
from app.security import TIER_LIMITS, hash_key
from app.services.vision import get_image_embedding

log = logging.getLogger("seed_catalog")

NAMESPACE = uuid.UUID("6f1c0b9e-0a11-4c11-9c0e-ac001c011ec7")
POKEMON_URL = "https://api.pokemontcg.io/v2/cards?pageSize=25"
SCRYFALL_URL = "https://api.scryfall.com/cards/search?q=is:commander+usd>20&order=usd&dir=desc"
HEADERS = {"User-Agent": "OmniCardSeeder/0.1", "Accept": "application/json"}


def item_id_for(slug: str) -> str:
    """Deterministic UUID for curated items so tests / docs can reference them."""
    return str(uuid.uuid5(NAMESPACE, slug))


@dataclass
class SeedItem:
    slug: str
    category: str
    name: str
    franchise_or_sport: str | None
    set_name: str | None
    release_year: int | None
    card_number: str | None
    variant_or_parallel: str | None
    prices: dict[str, float]  # grade -> base price USD (today)
    trend_90d: float = 0.0  # e.g. 0.20 => +20% over the last 90 days
    attributes: dict = field(default_factory=dict)
    reference_image_url: str | None = None
    source: str = "ebay"

    @property
    def id(self) -> str:
        return item_id_for(self.slug)


# --------------------------------------------------------------------------- curated sample catalog

CURATED: list[SeedItem] = [
    # One Piece TCG
    SeedItem("op05-119-luffy-manga", "one_piece", "Monkey.D.Luffy", "One Piece", "Awakening of the New Era", 2023,
             "OP05-119", "Manga Rare", {"RAW_NM": 1250, "PSA_9": 1450, "PSA_10": 2600, "BGS_9.5": 2100}, 0.18,
             {"rarity": "SEC", "language": "EN"}),
    SeedItem("op05-119-luffy-sec", "one_piece", "Monkey.D.Luffy", "One Piece", "Awakening of the New Era", 2023,
             "OP05-119", None, {"RAW_NM": 32, "PSA_10": 120}, -0.06, {"rarity": "SEC", "language": "EN"}),
    SeedItem("op01-120-shanks-manga", "one_piece", "Shanks", "One Piece", "Romance Dawn", 2022,
             "OP01-120", "Manga Rare", {"RAW_NM": 560, "PSA_9": 640, "PSA_10": 1150}, 0.09,
             {"rarity": "SEC", "language": "EN"}),
    SeedItem("st01-012-luffy", "one_piece", "Monkey.D.Luffy", "One Piece", "Straw Hat Crew Starter Deck", 2022,
             "ST01-012", None, {"RAW_NM": 4, "PSA_10": 45}, 0.0, {"rarity": "SR", "language": "EN"}),
    SeedItem("op05-booster-box", "sealed", "Awakening of the New Era Booster Box", "One Piece",
             "Awakening of the New Era", 2023, "OP-05", None, {"SEALED": 245}, 0.12, {"packs": 24}),
    # Sports
    SeedItem("2018-prizm-doncic-silver-280", "sports", "Luka Doncic", "Basketball", "Prizm", 2018, "280",
             "Silver Prizm", {"RAW_NM": 420, "PSA_9": 520, "PSA_10": 1850, "BGS_9.5": 1100}, -0.11,
             {"rookie": True, "manufacturer": "Panini"}),
    SeedItem("2018-prizm-doncic-280", "sports", "Luka Doncic", "Basketball", "Prizm", 2018, "280", None,
             {"RAW_NM": 38, "PSA_9": 70, "PSA_10": 240}, -0.08, {"rookie": True, "manufacturer": "Panini"}),
    SeedItem("1986-fleer-jordan-57", "sports", "Michael Jordan", "Basketball", "Fleer", 1986, "57", None,
             {"RAW_NM": 2600, "PSA_9": 8200, "PSA_10": 205000, "BGS_9.5": 24000, "SGC_10": 90000}, 0.04,
             {"rookie": True, "manufacturer": "Fleer"}),
    SeedItem("2024-prizm-racing-larson-silver", "sports", "Kyle Larson", "NASCAR", "Prizm Racing", 2024, "1",
             "Silver Prizm", {"RAW_NM": 14, "PSA_10": 85}, 0.07, {"manufacturer": "Panini"}),
    SeedItem("2023-24-prizm-bkb-hobby", "sealed", "2023-24 Prizm Basketball Hobby Box", "Basketball", "Prizm",
             2023, None, None, {"SEALED": 1050}, 0.05, {"packs": 12}),
    # Fallbacks for the live sources (used when the APIs are unreachable)
    SeedItem("base1-4-charizard", "pokemon", "Charizard", "Pokemon", "Base", 1999, "4/102", "Holo",
             {"RAW_NM": 480, "PSA_9": 2300, "PSA_10": 9500, "CGC_10": 6200}, 0.03, {"rarity": "Rare Holo"},
             source="tcgplayer"),
    SeedItem("swsh7-215-umbreon-vmax", "pokemon", "Umbreon VMAX", "Pokemon", "Evolving Skies", 2021, "215/203",
             "Alternate Art", {"RAW_NM": 1550, "PSA_9": 1700, "PSA_10": 3300}, 0.10, {"rarity": "Rare Secret"},
             source="tcgplayer"),
    SeedItem("ltr-246-the-one-ring", "mtg", "The One Ring", "Magic: The Gathering",
             "The Lord of the Rings: Tales of Middle-earth", 2023, "246", None, {"RAW_NM": 70, "PSA_10": 210}, -0.04,
             {"rarity": "mythic"}, source="scryfall"),
    SeedItem("lob-001-blue-eyes", "yugioh", "Blue-Eyes White Dragon", "Yu-Gi-Oh!", "Legend of Blue Eyes White Dragon",
             2002, "LOB-001", "1st Edition", {"RAW_NM": 900, "PSA_9": 2400, "PSA_10": 9000}, 0.02,
             {"rarity": "Ultra Rare"}),
    SeedItem("lorcana-elsa-enchanted-207", "lorcana", "Elsa - Spirit of Winter", "Disney Lorcana", "The First Chapter",
             2023, "207/204", "Enchanted", {"RAW_NM": 640, "PSA_10": 1500}, -0.15, {"rarity": "Enchanted"}),
]

CURATED_CERTS = [
    # cert_key parts, grade, pop_higher, pop_same, item slug
    ("PSA", "84920192", "10", 0, 312, "op05-119-luffy-manga"),
    ("PSA", "71234567", "10", 0, 2210, "2018-prizm-doncic-silver-280"),
    ("PSA", "65432109", "9", 318, 9045, "1986-fleer-jordan-57"),
    ("BGS", "0012345678", "9.5", 31, 1210, "1986-fleer-jordan-57"),
    ("CGC", "4012345001", "10", 0, 52, "base1-4-charizard"),
    ("SGC", "1234567", "10", 0, 4, "1986-fleer-jordan-57"),
]

DEV_KEYS = [("dev-sandbox-key", "dev-sandbox", "free"), ("omni-pro-demo-key", "demo-pro", "pro")]


# --------------------------------------------------------------------------- synthetic history + images


def synthetic_sales(item: SeedItem, now: datetime) -> list[MarketSale]:
    rng = random.Random(item.slug)
    out: list[MarketSale] = []
    primary = "SEALED" if "SEALED" in item.prices else "RAW_NM"
    for grade, base in item.prices.items():
        n = 26 if grade == primary else 12
        for _ in range(n):
            days_ago = rng.uniform(0, 90)
            drift = 1.0 - item.trend_90d * (days_ago / 90.0)  # older sales sit lower for positive trends
            price = base * drift * math.exp(rng.gauss(0, 0.07))
            out.append(_sale(item, grade, price, now - timedelta(days=days_ago, minutes=rng.randint(0, 1440))))
        if grade == primary:  # inject one shill bid and one lowball misprice
            out.append(_sale(item, grade, base * 3.6, now - timedelta(days=rng.uniform(1, 20)), "[SHILL?]"))
            out.append(_sale(item, grade, base * 0.28, now - timedelta(days=rng.uniform(1, 20)), "[DAMAGED?]"))
    return out


def _sale(item: SeedItem, grade: str, price: float, when: datetime, tag: str = "") -> MarketSale:
    label = {"RAW_NM": "NM", "SEALED": "Factory Sealed"}.get(grade, grade.replace("_", " "))
    title = " ".join(
        str(p) for p in (item.release_year, item.set_name, item.name, item.variant_or_parallel,
                         f"#{item.card_number}" if item.card_number else None, label, tag) if p
    )
    return MarketSale(item_id=item.id, source=item.source, condition_or_grade=grade, price_usd=round(price, 2),
                      sold_at=when, listing_title=title, external_url=None)


def synthetic_card_image(seed: str) -> bytes:
    """Deterministic 'card art' used for embeddings when no reference image can be downloaded."""
    rng = random.Random(seed)
    img = Image.new("RGB", (245, 342), tuple(rng.randint(0, 255) for _ in range(3)))
    draw = ImageDraw.Draw(img)
    for _ in range(8):
        x0, y0 = rng.randint(0, 200), rng.randint(0, 300)
        draw.rectangle([x0, y0, x0 + rng.randint(20, 120), y0 + rng.randint(20, 160)],
                       fill=tuple(rng.randint(0, 255) for _ in range(3)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- live sources


def _year(date_str: str | None) -> int | None:
    try:
        return int((date_str or "")[:4])
    except ValueError:
        return None


async def fetch_pokemon(client: httpx.AsyncClient) -> list[SeedItem]:
    headers = dict(HEADERS)
    if key := get_settings().pokemontcg_api_key:
        headers["X-Api-Key"] = key
    r = await client.get(POKEMON_URL, headers=headers)
    r.raise_for_status()
    items = []
    for c in r.json().get("data", []):
        prices = (c.get("tcgplayer") or {}).get("prices") or {}
        market = next((p.get("market") or p.get("mid") for p in prices.values() if p.get("market") or p.get("mid")), None)
        base = float(market or 2.0)
        items.append(SeedItem(
            f"ptcg-{c['id']}", "pokemon", c["name"], "Pokemon", (c.get("set") or {}).get("name"),
            _year((c.get("set") or {}).get("releaseDate", "").replace("/", "-")),
            f"{c.get('number')}/{(c.get('set') or {}).get('printedTotal')}" if c.get("number") else None,
            next(iter(prices), None),
            {"RAW_NM": base, "PSA_10": round(base * 6 + 20, 2)},
            random.Random(c["id"]).uniform(-0.15, 0.2),
            {"ptcg_id": c["id"], "rarity": c.get("rarity"), "tcgplayer_url": (c.get("tcgplayer") or {}).get("url")},
            (c.get("images") or {}).get("large"),
            source="tcgplayer",
        ))
    return items


async def fetch_scryfall(client: httpx.AsyncClient) -> list[SeedItem]:
    r = await client.get(SCRYFALL_URL, headers=HEADERS)
    r.raise_for_status()
    items = []
    for c in r.json().get("data", [])[:25]:
        usd = float((c.get("prices") or {}).get("usd") or 20.0)
        img = (c.get("image_uris") or {}).get("normal") or ((c.get("card_faces") or [{}])[0].get("image_uris") or {}).get("normal")
        items.append(SeedItem(
            f"scry-{c['id']}", "mtg", c["name"], "Magic: The Gathering", c.get("set_name"), _year(c.get("released_at")),
            c.get("collector_number"), "Foil" if c.get("foil") and not c.get("nonfoil") else None,
            {"RAW_NM": usd, "PSA_10": round(usd * 3.5 + 25, 2)},
            random.Random(c["id"]).uniform(-0.15, 0.2),
            {"scryfall_id": c["id"], "rarity": c.get("rarity"), "set_code": c.get("set")},
            img,
            source="scryfall",
        ))
    return items


async def _download(client: httpx.AsyncClient, url: str) -> bytes | None:
    try:
        r = await client.get(url, headers={"User-Agent": HEADERS["User-Agent"]})
        r.raise_for_status()
        return r.content
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- main


async def seed_database(offline: bool = False, reset: bool = False, download_images: bool = True,
                        now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    settings = get_settings()
    if reset:
        async with get_engine().begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await init_db()

    catalog = list(CURATED)
    live = {"pokemon": 0, "mtg": 0}
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        if not offline:
            for cat, fetch in (("pokemon", fetch_pokemon), ("mtg", fetch_scryfall)):
                try:
                    fetched = await fetch(client)
                    catalog.extend(fetched)
                    live[cat] = len(fetched)
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s live fetch failed (%s); curated fallback items used", cat, exc)

        sm = get_sessionmaker()
        async with sm() as session:
            ids = [i.id for i in catalog]
            await session.execute(delete(MarketSale).where(MarketSale.item_id.in_(ids)))
            await session.execute(delete(GradedCert).where(GradedCert.item_id.in_(ids)))
            await session.execute(delete(CollectibleItem).where(CollectibleItem.id.in_(ids)))
            n_sales = 0
            for it in catalog:
                img_bytes = None
                if it.reference_image_url and download_images and not offline:
                    img_bytes = await _download(client, it.reference_image_url)
                emb = get_image_embedding(img_bytes or synthetic_card_image(it.slug))
                session.add(CollectibleItem(
                    id=it.id, category=it.category, franchise_or_sport=it.franchise_or_sport, set_name=it.set_name,
                    release_year=it.release_year, name=it.name, card_number=it.card_number,
                    variant_or_parallel=it.variant_or_parallel,
                    attributes={**it.attributes, "sales_history": "synthetic_seed",
                                "embedding_source": "reference_image" if img_bytes else "synthetic_image"},
                    reference_image_url=it.reference_image_url, image_embedding=emb, created_at=now,
                ))
                await session.flush()
                sales = synthetic_sales(it, now)
                session.add_all(sales)
                n_sales += len(sales)

            for grader, num, grade, higher, same, slug in CURATED_CERTS:
                session.add(GradedCert(cert_key=f"{grader}:{num}", grader=grader, cert_number=num, grade=grade,
                                       pop_higher=higher, pop_same=same, item_id=item_id_for(slug)))

            if settings.environment != "production":
                for raw, owner, tier in DEV_KEYS:
                    await session.merge(ApiKey(key_hash=hash_key(raw), owner_name=owner, tier=tier,
                                               daily_limit=TIER_LIMITS[tier], is_active=True))
            await session.commit()

    summary = {"items": len(catalog), "sales": n_sales, "certs": len(CURATED_CERTS), "live_pokemon": live["pokemon"],
               "live_scryfall": live["mtg"]}
    log.info("Seed complete: %s", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the OmniCard catalog")
    parser.add_argument("--offline", action="store_true", help="Skip live API pulls")
    parser.add_argument("--reset", action="store_true", help="Drop and recreate all tables first")
    parser.add_argument("--no-images", action="store_true", help="Don't download reference images for embeddings")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    summary = asyncio.run(seed_database(offline=args.offline, reset=args.reset, download_images=not args.no_images))
    print(summary)


if __name__ == "__main__":
    main()
