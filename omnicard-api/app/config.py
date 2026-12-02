from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "OmniCard Collectibles Intelligence API"
    environment: Literal["development", "test", "production"] = "development"

    database_url: str = "postgresql+asyncpg://omnicard:omnicard@localhost:5432/collectibles_db"
    redis_url: str = "redis://localhost:6379/0"

    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    pokemontcg_api_key: str = ""

    master_admin_key: str = ""
    sandbox_api_key: str = "dev-sandbox-key"
    sandbox_daily_limit: int = 10_000

    vision_mode: Literal["auto", "siglip", "fallback"] = "auto"
    siglip_model_id: str = "google/siglip-base-patch16-224"

    valuation_cache_ttl_seconds: int = 900
    public_base_url: str = "http://localhost:8000"

    @property
    def is_dev(self) -> bool:
        return self.environment in ("development", "test")

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgresql")


@lru_cache
def get_settings() -> Settings:
    return Settings()
