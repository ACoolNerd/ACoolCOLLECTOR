"""End-to-end verification against an isolated SQLite database (no Docker, Redis or network needed)."""

import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

_DB = Path(tempfile.gettempdir()) / f"omnicard_test_{os.getpid()}.db"
os.environ.update(
    DATABASE_URL=f"sqlite+aiosqlite:///{_DB}",
    REDIS_URL="redis://127.0.0.1:1/0",  # unreachable on purpose -> in-memory fallback
    ENVIRONMENT="test",
    VISION_MODE="fallback",
    OPENAI_API_KEY="",
    MASTER_ADMIN_KEY="test-admin-key",
)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastmcp import Client  # noqa: E402

from app.database import get_sessionmaker  # noqa: E402
from app.main import app, mcp  # noqa: E402
from app.models import ApiKey  # noqa: E402
from app.security import hash_key  # noqa: E402
from app.services.normalizer import parse_title_regex  # noqa: E402
from app.services.pricing import calculate_fmv  # noqa: E402
from app.workers.seed_catalog import item_id_for, seed_database, synthetic_card_image  # noqa: E402

LUFFY_MANGA = item_id_for("op05-119-luffy-manga")
LUFFY_SEC = item_id_for("op05-119-luffy-sec")
DONCIC_SILVER = item_id_for("2018-prizm-doncic-silver-280")
DONCIC_BASE = item_id_for("2018-prizm-doncic-280")
JORDAN = item_id_for("1986-fleer-jordan-57")
SANDBOX = {"X-API-Key": "dev-sandbox-key"}
ADMIN = {"X-API-Key": "test-admin-key"}

EXPECTED_OPS = {
    "get_health", "get_llms_txt", "search_collectibles", "match_raw_title", "get_item_valuation",
    "batch_valuate_items", "lookup_graded_cert", "identify_card_image", "get_market_movers", "ingest_market_sale",
}


@pytest.fixture(scope="session")
async def client():
    summary = await seed_database(offline=True, reset=True, download_images=False)
    assert summary["items"] >= 15 and summary["sales"] > 300
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    _DB.unlink(missing_ok=True)


# --------------------------------------------------------------------------- system / discovery


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["database"].startswith("ok")
    assert "fallback" in body["redis"]
    assert body["llm_normalizer"] == "regex"


async def test_llms_txt(client):
    r = await client.get("/llms.txt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    for needle in ("/openapi.json", "/mcp/", "search_collectibles", "PSA_10", "one_piece", "X-API-Key"):
        assert needle in r.text


async def test_openapi_schema_is_valid_and_mcp_ready(client):
    spec = (await client.get("/openapi.json")).json()
    assert spec["openapi"].startswith("3.1")
    ops = [op for path in spec["paths"].values() for op in path.values()]
    op_ids = [op["operationId"] for op in ops]
    assert len(op_ids) == len(set(op_ids)), "operation_ids must be unique"
    assert set(op_ids) == EXPECTED_OPS
    assert all(op.get("tags") for op in ops), "every route needs tags"
    assert "APIKeyHeader" in spec["components"]["securitySchemes"]
    fields = spec["components"]["schemas"]["CollectibleOut"]["properties"]
    assert all("description" in f for f in fields.values())


# --------------------------------------------------------------------------- search


async def test_search_by_query(client):
    r = await client.get("/v1/collectibles/search", params={"q": "Doncic"}, headers=SANDBOX)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2
    assert {i["id"] for i in body["results"]} == {DONCIC_SILVER, DONCIC_BASE}
    assert r.headers["X-RateLimit-Tier"] == "free"


async def test_search_by_category_and_filters(client):
    r = await client.get("/v1/collectibles/search", params={"category": "one_piece"}, headers=SANDBOX)
    results = r.json()["results"]
    assert results and all(i["category"] == "one_piece" for i in results)

    r = await client.get("/v1/collectibles/search", params={"card_number": "op05-119"}, headers=SANDBOX)
    assert {i["id"] for i in r.json()["results"]} == {LUFFY_MANGA, LUFFY_SEC}

    r = await client.get("/v1/collectibles/search", params={"set_name": "fleer", "year": 1986}, headers=SANDBOX)
    assert [i["id"] for i in r.json()["results"]] == [JORDAN]

    r = await client.get("/v1/collectibles/search", params={"limit": 3, "offset": 0}, headers=SANDBOX)
    assert len(r.json()["results"]) == 3 and r.json()["total"] >= 15


# --------------------------------------------------------------------------- normalizer + matching


def test_regex_normalizer_extracts_fields():
    p = parse_title_regex("2018 Panini Prizm Luka Doncic Silver Prizm RC #280 PSA 10 GEM MINT")
    assert (p.release_year, p.card_number, p.condition_or_grade, p.category, p.franchise_or_sport) == (
        2018, "280", "PSA_10", "sports", "Basketball")
    assert p.set_name == "Prizm" and not p.is_lot and p.parser == "regex"

    p = parse_title_regex("One Piece OP05-119 Monkey D Luffy Manga Rare BGS 9.5")
    assert (p.card_number, p.category, p.condition_or_grade, p.variant_or_parallel) == (
        "OP05-119", "one_piece", "BGS_9.5", "Manga Rare")

    assert parse_title_regex("Pokemon Charizard 4/102 Base Set Holo").card_number == "4/102"
    assert parse_title_regex("OP-05 Awakening of the New Era Booster Box Factory Sealed").condition_or_grade == "SEALED"


async def test_match_sports_title(client):
    r = await client.post("/v1/collectibles/match", headers=SANDBOX,
                          json={"title": "2018 Panini Prizm Luka Doncic Silver Prizm RC #280 PSA 10 GEM MINT"})
    body = r.json()
    assert r.status_code == 200 and body["matched"] and not body["rejected"]
    assert body["best_match"]["id"] == DONCIC_SILVER
    assert body["condition_or_grade"] == "PSA_10"
    assert body["confidence"] >= 0.8
    assert body["alternatives"][0]["item"]["id"] == DONCIC_BASE


async def test_match_disambiguates_variants(client):
    manga = (await client.post("/v1/collectibles/match", headers=SANDBOX,
                               json={"title": "One Piece OP05-119 Monkey D. Luffy Manga Rare PSA 10"})).json()
    assert manga["best_match"]["id"] == LUFFY_MANGA
    plain = (await client.post("/v1/collectibles/match", headers=SANDBOX,
                               json={"title": "OP05-119 Monkey.D.Luffy SEC Awakening of the New Era NM"})).json()
    assert plain["best_match"]["id"] == LUFFY_SEC and plain["condition_or_grade"] == "RAW_NM"


@pytest.mark.parametrize("title", [
    "Lot of 50 One Piece TCG cards OP05 bulk",
    "Pokemon Mystery Repack Pack - chance at Charizard PSA 10!",
    "Sports card repack hit pack 1/1 chase",
])
async def test_match_rejects_lots_and_repacks(client, title):
    body = (await client.post("/v1/collectibles/match", headers=SANDBOX, json={"title": title})).json()
    assert body["rejected"] is True and body["matched"] is False and body["best_match"] is None
    assert body["rejection_reason"]


async def test_match_no_candidates(client):
    body = (await client.post("/v1/collectibles/match", headers=SANDBOX, json={"title": "zzqx unknown widget"})).json()
    assert body["matched"] is False and body["best_match"] is None


# --------------------------------------------------------------------------- FMV engine


def test_fmv_excludes_shill_bid_outliers():
    now = datetime.now(UTC)
    sales = [{"price_usd": p, "sold_at": now - timedelta(days=i)} for i, p in
             enumerate([98, 101, 99, 103, 100, 97, 102, 100, 99, 101])]
    sales.append({"price_usd": 1000.0, "sold_at": now - timedelta(days=1)})  # shill bid
    sales.append({"price_usd": 5.0, "sold_at": now - timedelta(days=2)})  # misprice
    r = calculate_fmv(sales, now=now)
    assert r["outliers_removed"] == 2
    assert r["sample_size"] == 10
    assert 97 <= r["fmv_usd"] <= 103
    assert r["high_usd"] == 103 and r["low_usd"] == 97
    assert r["confidence"] == "high"


def test_fmv_time_decay_and_small_samples():
    now = datetime.now(UTC)
    # Old sales at 100, fresh sales at 200 -> decayed mean leans to recent
    sales = [{"price_usd": 100, "sold_at": now - timedelta(days=90)}] * 3 + \
            [{"price_usd": 200, "sold_at": now - timedelta(days=1)}] * 3
    r = calculate_fmv(sales, now=now)
    assert r["fmv_usd"] > 175 and r["median_usd"] == 150

    tiny = [{"price_usd": 50, "sold_at": now}, {"price_usd": 5000, "sold_at": now}]
    r = calculate_fmv(tiny, now=now)  # < 4 comps -> no IQR filtering
    assert r["outliers_removed"] == 0 and r["sample_size"] == 2 and r["confidence"] == "low"

    assert calculate_fmv([])["confidence"] == "none"
    trend = calculate_fmv([{"price_usd": 100, "sold_at": now - timedelta(days=45)}] * 4 +
                          [{"price_usd": 120, "sold_at": now - timedelta(days=5)}] * 4, now=now)
    assert trend["trend_30d_pct"] == 20.0


async def test_item_valuation_with_grade_breakdown_and_cache(client):
    r = await client.get(f"/v1/collectibles/{DONCIC_SILVER}/valuation", headers=SANDBOX)
    assert r.status_code == 200
    body = r.json()
    assert body["condition_or_grade"] == "RAW_NM" and body["cached"] is False
    assert {"RAW_NM", "PSA_9", "PSA_10"} <= set(body["grade_breakdown"])
    raw = body["valuation"]
    assert raw["outliers_removed"] >= 2, "seeded shill bid + lowball must be filtered"
    assert 300 < raw["fmv_usd"] < 550
    assert body["grade_breakdown"]["PSA_10"]["fmv_usd"] > body["grade_breakdown"]["PSA_9"]["fmv_usd"] > raw["fmv_usd"]
    assert len(body["recent_comps"]) == 10

    again = (await client.get(f"/v1/collectibles/{DONCIC_SILVER}/valuation", headers=SANDBOX)).json()
    assert again["cached"] is True and again["valuation"] == raw

    psa10 = (await client.get(f"/v1/collectibles/{DONCIC_SILVER}/valuation",
                              params={"condition_or_grade": "PSA_10"}, headers=SANDBOX)).json()
    assert psa10["condition_or_grade"] == "PSA_10"

    assert (await client.get("/v1/collectibles/does-not-exist/valuation", headers=SANDBOX)).status_code == 404


# --------------------------------------------------------------------------- batch


async def test_batch_portfolio_summation(client):
    req = {"items": [
        {"item_id": LUFFY_MANGA, "condition_or_grade": "PSA_10", "quantity": 2},
        {"item_id": DONCIC_SILVER, "condition_or_grade": "RAW_NM"},
        {"item_id": JORDAN, "condition_or_grade": "CGC_10"},  # exists, no CGC comps
        {"item_id": "missing-item", "condition_or_grade": "RAW_NM"},
    ]}
    r = await client.post("/v1/collectibles/valuation/batch", json=req, headers=SANDBOX)
    assert r.status_code == 200
    body = r.json()
    lines = body["lines"]
    assert [ln["item_id"] for ln in lines] == [e["item_id"] for e in req["items"]]
    assert body["total_value_usd"] == pytest.approx(round(sum(ln["line_value_usd"] for ln in lines), 2))
    assert lines[0]["line_value_usd"] == pytest.approx(round(lines[0]["unit_fmv_usd"] * 2, 2))
    assert (body["items_valued"], body["items_without_comps"], body["items_not_found"]) == (2, 1, 1)

    single = (await client.get(f"/v1/collectibles/{LUFFY_MANGA}/valuation",
                               params={"condition_or_grade": "PSA_10"}, headers=SANDBOX)).json()
    assert lines[0]["unit_fmv_usd"] == single["valuation"]["fmv_usd"]


async def test_batch_limit_enforced(client):
    req = {"items": [{"item_id": LUFFY_MANGA}] * 101}
    assert (await client.post("/v1/collectibles/valuation/batch", json=req, headers=SANDBOX)).status_code == 422


# --------------------------------------------------------------------------- certs


async def test_cert_lookup(client):
    r = await client.get("/v1/certs/psa/84920192", headers=SANDBOX)
    assert r.status_code == 200
    body = r.json()
    assert body["cert_key"] == "PSA:84920192" and body["condition_or_grade"] == "PSA_10"
    assert body["pop_same"] == 312 and body["pop_higher"] == 0
    assert body["item"]["id"] == LUFFY_MANGA
    assert body["valuation"]["fmv_usd"] > 2000

    bgs = (await client.get("/v1/certs/BGS/0012345678", headers=SANDBOX)).json()
    assert bgs["condition_or_grade"] == "BGS_9.5" and bgs["valuation"]["sample_size"] > 0


async def test_cert_404(client):
    r = await client.get("/v1/certs/PSA/99999999", headers=SANDBOX)
    assert r.status_code == 404
    assert (await client.get("/v1/certs/XYZ/12345678", headers=SANDBOX)).status_code == 422


# --------------------------------------------------------------------------- vision


async def test_vision_identify(client):
    img = synthetic_card_image("op05-119-luffy-manga")
    r = await client.post("/v1/vision/identify", params={"top_k": 3}, headers=SANDBOX,
                          files={"image": ("luffy.png", img, "image/png")})
    assert r.status_code == 200
    body = r.json()
    assert body["backend"] == "fallback" and len(body["matches"]) == 3
    top = body["matches"][0]
    assert top["item"]["id"] == LUFFY_MANGA and top["similarity"] > 0.99 and top["fmv_usd"] > 0
    assert body["matches"][1]["similarity"] < top["similarity"]

    bad = await client.post("/v1/vision/identify", headers=SANDBOX, files={"image": ("x.png", b"not an image", "image/png")})
    assert bad.status_code == 422


# --------------------------------------------------------------------------- movers


async def test_market_movers(client):
    r = await client.get("/v1/market/movers", params={"window": "30d"}, headers=SANDBOX)
    body = r.json()
    assert r.status_code == 200 and body["gainers"] and body["losers"]
    assert all(m["change_pct"] > 0 for m in body["gainers"])
    assert all(m["change_pct"] < 0 for m in body["losers"])
    gains = [m["change_pct"] for m in body["gainers"]]
    assert gains == sorted(gains, reverse=True)

    op = (await client.get("/v1/market/movers", params={"window": "30d", "category": "one_piece"}, headers=SANDBOX)).json()
    assert all(m["item"]["category"] == "one_piece" for m in op["gainers"] + op["losers"])


# --------------------------------------------------------------------------- admin ingest + auth


async def test_ingest_sale_invalidates_cache(client):
    await client.get(f"/v1/collectibles/{JORDAN}/valuation", headers=SANDBOX)
    assert (await client.get(f"/v1/collectibles/{JORDAN}/valuation", headers=SANDBOX)).json()["cached"] is True

    sale = {"item_id": JORDAN, "source": "ebay", "condition_or_grade": "CGC_10", "price_usd": 61000,
            "listing_title": "1986 Fleer Michael Jordan #57 CGC 10"}
    r = await client.post("/v1/admin/ingest/sale", json=sale, headers=ADMIN)
    assert r.status_code == 201 and r.json()["cache_keys_invalidated"] >= 1

    after = (await client.get(f"/v1/collectibles/{JORDAN}/valuation", headers=SANDBOX)).json()
    assert after["cached"] is False
    assert after["grade_breakdown"]["CGC_10"]["fmv_usd"] == 61000

    missing = await client.post("/v1/admin/ingest/sale", json={**sale, "item_id": "nope"}, headers=ADMIN)
    assert missing.status_code == 404


async def test_auth_and_rate_limit(client):
    assert (await client.get("/v1/collectibles/search", headers={"X-API-Key": "bogus"})).status_code == 401

    pro = await client.get("/v1/collectibles/search", headers={"X-API-Key": "omni-pro-demo-key"})
    assert pro.status_code == 200 and pro.headers["X-RateLimit-Tier"] == "pro"

    async with get_sessionmaker()() as s:
        s.add(ApiKey(key_hash=hash_key("tiny-key"), owner_name="tiny", tier="free", daily_limit=2, is_active=True))
        await s.commit()
    tiny = {"X-API-Key": "tiny-key"}
    codes = [(await client.get("/v1/collectibles/search", headers=tiny)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]

    # non-enterprise (pro) key cannot use admin ingest
    r = await client.post("/v1/admin/ingest/sale", headers={"X-API-Key": "omni-pro-demo-key"},
                          json={"item_id": JORDAN, "source": "ebay", "condition_or_grade": "RAW_NM",
                                "price_usd": 1, "listing_title": "x"})
    assert r.status_code == 403


# --------------------------------------------------------------------------- MCP


async def test_mcp_mount_and_tools(client):
    mounts = [r for r in app.routes if getattr(r, "path", None) == "/mcp"]
    assert mounts, "/mcp must be mounted"

    tools = {t.name: t for t in await mcp.list_tools()}
    assert EXPECTED_OPS <= set(tools)
    assert "q" in tools["search_collectibles"].parameters["properties"]
    assert tools["match_raw_title"].description


async def test_mcp_tool_call_round_trip(client):
    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool("search_collectibles", {"q": "Shanks"})
        data = result.structured_content
        assert data["total"] == 1 and data["results"][0]["name"] == "Shanks"

        val = await mcp_client.call_tool("get_item_valuation", {"item_id": LUFFY_MANGA})
        assert val.structured_content["valuation"]["fmv_usd"] > 0
