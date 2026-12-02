"""X-API-Key auth, daily rate limiting and the hot cache.

Redis (redis.asyncio) is the primary store. If Redis is unreachable the API keeps serving with a
process-local fallback, so local dev / tests / MCP discovery never hard-fail on infrastructure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, Response, Security, status
from fastapi.security import APIKeyHeader
from redis import asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import ApiKey

log = logging.getLogger(__name__)

api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="API key. In development, `dev-sandbox-key` (or no key) is accepted.",
)

TIER_LIMITS = {"free": 1_000, "pro": 50_000, "enterprise": 1_000_000}


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


# --------------------------------------------------------------------------- KV store (Redis + fallback)


class KVStore:
    def __init__(self) -> None:
        self._redis: aioredis.Redis | None = None
        self._retry_at = 0.0
        self._mem: dict[str, tuple[Any, float | None]] = {}

    async def redis(self) -> aioredis.Redis | None:
        if self._redis is not None:
            return self._redis
        if time.monotonic() < self._retry_at:
            return None
        client = aioredis.from_url(
            get_settings().redis_url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=1.0
        )
        try:
            await client.ping()
            self._redis = client
            return client
        except Exception as exc:  # noqa: BLE001
            log.warning("Redis unavailable (%s); using in-memory fallback", exc)
            await client.aclose()
            self._retry_at = time.monotonic() + 30
            return None

    def _drop(self, exc: Exception) -> None:
        log.warning("Redis error (%s); falling back to memory", exc)
        self._redis = None
        self._retry_at = time.monotonic() + 30

    def _mem_get(self, key: str) -> Any:
        hit = self._mem.get(key)
        if hit is None:
            return None
        value, exp = hit
        if exp is not None and exp < time.time():
            self._mem.pop(key, None)
            return None
        return value

    async def status(self) -> str:
        r = await self.redis()
        return "ok" if r is not None else "unavailable (in-memory fallback)"

    async def incr(self, key: str, ttl: int) -> int:
        r = await self.redis()
        if r is not None:
            try:
                async with r.pipeline(transaction=True) as pipe:
                    pipe.incr(key)
                    pipe.expire(key, ttl, nx=True)
                    count, _ = await pipe.execute()
                return int(count)
            except Exception as exc:  # noqa: BLE001
                self._drop(exc)
        count = int(self._mem_get(key) or 0) + 1
        self._mem[key] = (count, time.time() + ttl)
        return count

    async def get_json(self, key: str) -> Any:
        r = await self.redis()
        if r is not None:
            try:
                raw = await r.get(key)
                return json.loads(raw) if raw else None
            except Exception as exc:  # noqa: BLE001
                self._drop(exc)
        return self._mem_get(key)

    async def set_json(self, key: str, value: Any, ttl: int) -> None:
        r = await self.redis()
        if r is not None:
            try:
                await r.set(key, json.dumps(value, default=str), ex=ttl)
                return
            except Exception as exc:  # noqa: BLE001
                self._drop(exc)
        self._mem[key] = (json.loads(json.dumps(value, default=str)), time.time() + ttl)

    async def delete_prefix(self, prefix: str) -> int:
        removed = 0
        r = await self.redis()
        if r is not None:
            try:
                async for k in r.scan_iter(match=f"{prefix}*", count=500):
                    removed += await r.delete(k)
            except Exception as exc:  # noqa: BLE001
                self._drop(exc)
        for k in [k for k in self._mem if k.startswith(prefix)]:
            self._mem.pop(k, None)
            removed += 1
        return removed

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None


kv = KVStore()


# --------------------------------------------------------------------------- auth + rate limiting


@dataclass
class Principal:
    key_id: str
    owner_name: str
    tier: str
    daily_limit: int
    is_admin: bool = False
    is_sandbox: bool = False


async def _resolve(raw_key: str | None, session: AsyncSession) -> Principal:
    settings = get_settings()
    if settings.master_admin_key and raw_key == settings.master_admin_key:
        return Principal(hash_key(raw_key), "master-admin", "enterprise", TIER_LIMITS["enterprise"], is_admin=True)
    if settings.is_dev and (not raw_key or raw_key == settings.sandbox_api_key):
        return Principal("sandbox", "dev-sandbox", "free", settings.sandbox_daily_limit, is_sandbox=True)
    if not raw_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing X-API-Key header")
    record = await session.get(ApiKey, hash_key(raw_key))
    if record is None or not record.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or inactive API key")
    return Principal(record.key_hash, record.owner_name, record.tier, record.daily_limit)


async def require_api_key(
    response: Response,
    raw_key: str | None = Security(api_key_header),
    session: AsyncSession = Depends(get_session),
) -> Principal:
    principal = await _resolve(raw_key, session)
    now = datetime.now(UTC)
    bucket = f"ratelimit:{principal.key_id[:24]}:{now:%Y-%m-%d}"
    count = await kv.incr(bucket, ttl=2 * 86400)
    remaining = max(principal.daily_limit - count, 0)
    reset = int((datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC) - now).total_seconds())
    response.headers["X-RateLimit-Limit"] = str(principal.daily_limit)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    response.headers["X-RateLimit-Tier"] = principal.tier
    if count > principal.daily_limit:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Daily limit of {principal.daily_limit} requests exceeded for tier '{principal.tier}'",
            headers={"Retry-After": str(reset)},
        )
    return principal


async def require_admin(principal: Principal = Depends(require_api_key)) -> Principal:
    if principal.is_admin or principal.tier == "enterprise" or (principal.is_sandbox and get_settings().is_dev):
        return principal
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin or enterprise API key required")
