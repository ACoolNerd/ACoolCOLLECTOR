"""Marketplace listing title -> structured collectible.

Uses OpenAI structured outputs when OPENAI_API_KEY is configured, otherwise (or on any LLM error)
a deterministic regex + keyword parser so tests and offline runs never touch the network.
"""

from __future__ import annotations

import logging
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.config import get_settings

log = logging.getLogger(__name__)

Category = Literal["pokemon", "mtg", "one_piece", "yugioh", "lorcana", "sports", "comics", "sealed", "collectibles"]


class ParsedCollectible(BaseModel):
    raw_title: str = Field(description="Original listing title.")
    category: Category | None = Field(None, description="Detected collectible category.")
    franchise_or_sport: str | None = Field(None, description="Franchise (Pokemon, One Piece) or sport (Basketball).")
    release_year: int | None = Field(None, description="4-digit release/season year if present.")
    name: str | None = Field(None, description="Player or card name with noise words removed.")
    set_name: str | None = Field(None, description="Set / product line, e.g. 'Prizm', 'Awakening of the New Era'.")
    card_number: str | None = Field(None, description="Card number, e.g. '280', 'OP05-119', '4/102'.")
    variant_or_parallel: str | None = Field(None, description="Parallel / variant, e.g. 'Silver', 'Manga Rare'.")
    grader: str | None = Field(None, description="PSA, BGS, CGC or SGC when slabbed.")
    grade: str | None = Field(None, description="Numeric grade as text, e.g. '10', '9.5'.")
    condition_or_grade: str = Field("RAW_NM", description="Normalized grade key, e.g. RAW_NM, PSA_10, BGS_9.5, SEALED.")
    is_lot: bool = Field(False, description="True when the listing bundles multiple cards.")
    is_repack: bool = Field(False, description="True for repacks / mystery packs (not a single canonical item).")
    parser: Literal["llm", "regex"] = Field("regex", description="Which parser produced this result.")


class _LLMParsed(BaseModel):
    """Schema handed to the LLM (no raw_title/parser bookkeeping)."""

    category: Category | None
    franchise_or_sport: str | None
    release_year: int | None
    name: str | None
    set_name: str | None
    card_number: str | None
    variant_or_parallel: str | None
    grader: Literal["PSA", "BGS", "CGC", "SGC"] | None
    grade: str | None
    is_lot: bool
    is_repack: bool


# --------------------------------------------------------------------------- regex parser

_YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)(?:-\d{2})?\b")
_GRADE = re.compile(r"\b(PSA|BGS|BECKETT|CGC|SGC)\s*(?:GEM\s*(?:MT|MINT)\s*)?(10|[1-9](?:\.5)?)\b", re.I)
_TCG_CODE = re.compile(r"\b((?:OP|ST|EB|PRB)\d{2}-\d{3})\b", re.I)
_SLASH_NUM = re.compile(r"\b(\d{1,3}/\d{1,3})\b")
_HASH_NUM = re.compile(r"#\s?([A-Za-z]{0,4}-?\d{1,4}[A-Za-z]?)\b")
_LOT = re.compile(r"\b(lot|lots|bundle|bulk|collection of|set of \d+|x\s?\d{2,}|\d{2,}\s?cards?)\b", re.I)
_REPACK = re.compile(r"\b(repack|re-pack|mystery|grab\s?bag|hit\s?pack|blaster\s?break|random\s?pack)\b", re.I)
_SEALED = re.compile(r"\b(sealed|booster box|hobby box|elite trainer box|etb|case|blaster|mega box|display)\b", re.I)

_CATEGORY_KEYWORDS: list[tuple[str, str | None, tuple[str, ...]]] = [
    ("one_piece", "One Piece", ("one piece", "op0", "op1", "luffy", "zoro", "nami", "shanks", "manga rare", "bandai")),
    ("pokemon", "Pokemon", ("pokemon", "pokémon", "pikachu", "charizard", "mewtwo", "umbreon", "base set", "holo rare")),
    ("mtg", "Magic: The Gathering", ("mtg", "magic the gathering", "magic: the gathering", "planeswalker", "commander")),
    ("yugioh", "Yu-Gi-Oh!", ("yugioh", "yu-gi-oh", "blue-eyes", "dark magician", "konami")),
    ("lorcana", "Disney Lorcana", ("lorcana", "enchanted")),
    ("comics", "Comics", ("cgc comic", "marvel comics", "dc comics", "1st appearance", "#1 newsstand")),
    (
        "sports",
        None,
        ("prizm", "topps", "panini", "fleer", "bowman", "upper deck", "donruss", "optic", "select", "chrome",
         "rookie", " rc ", "nba", "nfl", "mlb", "nascar", "auto", "refractor"),
    ),
]
_SPORT_KEYWORDS = {
    "Basketball": ("nba", "basketball", "jordan", "doncic", "lebron", "wembanyama", "curry"),
    "Football": ("nfl", "football", "mahomes", "brady"),
    "Baseball": ("mlb", "baseball", "ohtani", "trout", "judge"),
    "NASCAR": ("nascar", "earnhardt", "gordon", "larson"),
    "Hockey": ("nhl", "hockey", "gretzky", "mcdavid"),
}
_SET_KEYWORDS = ("prizm", "topps chrome", "topps", "fleer", "bowman chrome", "bowman", "donruss optic", "donruss",
                 "select", "upper deck", "base set", "awakening of the new era", "romance dawn", "evolving skies")
_VARIANTS = ("manga rare", "alt art", "alternate art", "special art", "silver prizm", "silver", "gold", "refractor",
             "holo", "reverse holo", "1st edition", "first edition", "parallel", "secret rare", "full art",
             "superfractor", "enchanted", "foil")
_NOISE = re.compile(
    r"\b(psa|bgs|beckett|cgc|sgc|gem|mint|mt|nm|near|rc|rookie|card|cards|tcg|english|en|jp|japanese|holo|"
    r"rare|graded|slab|slabbed|pop|invest|hot|look|wow|l@@k|free|shipping|ship|sealed|new|the|of|and|psa10|"
    r"one|piece|pokemon|pokémon|mtg|nba|nfl|mlb|nascar|panini|fleer|topps|prizm|bowman|chrome|base|set)\b",
    re.I,
)


def _grade_key(grader: str | None, grade: str | None, sealed: bool) -> str:
    if grader and grade:
        g = grader.upper().replace("BECKETT", "BGS")
        num = grade.rstrip("0").rstrip(".") if "." in grade else grade
        return f"{g}_{num}"
    return "SEALED" if sealed else "RAW_NM"


def parse_title_regex(raw_title: str) -> ParsedCollectible:
    title = " ".join(raw_title.split())
    low = f" {title.lower()} "

    year_m = _YEAR.search(title)
    grade_m = _GRADE.search(title)
    grader = grade_m.group(1).upper().replace("BECKETT", "BGS") if grade_m else None
    grade = grade_m.group(2) if grade_m else None

    card_number = None
    for rx in (_TCG_CODE, _SLASH_NUM, _HASH_NUM):
        m = rx.search(title)
        if m:
            card_number = m.group(1).upper()
            break

    category, franchise = None, None
    if card_number and _TCG_CODE.fullmatch(card_number):
        category, franchise = "one_piece", "One Piece"
    else:
        for cat, fr, kws in _CATEGORY_KEYWORDS:
            if any(k in low for k in kws):
                category, franchise = cat, fr
                break
    if category == "sports" or category is None:
        for sport, kws in _SPORT_KEYWORDS.items():
            if any(k in low for k in kws):
                category, franchise = "sports", sport
                break

    is_sealed = bool(_SEALED.search(title)) and not grader
    if is_sealed and category is None:
        category = "sealed"

    set_name = next((s.title() for s in _SET_KEYWORDS if s in low), None)
    variant = next((v.title() for v in _VARIANTS if v in low), None)

    # Name = what's left after stripping structured tokens and noise words
    stripped = title
    for rx in (_GRADE, _TCG_CODE, _SLASH_NUM, _HASH_NUM, _YEAR, _LOT, _REPACK):
        stripped = rx.sub(" ", stripped)
    for v in _VARIANTS:
        stripped = re.sub(re.escape(v), " ", stripped, flags=re.I)
    stripped = _NOISE.sub(" ", stripped)
    stripped = re.sub(r"[^\w\s.'-]", " ", stripped)
    stripped = re.sub(r"\b\d+\b", " ", stripped)
    name = " ".join(stripped.split()).strip(" -.") or None

    return ParsedCollectible(
        raw_title=raw_title,
        category=category,
        franchise_or_sport=franchise,
        release_year=int(year_m.group(1)) if year_m else None,
        name=name,
        set_name=set_name,
        card_number=card_number,
        variant_or_parallel=variant,
        grader=grader,
        grade=grade,
        condition_or_grade=_grade_key(grader, grade, is_sealed),
        is_lot=bool(_LOT.search(title)),
        is_repack=bool(_REPACK.search(title)),
        parser="regex",
    )


# --------------------------------------------------------------------------- LLM parser

_SYSTEM_PROMPT = (
    "You normalize trading card / collectibles marketplace listing titles into structured fields. "
    "Categories: pokemon, mtg, one_piece, yugioh, lorcana, sports, comics, sealed, collectibles. "
    "card_number keeps the printed format (e.g. 'OP05-119', '4/102', '280'). grade is numeric text ('10', '9.5'). "
    "Set is_lot for multi-card bundles and is_repack for repacks/mystery packs. Use null when unknown."
)


async def _parse_title_llm(raw_title: str) -> ParsedCollectible:
    from openai import AsyncOpenAI

    settings = get_settings()
    client = AsyncOpenAI(api_key=settings.openai_api_key, timeout=15.0)
    completion = await client.chat.completions.parse(
        model=settings.openai_model,
        messages=[{"role": "system", "content": _SYSTEM_PROMPT}, {"role": "user", "content": raw_title}],
        response_format=_LLMParsed,
        temperature=0,
    )
    parsed = completion.choices[0].message.parsed
    if parsed is None:
        raise ValueError("LLM returned no parsed content")
    data = parsed.model_dump()
    sealed = data.get("category") == "sealed"
    return ParsedCollectible(
        raw_title=raw_title,
        **data,
        condition_or_grade=_grade_key(data.get("grader"), data.get("grade"), sealed),
        parser="llm",
    )


async def parse_listing_title(raw_title: str) -> ParsedCollectible:
    """Parse a raw marketplace title. LLM when configured, deterministic regex otherwise / on failure."""
    if get_settings().openai_api_key:
        try:
            result = await _parse_title_llm(raw_title)
            # Regex lot/repack detection is a cheap safety net on top of the LLM.
            regex = parse_title_regex(raw_title)
            result.is_lot = result.is_lot or regex.is_lot
            result.is_repack = result.is_repack or regex.is_repack
            return result
        except Exception as exc:  # noqa: BLE001 - any LLM failure degrades to regex
            log.warning("LLM title parse failed, using regex fallback: %s", exc)
    return parse_title_regex(raw_title)
