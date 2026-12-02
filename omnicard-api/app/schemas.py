from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.normalizer import ParsedCollectible

Category = Literal["pokemon", "mtg", "one_piece", "yugioh", "lorcana", "sports", "comics", "sealed", "collectibles"]
Grade = Literal["RAW_NM", "PSA_10", "PSA_9", "BGS_9.5", "CGC_10", "SGC_10", "SEALED"]
Source = Literal["ebay", "tcgplayer", "scryfall", "cardmarket"]
Confidence = Literal["high", "medium", "low", "none"]


class CollectibleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(description="Canonical OmniCard item UUID. Use it for valuation and batch calls.")
    category: Category = Field(description="Collectible category.")
    franchise_or_sport: str | None = Field(None, description="Franchise (e.g. 'One Piece') or sport (e.g. 'Basketball').")
    set_name: str | None = Field(None, description="Set or product line, e.g. 'Prizm', 'Awakening of the New Era'.")
    release_year: int | None = Field(None, description="Release or season year.")
    name: str = Field(description="Card / item name, e.g. 'Luka Doncic', 'Monkey.D.Luffy'.")
    card_number: str | None = Field(None, description="Printed card number, e.g. '280', 'OP05-119', '4/102'.")
    variant_or_parallel: str | None = Field(None, description="Parallel or variant, e.g. 'Silver Prizm', 'Manga Rare'.")
    attributes: dict[str, Any] = Field(default_factory=dict, description="Source-specific metadata (rarity, ids, etc).")
    reference_image_url: str | None = Field(None, description="Reference image URL when known.")


class SearchResponse(BaseModel):
    total: int = Field(description="Total matching items before pagination.")
    limit: int = Field(description="Page size used.")
    offset: int = Field(description="Offset used.")
    results: list[CollectibleOut] = Field(description="Matching canonical items.")


class FMVStats(BaseModel):
    fmv_usd: float | None = Field(None, description="IQR-cleaned, 30-day half-life time-weighted fair market value (USD).")
    low_usd: float | None = Field(None, description="Lowest comp after outlier removal.")
    high_usd: float | None = Field(None, description="Highest comp after outlier removal.")
    median_usd: float | None = Field(None, description="Median comp after outlier removal.")
    sample_size: int = Field(0, description="Number of comps used after outlier removal.")
    outliers_removed: int = Field(0, description="Comps excluded by the IQR fence (shill bids, misprices, lots).")
    confidence: Confidence = Field("none", description="high (>=10 fresh comps), medium, low, or none (no data).")
    trend_30d_pct: float | None = Field(None, description="Median of last 30d vs prior 30d, in percent.")


class Comp(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    price_usd: float = Field(description="Sale price in USD.")
    sold_at: datetime = Field(description="Sale timestamp (UTC).")
    source: str = Field(description="Marketplace source.")
    condition_or_grade: str = Field(description="Grade key of the sold copy.")
    listing_title: str = Field(description="Original listing title.")
    external_url: str | None = Field(None, description="Link to the sold listing when available.")


class MatchRequest(BaseModel):
    title: str = Field(min_length=3, max_length=500, description="Raw marketplace listing title, e.g. '2018 Panini Prizm Luka Doncic Silver #280 PSA 10'.")
    category_hint: Category | None = Field(None, description="Optional category to restrict matching.")


class MatchCandidate(BaseModel):
    item: CollectibleOut = Field(description="Candidate canonical item.")
    score: float = Field(description="Match score 0..1.")


class MatchResponse(BaseModel):
    matched: bool = Field(description="True when a canonical item was matched with confidence >= 0.5.")
    rejected: bool = Field(False, description="True when the listing is a lot / repack and cannot map to one item.")
    rejection_reason: str | None = Field(None, description="Why the title was rejected.")
    parsed: ParsedCollectible = Field(description="Structured fields extracted from the title.")
    best_match: CollectibleOut | None = Field(None, description="Best canonical item match.")
    confidence: float = Field(0.0, description="Confidence of the best match 0..1.")
    condition_or_grade: str = Field(description="Normalized grade key parsed from the title.")
    alternatives: list[MatchCandidate] = Field(default_factory=list, description="Next-best candidates.")


class ValuationResponse(BaseModel):
    item: CollectibleOut = Field(description="The valued item.")
    condition_or_grade: str = Field(description="Grade the headline valuation is for.")
    valuation: FMVStats = Field(description="Headline FMV for the requested grade.")
    grade_breakdown: dict[str, FMVStats] = Field(description="FMV per grade key (RAW_NM, PSA_9, PSA_10, ...).")
    recent_comps: list[Comp] = Field(description="Most recent sales across all grades.")
    cached: bool = Field(False, description="True when served from the Redis valuation cache.")


class BatchEntry(BaseModel):
    item_id: str = Field(description="Canonical item UUID.")
    condition_or_grade: Grade = Field("RAW_NM", description="Grade key to value this holding at.")
    quantity: int = Field(1, ge=1, le=10_000, description="Number of copies held.")


class BatchValuationRequest(BaseModel):
    items: list[BatchEntry] = Field(min_length=1, max_length=100, description="Up to 100 holdings to value.")


class BatchLine(BaseModel):
    item_id: str = Field(description="Canonical item UUID.")
    found: bool = Field(description="False when the item_id does not exist.")
    name: str | None = Field(None, description="Item display name.")
    condition_or_grade: str = Field(description="Grade valued at.")
    quantity: int = Field(description="Copies held.")
    unit_fmv_usd: float | None = Field(None, description="FMV per copy, null if no comps.")
    line_value_usd: float = Field(0.0, description="unit_fmv_usd * quantity (0 when no comps).")
    confidence: Confidence = Field("none", description="Confidence of the unit FMV.")
    sample_size: int = Field(0, description="Comps used.")


class BatchValuationResponse(BaseModel):
    lines: list[BatchLine] = Field(description="Itemized valuation, same order as the request.")
    total_value_usd: float = Field(description="Sum of line_value_usd.")
    items_valued: int = Field(description="Lines with an FMV.")
    items_without_comps: int = Field(description="Lines found but without comps for that grade.")
    items_not_found: int = Field(description="Lines whose item_id does not exist.")


class CertResponse(BaseModel):
    cert_key: str = Field(description="Grader:cert number key, e.g. 'PSA:84920192'.")
    grader: str = Field(description="Grading company.")
    cert_number: str = Field(description="Certification number.")
    grade: str = Field(description="Numeric grade on the slab.")
    condition_or_grade: str = Field(description="Normalized grade key, e.g. PSA_10.")
    pop_same: int | None = Field(None, description="Population at this grade.")
    pop_higher: int | None = Field(None, description="Population graded higher.")
    item: CollectibleOut = Field(description="Linked canonical card.")
    valuation: FMVStats = Field(description="Current FMV for this grade.")


class VisionMatch(BaseModel):
    item: CollectibleOut = Field(description="Matched canonical item.")
    similarity: float = Field(description="Cosine similarity 0..1 (1 = identical).")
    fmv_usd: float | None = Field(None, description="Raw / sealed FMV for quick context.")


class VisionResponse(BaseModel):
    backend: str = Field(description="Embedding backend used: 'siglip' or 'fallback'.")
    top_k: int = Field(description="Number of matches requested.")
    matches: list[VisionMatch] = Field(description="Nearest canonical items by image embedding.")


class Mover(BaseModel):
    item: CollectibleOut = Field(description="The item.")
    condition_or_grade: str = Field(description="Grade the move was measured on.")
    change_pct: float = Field(description="Median price change vs the previous window, percent.")
    current_median_usd: float = Field(description="Median price in the current window.")
    previous_median_usd: float = Field(description="Median price in the previous window.")
    current_sales: int = Field(description="Sales in the current window.")
    previous_sales: int = Field(description="Sales in the previous window.")


class MoversResponse(BaseModel):
    window: Literal["7d", "30d"] = Field(description="Comparison window.")
    category: Category | None = Field(None, description="Category filter applied.")
    gainers: list[Mover] = Field(description="Largest price increases.")
    losers: list[Mover] = Field(description="Largest price decreases.")


class IngestSaleRequest(BaseModel):
    item_id: str = Field(description="Canonical item UUID the sale belongs to.")
    source: Source = Field(description="Marketplace source.")
    condition_or_grade: Grade = Field(description="Grade key of the sold copy.")
    price_usd: float = Field(gt=0, description="Sale price in USD.")
    sold_at: datetime | None = Field(None, description="Sale timestamp; defaults to now (UTC).")
    listing_title: str = Field(min_length=1, max_length=1000, description="Original listing title.")
    external_url: str | None = Field(None, description="Link to the sold listing.")


class IngestSaleResponse(BaseModel):
    sale_id: int = Field(description="New MarketSale id.")
    item_id: str = Field(description="Item the sale was attached to.")
    cache_keys_invalidated: int = Field(description="Valuation cache entries cleared.")


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"] = Field(description="ok when the database is reachable.")
    version: str = Field(description="API version.")
    environment: str = Field(description="Runtime environment.")
    database: str = Field(description="Database status and dialect.")
    redis: str = Field(description="Redis status.")
    vision_backend: str = Field(description="Active image embedding backend.")
    llm_normalizer: str = Field(description="'openai' when OPENAI_API_KEY is set, else 'regex'.")
