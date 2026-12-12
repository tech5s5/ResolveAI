from __future__ import annotations

import logging
import time
from typing import Any

import redis

logger = logging.getLogger(__name__)


class RedisUnavailableError(RuntimeError):
    """Raised in production when Redis is unreachable for security-critical operations."""


class RedisStore:
    """Redis wrapper for rate limiting, token revocation, and tenant-scoped caching.

    In production (`require_redis=True`), Redis unavailability fails closed with
    `RedisUnavailableError` instead of silently falling back to in-memory state.
    """

    def __init__(self, redis_url: str | None = None, *, require_redis: bool = False):
        self.redis_url = redis_url
        self.require_redis = require_redis
        self._client: Any = None
        self.backend_name = "memory"

        if redis_url:
            try:
                client = redis.Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
                client.ping()
                self._client = client
                self.backend_name = "redis"
                logger.info("Connected to Redis at %s", redis_url.split("@")[-1])
                return
            except Exception as exc:
                if require_redis:
                    raise RedisUnavailableError(f"Production Redis connection failed: {exc}") from exc
                logger.warning("Redis unavailable (%s); falling back to FakeRedis in non-production", exc)
        elif require_redis:
            raise RedisUnavailableError("REDIS_URL is required in production mode")

        try:
            import fakeredis

            self._client = fakeredis.FakeRedis(decode_responses=True)
            self.backend_name = "fakeredis"
        except Exception:
            self._client = None
            self.backend_name = "memory"
        self._mem_kv: dict[str, tuple[str, float]] = {}
        self._mem_rates: dict[str, tuple[int, float]] = {}

    def _ensure_available_for_security(self) -> None:
        if self.require_redis and (self._client is None or self.backend_name != "redis"):
            raise RedisUnavailableError("Redis security store is required in production")

    def ping(self) -> bool:
        if self._client is not None:
            try:
                return bool(self._client.ping())
            except Exception:
                return False
        return not self.require_redis

    def revoke_jti(self, jti: str, ttl_seconds: int) -> None:
        self._ensure_available_for_security()
        key = f"revoked_jti:{jti}"
        if self._client is not None:
            try:
                self._client.setex(key, max(1, ttl_seconds), "1")
                return
            except Exception as exc:
                if self.require_redis:
                    raise RedisUnavailableError(f"Redis revoke_jti failed: {exc}") from exc
        self._mem_kv[key] = ("1", time.time() + max(1, ttl_seconds))

    def is_jti_revoked(self, jti: str) -> bool:
        self._ensure_available_for_security()
        key = f"revoked_jti:{jti}"
        if self._client is not None:
            try:
                return bool(self._client.exists(key))
            except Exception as exc:
                if self.require_redis:
                    raise RedisUnavailableError(f"Redis is_jti_revoked failed: {exc}") from exc
        item = self._mem_kv.get(key)
        if not item:
            return False
        if item[1] < time.time():
            self._mem_kv.pop(key, None)
            return False
        return True

    def check_rate_limit(self, bucket_key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        """Fixed-window counter rate limiter. Returns (allowed, remaining)."""
        self._ensure_available_for_security()
        key = f"ratelimit:{bucket_key}"
        if self._client is not None:
            try:
                pipe = self._client.pipeline()
                pipe.incr(key)
                pipe.ttl(key)
                count, ttl = pipe.execute()
                if int(ttl) < 0:
                    self._client.expire(key, window_seconds)
                count_int = int(count)
                return count_int <= limit, max(0, limit - count_int)
            except Exception as exc:
                if self.require_redis:
                    raise RedisUnavailableError(f"Redis check_rate_limit failed: {exc}") from exc

        now = time.time()
        current, expires_at = self._mem_rates.get(key, (0, now + window_seconds))
        if expires_at < now:
            current = 0
            expires_at = now + window_seconds
        current += 1
        self._mem_rates[key] = (current, expires_at)
        return current <= limit, max(0, limit - current)

    @staticmethod
    def _tenant_cache_key(organization_id: str, key: str) -> str:
        if not organization_id:
            raise ValueError("organization_id is required for tenant-scoped cache keys")
        return f"cache:tenant:{organization_id}:{key}"

    def set_cache(self, organization_id: str, key: str, value: str, ttl_seconds: int = 300) -> None:
        scoped_key = self._tenant_cache_key(organization_id, key)
        if self._client is not None:
            try:
                self._client.setex(scoped_key, max(1, ttl_seconds), value)
                return
            except Exception as exc:
                if self.require_redis:
                    raise RedisUnavailableError(f"Redis set_cache failed: {exc}") from exc
        self._mem_kv[scoped_key] = (value, time.time() + max(1, ttl_seconds))

    def get_cache(self, organization_id: str, key: str) -> str | None:
        scoped_key = self._tenant_cache_key(organization_id, key)
        if self._client is not None:
            try:
                return self._client.get(scoped_key)
            except Exception as exc:
                if self.require_redis:
                    raise RedisUnavailableError(f"Redis get_cache failed: {exc}") from exc
        item = self._mem_kv.get(scoped_key)
        if not item:
            return None
        if item[1] < time.time():
            self._mem_kv.pop(scoped_key, None)
            return None
        return item[0]
