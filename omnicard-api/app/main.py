"""OmniCard Collectibles Intelligence API — REST (OpenAPI 3.1) + native MCP server at /mcp.

INVARIANT: every route needs an explicit operation_id, tags, and Field(description=...) on its
models/params — FastMCP.from_fastapi(app) turns them into the LLM tool name + schema.
"""

from __future__ import annotations

import re
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import numpy as np
from fastapi import Depends, FastAPI, File, HTTPException, Path, Query, UploadFile
from fastapi.responses import PlainTextResponse
from fastmcp import FastMCP
from fastmcp.utilities.lifespan import combine_lifespans
from sqlalchemy import Select, and_, func, or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.config import get_settings
from app.database import get_session, init_db
from app.models import CATEGORIES, GRADES, CollectibleItem, GradedCert, MarketSale
from app.schemas import (
    BatchLine,
    BatchValuationRequest,
    BatchValuationResponse,
    Category,
    CertResponse,
    CollectibleOut,
    Comp,
    FMVStats,
    Grade,
    HealthResponse,
    IngestSaleRequest,
    IngestSaleResponse,
    MatchCandidate,
    MatchRequest,
    MatchResponse,
    Mover,
    MoversResponse,
    SearchResponse,
    ValuationResponse,
    VisionMatch,
    VisionResponse,
)
from app.security import Principal, kv, require_admin, require_api_key
from app.services import vision
from app.services.normalizer import parse_listing_title
from app.services.pricing import calculate_fmv, window_change_pct

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SessionDep = Annotated[AsyncSession, Depends(get_session)]
AuthDep = Annotated[Principal, Depends(require_api_key)]


@asynccontextmanager
async def app_lifespan(_: FastAPI):
    await init_db()
    yield
    await kv.close()


app = FastAPI(
    title="OmniCard Collectibles Intelligence API",
    version=__version__,
    summary="Pricing, matching, cert lookup and vision ID for TCG, sports cards and sealed collectibles.",
    description=(
        "Dual-interface API by ACoolCOLLECTOR: REST (this OpenAPI 3.1 spec) and a native MCP server at `/mcp` "
        "where every operation below is an LLM tool named after its operation_id. Authenticate with `X-API-Key`."
    ),
    lifespan=app_lifespan,
    openapi_tags=[
        {"name": "system", "description": "Health and discovery."},
        {"name": "catalog", "description": "Canonical collectible catalog search and title matching."},
        {"name": "valuation", "description": "Fair market value, portfolio valuation and market movers."},
        {"name": "certs", "description": "Graded slab certification lookup."},
        {"name": "vision", "description": "Image-based card identification."},
        {"name": "admin", "description": "Data ingestion (admin / enterprise keys)."},
    ],
)


# --------------------------------------------------------------------------- helpers


def grade_key(grader: str, grade: str) -> str:
    g = grader.upper().replace("BECKETT", "BGS")
    num = grade.rstrip("0").rstrip(".") if "." in grade else grade
    return f"{g}_{num}"


async def _sales_for(session: AsyncSession, item_ids: list[str], since_days: int = 365) -> dict[str, list[dict]]:
    if not item_ids:
        return {}
    since = datetime.now(UTC) - timedelta(days=since_days)
    rows = await session.execute(
        select(MarketSale).where(MarketSale.item_id.in_(item_ids), MarketSale.sold_at >= since)
    )
    out: dict[str, list[dict]] = defaultdict(list)
    for s in rows.scalars():
        out[s.item_id].append(
            {
                "price_usd": s.price_usd,
                "sold_at": s.sold_at,
                "source": s.source,
                "condition_or_grade": s.condition_or_grade,
                "listing_title": s.listing_title,
                "external_url": s.external_url,
            }
        )
    return out


def _by_grade(sales: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for s in sales:
        grouped[s["condition_or_grade"]].append(s)
    return grouped


def _default_grade(item: CollectibleItem, grouped: dict[str, list[dict]]) -> str:
    preferred = "SEALED" if item.category == "sealed" else "RAW_NM"
    if preferred in grouped or not grouped:
        return preferred
    return max(grouped, key=lambda g: len(grouped[g]))


async def _get_item(session: AsyncSession, item_id: str) -> CollectibleItem:
    item = await session.get(CollectibleItem, item_id)
    if item is None:
        raise HTTPException(404, f"Collectible '{item_id}' not found")
    return item


_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(s: str | None) -> set[str]:
    return {t for t in _TOKEN.findall((s or "").lower().replace(".", " ")) if len(t) > 1 or t.isdigit()}


def _norm_num(n: str | None) -> str:
    if not n:
        return ""
    n = n.upper().lstrip("#").strip()
    if "/" in n:  # Pokemon style 4/102 -> 4
        n = n.split("/")[0]
    if n.isdigit():
        return n.lstrip("0") or "0"
    return n


# --------------------------------------------------------------------------- system


@app.get("/healthz", operation_id="get_health", tags=["system"], response_model=HealthResponse,
         summary="Service health: database, Redis, vision backend")
async def healthz(session: SessionDep) -> HealthResponse:
    settings = get_settings()
    try:
        await session.execute(text("SELECT 1"))
        db = f"ok ({session.bind.dialect.name})"
    except Exception as exc:  # noqa: BLE001
        db = f"error: {exc.__class__.__name__}"
    return HealthResponse(
        status="ok" if db.startswith("ok") else "degraded",
        version=__version__,
        environment=settings.environment,
        database=db,
        redis=await kv.status(),
        vision_backend=vision.active_backend(),
        llm_normalizer="openai" if settings.openai_api_key else "regex",
    )


@app.get("/llms.txt", operation_id="get_llms_txt", tags=["system"], response_class=PlainTextResponse,
         summary="Machine-readable index for autonomous LLM agents")
async def llms_txt() -> str:
    base = get_settings().public_base_url.rstrip("/")
    lines = [
        "# OmniCard Collectibles Intelligence API",
        "",
        "> Fair market value, canonical matching, graded cert lookup and image identification for trading card",
        "> games (Pokemon, MTG, One Piece, Yu-Gi-Oh!, Lorcana), sports cards, comics and sealed product.",
        "",
        f"- OpenAPI 3.1 spec: {base}/openapi.json",
        f"- Interactive docs: {base}/docs",
        f"- MCP server (streamable HTTP): {base}/mcp/",
        "- Auth: send `X-API-Key: <key>` (development accepts `dev-sandbox-key`).",
        "",
        "## Endpoints (MCP tool name = operation_id)",
    ]
    for route in app.routes:
        op = getattr(route, "operation_id", None)
        if op:
            methods = ",".join(sorted(m for m in route.methods if m not in ("HEAD", "OPTIONS")))
            lines.append(f"- `{methods} {route.path}` — `{op}`: {route.summary or ''}")
    lines += [
        "",
        "## Supported categories",
        ", ".join(CATEGORIES),
        "",
        "## Supported condition_or_grade keys",
        ", ".join(GRADES),
        "",
        "## Valuation method",
        "IQR outlier removal (Q1-1.5*IQR .. Q3+1.5*IQR, n>=4) then exponential time decay, 30-day half-life.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- catalog


@app.get("/v1/collectibles/search", operation_id="search_collectibles", tags=["catalog"],
         response_model=SearchResponse, summary="Search the canonical collectible catalog")
async def search_collectibles(
    session: SessionDep,
    _: AuthDep,
    q: Annotated[str | None, Query(description="Free text matched against name, set, card number and franchise. All words must match.", max_length=200)] = None,
    category: Annotated[Category | None, Query(description="Restrict to one category.")] = None,
    set_name: Annotated[str | None, Query(description="Case-insensitive substring of the set name.", max_length=200)] = None,
    year: Annotated[int | None, Query(description="Release / season year.", ge=1900, le=2100)] = None,
    card_number: Annotated[str | None, Query(description="Exact printed card number, e.g. 'OP05-119' or '280'.", max_length=64)] = None,
    limit: Annotated[int, Query(description="Page size.", ge=1, le=100)] = 25,
    offset: Annotated[int, Query(description="Pagination offset.", ge=0)] = 0,
) -> SearchResponse:
    conds = []
    if q:
        for tok in q.split():
            like = f"%{tok}%"
            conds.append(or_(
                CollectibleItem.name.ilike(like),
                CollectibleItem.set_name.ilike(like),
                CollectibleItem.card_number.ilike(like),
                CollectibleItem.franchise_or_sport.ilike(like),
                CollectibleItem.variant_or_parallel.ilike(like),
            ))
    if category:
        conds.append(CollectibleItem.category == category)
    if set_name:
        conds.append(CollectibleItem.set_name.ilike(f"%{set_name}%"))
    if year:
        conds.append(CollectibleItem.release_year == year)
    if card_number:
        conds.append(func.upper(CollectibleItem.card_number) == card_number.upper().lstrip("#"))
    where = and_(*conds) if conds else true()
    total = (await session.execute(select(func.count()).select_from(CollectibleItem).where(where))).scalar_one()
    rows = await session.execute(
        select(CollectibleItem).where(where)
        .order_by(CollectibleItem.release_year.desc().nulls_last(), CollectibleItem.name)
        .limit(limit).offset(offset)
    )
    return SearchResponse(
        total=total, limit=limit, offset=offset,
        results=[CollectibleOut.model_validate(i) for i in rows.scalars()],
    )


@app.post("/v1/collectibles/match", operation_id="match_raw_title", tags=["catalog"],
          response_model=MatchResponse,
          summary="Match a raw marketplace listing title to a canonical collectible (rejects lots/repacks)")
async def match_raw_title(body: MatchRequest, session: SessionDep, _: AuthDep) -> MatchResponse:
    parsed = await parse_listing_title(body.title)
    if parsed.is_lot or parsed.is_repack:
        return MatchResponse(
            matched=False, rejected=True,
            rejection_reason="Listing is a repack / mystery product" if parsed.is_repack
            else "Listing is a multi-card lot and cannot map to a single canonical item",
            parsed=parsed, condition_or_grade=parsed.condition_or_grade,
        )

    category = body.category_hint or parsed.category
    title_tokens = _tokens(body.title)
    word_tokens = [t for t in title_tokens if len(t) >= 3 and not t.isdigit()][:8]
    candidate_conds = [CollectibleItem.name.ilike(f"%{t}%") for t in word_tokens]
    if parsed.card_number:
        candidate_conds.append(func.upper(CollectibleItem.card_number) == parsed.card_number.upper())
        candidate_conds.append(CollectibleItem.card_number.ilike(f"{_norm_num(parsed.card_number)}%"))
    if not candidate_conds:
        return MatchResponse(matched=False, parsed=parsed, condition_or_grade=parsed.condition_or_grade)
    stmt: Select = select(CollectibleItem).where(or_(*candidate_conds))
    if category:
        stmt = stmt.where(CollectibleItem.category == category)
    candidates = list((await session.execute(stmt.limit(300))).scalars())

    scored: list[tuple[float, CollectibleItem]] = []
    pnum = _norm_num(parsed.card_number)
    for item in candidates:
        score = 0.0
        if pnum and _norm_num(item.card_number) == pnum:
            score += 0.40
        name_toks = _tokens(item.name)
        if name_toks:
            score += 0.35 * len(name_toks & title_tokens) / len(name_toks)
        if parsed.release_year and item.release_year:
            score += 0.10 if parsed.release_year == item.release_year else -0.10
        set_toks = _tokens(item.set_name) - {"the", "of"}
        if set_toks:
            score += 0.05 * len(set_toks & title_tokens) / len(set_toks)
        var_toks = _tokens(item.variant_or_parallel)
        if var_toks:
            score += 0.10 * len(var_toks & title_tokens) / len(var_toks) - 0.05
        elif parsed.variant_or_parallel:
            score -= 0.03
        if parsed.category and parsed.category == item.category:
            score += 0.05
        scored.append((round(max(min(score, 1.0), 0.0), 3), item))
    scored.sort(key=lambda x: x[0], reverse=True)

    if not scored:
        return MatchResponse(matched=False, parsed=parsed, condition_or_grade=parsed.condition_or_grade)
    best_score, best = scored[0]
    return MatchResponse(
        matched=best_score >= 0.5,
        parsed=parsed,
        best_match=CollectibleOut.model_validate(best),
        confidence=best_score,
        condition_or_grade=parsed.condition_or_grade,
        alternatives=[MatchCandidate(item=CollectibleOut.model_validate(i), score=s) for s, i in scored[1:4]],
    )


# --------------------------------------------------------------------------- valuation


@app.get("/v1/collectibles/{item_id}/valuation", operation_id="get_item_valuation", tags=["valuation"],
         response_model=ValuationResponse,
         summary="IQR-cleaned fair market value with grade breakdown (Raw / PSA 9 / PSA 10 ...) and recent comps")
async def get_item_valuation(
    session: SessionDep,
    _: AuthDep,
    item_id: Annotated[str, Path(description="Canonical item UUID from search_collectibles or match_raw_title.")],
    condition_or_grade: Annotated[Grade | None, Query(description="Grade for the headline FMV. Defaults to RAW_NM (SEALED for sealed product).")] = None,
    comps_limit: Annotated[int, Query(description="Number of recent comps to return.", ge=0, le=100)] = 10,
) -> ValuationResponse:
    settings = get_settings()
    cache_key = f"valuation:{item_id}:{condition_or_grade or 'default'}:{comps_limit}"
    cached = await kv.get_json(cache_key)
    if cached:
        return ValuationResponse.model_validate({**cached, "cached": True})

    item = await _get_item(session, item_id)
    sales = (await _sales_for(session, [item_id])).get(item_id, [])
    grouped = _by_grade(sales)
    grade = condition_or_grade or _default_grade(item, grouped)
    breakdown = {g: FMVStats(**calculate_fmv(rows)) for g, rows in sorted(grouped.items())}
    headline = breakdown.get(grade) or FMVStats()
    comps = sorted(sales, key=lambda s: s["sold_at"], reverse=True)[:comps_limit]
    resp = ValuationResponse(
        item=CollectibleOut.model_validate(item),
        condition_or_grade=grade,
        valuation=headline,
        grade_breakdown=breakdown,
        recent_comps=[Comp(**c) for c in comps],
    )
    await kv.set_json(cache_key, resp.model_dump(mode="json"), ttl=settings.valuation_cache_ttl_seconds)
    return resp


@app.post("/v1/collectibles/valuation/batch", operation_id="batch_valuate_items", tags=["valuation"],
          response_model=BatchValuationResponse,
          summary="Value up to 100 holdings at once and return an itemized portfolio total")
async def batch_valuate_items(body: BatchValuationRequest, session: SessionDep, _: AuthDep) -> BatchValuationResponse:
    ids = list({e.item_id for e in body.items})
    items = {i.id: i for i in (await session.execute(select(CollectibleItem).where(CollectibleItem.id.in_(ids)))).scalars()}
    sales = await _sales_for(session, list(items))
    fmv_cache: dict[tuple[str, str], dict] = {}
    lines: list[BatchLine] = []
    for e in body.items:
        item = items.get(e.item_id)
        if item is None:
            lines.append(BatchLine(item_id=e.item_id, found=False, condition_or_grade=e.condition_or_grade, quantity=e.quantity))
            continue
        key = (e.item_id, e.condition_or_grade)
        if key not in fmv_cache:
            rows = [s for s in sales.get(e.item_id, []) if s["condition_or_grade"] == e.condition_or_grade]
            fmv_cache[key] = calculate_fmv(rows)
        stats = fmv_cache[key]
        unit = stats["fmv_usd"]
        lines.append(BatchLine(
            item_id=e.item_id, found=True, name=item.name, condition_or_grade=e.condition_or_grade,
            quantity=e.quantity, unit_fmv_usd=unit,
            line_value_usd=round((unit or 0.0) * e.quantity, 2),
            confidence=stats["confidence"], sample_size=stats["sample_size"],
        ))
    return BatchValuationResponse(
        lines=lines,
        total_value_usd=round(sum(line.line_value_usd for line in lines), 2),
        items_valued=sum(1 for line in lines if line.unit_fmv_usd is not None),
        items_without_comps=sum(1 for line in lines if line.found and line.unit_fmv_usd is None),
        items_not_found=sum(1 for line in lines if not line.found),
    )


@app.get("/v1/market/movers", operation_id="get_market_movers", tags=["valuation"],
         response_model=MoversResponse, summary="Top price gainers and losers over 7 or 30 days")
async def get_market_movers(
    session: SessionDep,
    _: AuthDep,
    window: Annotated[Literal["7d", "30d"], Query(description="Comparison window: latest 7d vs prior 7d, or 30d vs prior 30d.")] = "30d",
    category: Annotated[Category | None, Query(description="Restrict to one category.")] = None,
    condition_or_grade: Annotated[Grade | None, Query(description="Restrict to one grade key; default considers every grade.")] = None,
    min_sales: Annotated[int, Query(description="Minimum sales required in each window.", ge=1, le=50)] = 2,
    limit: Annotated[int, Query(description="Max gainers and max losers to return.", ge=1, le=50)] = 10,
) -> MoversResponse:
    days = 7 if window == "7d" else 30
    since = datetime.now(UTC) - timedelta(days=days * 2)
    stmt = select(MarketSale, CollectibleItem).join(CollectibleItem).where(MarketSale.sold_at >= since)
    if category:
        stmt = stmt.where(CollectibleItem.category == category)
    if condition_or_grade:
        stmt = stmt.where(MarketSale.condition_or_grade == condition_or_grade)
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    items: dict[str, CollectibleItem] = {}
    for sale, item in (await session.execute(stmt)).all():
        items[item.id] = item
        groups[(item.id, sale.condition_or_grade)].append({"price_usd": sale.price_usd, "sold_at": sale.sold_at})
    movers: list[Mover] = []
    for (item_id, grade), rows in groups.items():
        ch = window_change_pct(rows, days)
        if ch and ch["current_sales"] >= min_sales and ch["previous_sales"] >= min_sales:
            movers.append(Mover(item=CollectibleOut.model_validate(items[item_id]), condition_or_grade=grade, **ch))
    gainers = sorted((m for m in movers if m.change_pct > 0), key=lambda m: m.change_pct, reverse=True)[:limit]
    losers = sorted((m for m in movers if m.change_pct < 0), key=lambda m: m.change_pct)[:limit]
    return MoversResponse(window=window, category=category, gainers=gainers, losers=losers)


# --------------------------------------------------------------------------- certs


@app.get("/v1/certs/{grader}/{cert_number}", operation_id="lookup_graded_cert", tags=["certs"],
         response_model=CertResponse,
         summary="Look up a graded slab: grade, population, linked card and FMV at that grade")
async def lookup_graded_cert(
    session: SessionDep,
    _: AuthDep,
    grader: Annotated[Literal["PSA", "BGS", "CGC", "SGC", "psa", "bgs", "cgc", "sgc"], Path(description="Grading company: PSA, BGS, CGC or SGC.")],
    cert_number: Annotated[str, Path(description="Certification number printed on the slab label.", pattern=r"^[0-9A-Za-z-]{4,20}$")],
) -> CertResponse:
    cert = await session.get(GradedCert, f"{grader.upper()}:{cert_number}")
    if cert is None:
        raise HTTPException(404, f"Cert {grader.upper()} {cert_number} not found")
    item = await _get_item(session, cert.item_id)
    gkey = grade_key(cert.grader, cert.grade)
    rows = [s for s in (await _sales_for(session, [item.id])).get(item.id, []) if s["condition_or_grade"] == gkey]
    return CertResponse(
        cert_key=cert.cert_key, grader=cert.grader, cert_number=cert.cert_number, grade=cert.grade,
        condition_or_grade=gkey, pop_same=cert.pop_same, pop_higher=cert.pop_higher,
        item=CollectibleOut.model_validate(item), valuation=FMVStats(**calculate_fmv(rows)),
    )


# --------------------------------------------------------------------------- vision


@app.post("/v1/vision/identify", operation_id="identify_card_image", tags=["vision"],
          response_model=VisionResponse,
          summary="Identify a card from a photo via SigLIP embeddings + pgvector cosine search")
async def identify_card_image(
    session: SessionDep,
    _: AuthDep,
    image: Annotated[UploadFile, File(description="Card photo (JPEG/PNG/WebP), max 10 MB.")],
    top_k: Annotated[int, Query(description="Number of nearest matches to return.", ge=1, le=25)] = 5,
    category: Annotated[Category | None, Query(description="Restrict search to one category.")] = None,
) -> VisionResponse:
    data = await image.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Image exceeds 10 MB")
    try:
        emb = vision.get_image_embedding(data)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(422, f"Could not read image: {exc}") from exc

    base = select(CollectibleItem).where(CollectibleItem.image_embedding.is_not(None))
    if category:
        base = base.where(CollectibleItem.category == category)
    results: list[tuple[CollectibleItem, float]] = []
    if session.bind.dialect.name == "postgresql":
        dist = CollectibleItem.image_embedding.cosine_distance(emb).label("dist")
        rows = await session.execute(base.add_columns(dist).order_by(dist).limit(top_k))
        results = [(item, 1.0 - float(d)) for item, d in rows.all()]
    else:  # SQLite / tests: brute-force cosine in numpy
        items = list((await session.execute(base)).scalars())
        if items:
            mat = np.array([i.image_embedding for i in items], dtype=np.float32)
            sims = mat @ np.asarray(emb, dtype=np.float32)
            order = np.argsort(-sims)[:top_k]
            results = [(items[i], float(sims[i])) for i in order]

    sales = await _sales_for(session, [i.id for i, _ in results])
    matches = []
    for item, sim in results:
        grouped = _by_grade(sales.get(item.id, []))
        fmv = calculate_fmv(grouped.get(_default_grade(item, grouped), []))["fmv_usd"]
        matches.append(VisionMatch(item=CollectibleOut.model_validate(item), similarity=round(sim, 4), fmv_usd=fmv))
    return VisionResponse(backend=vision.active_backend(), top_k=top_k, matches=matches)


# --------------------------------------------------------------------------- admin


@app.post("/v1/admin/ingest/sale", operation_id="ingest_market_sale", tags=["admin"],
          response_model=IngestSaleResponse, status_code=201,
          summary="Ingest a normalized market sale and invalidate cached valuations")
async def ingest_market_sale(
    body: IngestSaleRequest, session: SessionDep, _: Annotated[Principal, Depends(require_admin)]
) -> IngestSaleResponse:
    await _get_item(session, body.item_id)
    sale = MarketSale(
        item_id=body.item_id, source=body.source, condition_or_grade=body.condition_or_grade,
        price_usd=body.price_usd, sold_at=body.sold_at or datetime.now(UTC),
        listing_title=body.listing_title, external_url=body.external_url,
    )
    session.add(sale)
    await session.commit()
    removed = await kv.delete_prefix(f"valuation:{body.item_id}:")
    return IngestSaleResponse(sale_id=sale.id, item_id=body.item_id, cache_keys_invalidated=removed)


# --------------------------------------------------------------------------- MCP (must stay last)

mcp = FastMCP.from_fastapi(
    app,
    name="OmniCard",
    forward_client_headers=["x-api-key"],
    httpx_client_kwargs={"timeout": 60.0},
)
mcp_app = mcp.http_app(path="/")
app.mount("/mcp", mcp_app)
app.router.lifespan_context = combine_lifespans(app_lifespan, mcp_app.lifespan)
