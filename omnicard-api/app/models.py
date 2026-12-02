import uuid
from datetime import UTC, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

EMBEDDING_DIM = 768

CATEGORIES = ("pokemon", "mtg", "one_piece", "yugioh", "lorcana", "sports", "comics", "sealed", "collectibles")
SOURCES = ("ebay", "tcgplayer", "scryfall", "cardmarket")
GRADES = ("RAW_NM", "PSA_10", "PSA_9", "BGS_9.5", "CGC_10", "SGC_10", "SEALED")

JSONType = JSON().with_variant(JSONB(), "postgresql")


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


class CollectibleItem(Base):
    __tablename__ = "collectible_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    category: Mapped[str] = mapped_column(String(32), index=True)
    franchise_or_sport: Mapped[str | None] = mapped_column(String(128), index=True)
    set_name: Mapped[str | None] = mapped_column(String(256), index=True)
    release_year: Mapped[int | None] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(512), index=True)
    card_number: Mapped[str | None] = mapped_column(String(64), index=True)
    variant_or_parallel: Mapped[str | None] = mapped_column(String(256))
    attributes: Mapped[dict] = mapped_column(JSONType, default=dict)
    reference_image_url: Mapped[str | None] = mapped_column(Text)
    image_embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    sales: Mapped[list["MarketSale"]] = relationship(back_populates="item", cascade="all, delete-orphan")
    certs: Mapped[list["GradedCert"]] = relationship(back_populates="item", cascade="all, delete-orphan")

    __table_args__ = (
        Index(
            "ix_collectible_items_image_embedding_hnsw",
            "image_embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"image_embedding": "vector_cosine_ops"},
        ),
    )


class MarketSale(Base):
    __tablename__ = "market_sales"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("collectible_items.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    condition_or_grade: Mapped[str] = mapped_column(String(16), index=True)
    price_usd: Mapped[float] = mapped_column(Float)
    sold_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    listing_title: Mapped[str] = mapped_column(Text)
    external_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    item: Mapped[CollectibleItem] = relationship(back_populates="sales")

    __table_args__ = (Index("ix_market_sales_item_grade_sold", "item_id", "condition_or_grade", "sold_at"),)


class GradedCert(Base):
    __tablename__ = "graded_certs"

    cert_key: Mapped[str] = mapped_column(String(64), primary_key=True)  # e.g. "PSA:84920192"
    grader: Mapped[str] = mapped_column(String(16), index=True)
    cert_number: Mapped[str] = mapped_column(String(32))
    grade: Mapped[str] = mapped_column(String(8))
    pop_higher: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pop_same: Mapped[int | None] = mapped_column(Integer, nullable=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("collectible_items.id", ondelete="CASCADE"), index=True)

    item: Mapped[CollectibleItem] = relationship(back_populates="certs")


class ApiKey(Base):
    __tablename__ = "api_keys"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_name: Mapped[str] = mapped_column(String(128))
    tier: Mapped[str] = mapped_column(String(16), default="free")  # free | pro | enterprise
    daily_limit: Mapped[int] = mapped_column(Integer, default=1000)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
