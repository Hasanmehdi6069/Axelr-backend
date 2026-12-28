# api/state.py
"""
AXELR API — shared mutable runtime state.
==========================================
Every long-lived, boot-time-populated object lives here once. Other modules
consume via ``from .state import state`` and access attributes at *call*
time (never at import time), so the values populated during ``lifespan``
are always visible.

Also hosts:
  * ``get_object_id()``                — Mongo ObjectId when DB is up
  * ``init_db`` / ``init_redis`` / ``init_qstash`` (+ ``shutdown_state``)
  * Async Redis JSON wrappers: ``get_redis_cache``, etc.
  * ``limiter``                        — slowapi rate limiter

Finalized: optional deps no longer kill import (slowapi was guarded, the
rest were not), mutable state is per-instance not class-shared, boot
helpers return bool and close what they replace, and the rate-limit key
no longer trusts the bearer token (random fake tokens each got a fresh
bucket, which is a limiter bypass).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import json
import logging
import os
import threading
import time
from typing import Any, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("axelr.state")

# ── Optional deps (guarded: a missing package degrades, never kills boot) ──
try:
    import httpx
except ImportError:
    httpx = None  # type: ignore
try:
    import redis.asyncio as aioredis
except ImportError:
    aioredis = None  # type: ignore
try:
    from bson import ObjectId
except ImportError:
    ObjectId = None  # type: ignore
try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None  # type: ignore
try:
    from cachetools import TTLCache
except ImportError:
    class TTLCache(dict):  # type: ignore
        """Minimal TTL cache fallback: get/set/clear/pop/contains/len."""
        def __init__(self, maxsize=3000, ttl=3600):
            super().__init__()
            self.maxsize, self.ttl, self._expiry = maxsize, ttl, {}

        def __setitem__(self, key, value):
            if key not in self and len(self) >= self.maxsize:
                self.pop(next(iter(self)), None)
            super().__setitem__(key, value)
            self._expiry[key] = time.time() + self.ttl

        def get(self, key, default=None):
            if key in self and self._expiry.get(key, 0) < time.time():
                self.pop(key, None)
                return default
            return super().get(key, default)

        def pop(self, key, default=None):
            self._expiry.pop(key, None)
            return super().pop(key, default)

        def clear(self):
            self._expiry.clear()
            super().clear()


try:
    from .config import MONGO_URI, REDIS_URL, get_http_client
except Exception:  # flat layout or no config module: env is the fallback
    try:
        from config import MONGO_URI, REDIS_URL, get_http_client  # type: ignore
    except Exception:
        MONGO_URI = os.environ.get("MONGO_URI", "")
        REDIS_URL = os.environ.get("REDIS_URL", "")
        _http_client = None

        def get_http_client():  # type: ignore
            global _http_client
            if httpx is None:
                raise RuntimeError("httpx_unavailable")
            if _http_client is None:
                _http_client = httpx.AsyncClient(timeout=30.0)
            return _http_client


# ── Slowapi (guarded) ────────────────────────────────────────────────────────
try:
    _slowapi = importlib.import_module("slowapi")
    Limiter = _slowapi.Limiter
    _rate_limit_exceeded_handler = _slowapi._rate_limit_exceeded_handler
    RateLimitExceeded = importlib.import_module("slowapi.errors").RateLimitExceeded
except ImportError:
    class Limiter:  # type: ignore
        def __init__(self, *a, **kw):
            pass

        def limit(self, *a, **kw):
            return lambda f: f

    class RateLimitExceeded(Exception):
        pass

    def _rate_limit_exceeded_handler(request, exc):  # type: ignore
        return JSONResponse(
            status_code=429,
            content={"detail": "Your current access level has reached its execution "
                               "threshold. Upgrade for expanded capabilities."},
        )


def _ratelimit_key(request: Request) -> str:
    """Authenticated user if auth middleware set one, else client IP.
    Never the raw bearer token: unauthenticated callers could rotate fake
    tokens for unlimited fresh buckets. Behind a proxy, client IP is the
    proxy unless the server is run with trusted proxy headers, so per-user
    keys matter there; X-Forwarded-For is not trusted blindly here."""
    user_id = getattr(getattr(request, "state", None), "user_id", None)
    if user_id:
        return "user:" + hashlib.sha256(str(user_id).encode()).hexdigest()[:24]
    return request.client.host if request.client else "unknown"


limiter = Limiter(key_func=_ratelimit_key, default_limits=[])


# ── Mutable state container ──────────────────────────────────────────────────
class _AppState:
    """Every long-lived runtime object, populated at boot by ``init_*()``
    and consumed by route handlers *at call time*. Instance attributes,
    not class attributes: dicts/caches must not be shared across instances."""

    def __init__(self) -> None:
        # MongoDB
        self.client: Any = None
        self.db: Any = None
        self.users_col: Any = None
        self.sessions_col: Any = None
        self.reports_col: Any = None
        self.pr_reports_col: Any = None
        self.projects_col: Any = None
        self.db_available: bool = False

        # Redis / QStash
        self.redis_client: Any = None
        self.redis_available: bool = False
        self.qstash_available: bool = False

        # Hot-process cache, shared by AI responses + enhancer.
        # NOTE: maxsize counts entries, not bytes. 3000 large responses can
        # exceed the memory guard hard limit on their own.
        self.ai_cache: Any = TTLCache(maxsize=3000, ttl=3600)
        self._ai_cache_lock = threading.Lock()

        # Provider metrics / cooldowns
        self.provider_latency: dict = {}
        self.provider_health: dict = {}

        # Distributed circuit breaker (Redis-backed)
        self.circuit_breaker: Any = None

        # Elite service holders (set in lifespan)
        self.intent_classifier: Any = None
        self.context_registry: Any = None
        self.dependency_tracker: Any = None
        self.critic_agent: Any = None
        self.self_healer: Any = None
        self.pr_defense: Any = None
        self.touch_fix_engine: Any = None
        self.orchestrator: Any = None
        self.global_ai_router: Any = None

        # Sub-module instances (conversation memory, repo indexer, test loop)
        self.conversation_memory: Any = None
        self.repo_indexer: Any = None
        self.test_loop: Any = None
        self.memory_guard: Any = None

        # Cascade / twin / memory bus (populated in lifespan)
        self.provider_cascade: Any = None
        self.twin_engine: Any = None
        self.memory_bus: Any = None
        # Stateless services (constructed once at import of app.py)
        self.code_guard: Any = None
        self.intent_router: Any = None
        self.semantic_cache: Any = None
        self.hot_swap_engine: Any = None
        # Provider validation cache (Redis key constants)
        self.PROVIDER_VALIDATION_KEY: str = "axelr:provider:validation"
        self.PROVIDER_VALIDATION_TTL: int = 300

        # PayPal token cache (used by integrations.py)
        self.paypal_access_token: Optional[str] = None
        self.paypal_token_expiry: float = 0.0

        # Supabase audit tier
        self.supabase: Any = None
        self.supabase_bucket: Optional[str] = None

        self.start_time: Optional[float] = None

    def trim_caches(self) -> None:
        """Memory-guard trim callback. Register in lifespan:
        get_memory_guard().register_trim_callback(state.trim_caches)"""
        with self._ai_cache_lock:
            self.ai_cache.clear()
        clear = getattr(self.semantic_cache, "clear", None)
        if callable(clear) and not asyncio.iscoroutinefunction(clear):
            with contextlib.suppress(Exception):
                clear()

    def status(self) -> dict:
        """Health snapshot. No secrets, no connection strings."""
        return {
            "db_available": self.db_available,
            "redis_available": self.redis_available,
            "qstash_available": self.qstash_available,
            "ai_cache_entries": len(self.ai_cache),
            "providers_tracked": len(self.provider_health),
            "uptime_s": round(time.time() - self.start_time, 1) if self.start_time else None,
        }


state = _AppState()
app_state = state  # backward-compat alias


def get_object_id():
    """Return the ObjectId class when Mongo is up, else ``None``."""
    return ObjectId if state.db_available else None


# ── In-memory TTL cache fallback for when Redis is unavailable ───────────────
_webauthn_challenge_cache = TTLCache(maxsize=1000, ttl=300)
_cache_lock = threading.Lock()

# ── Redis wrappers (async, JSON) ─────────────────────────────────────────────
async def get_redis_cache(key: str) -> Any:
    """None on miss and on error; callers needing the distinction must
    check state.redis_available first. Falls back to in-memory cache
    when Redis is unavailable (for WebAuthn challenges)."""
    if state.redis_client:
        try:
            data = await state.redis_client.get(key)
            return json.loads(data) if data else None
        except Exception as e:
            logger.warning("redis_get_failed key=%s error=%s", key, e)

    # Fallback to in-memory cache for WebAuthn challenges
    with _cache_lock:
        if key.startswith("webauthn_challenge:"):
            return _webauthn_challenge_cache.get(key)
    return None


async def set_redis_cache(key: str, value: Any, ttl: int) -> bool:
    if state.redis_client:
        try:
            await state.redis_client.setex(key, max(1, int(ttl)), json.dumps(value))
            return True
        except Exception as e:
            logger.warning("redis_set_failed key=%s error=%s", key, e)

    # Fallback to in-memory cache for WebAuthn challenges
    with _cache_lock:
        if key.startswith("webauthn_challenge:"):
            _webauthn_challenge_cache[key] = value
            return True
    return False


async def delete_redis_cache(key: str) -> bool:
    if state.redis_client:
        try:
            await state.redis_client.delete(key)
            return True
        except Exception as e:
            logger.warning("redis_delete_failed key=%s error=%s", key, e)

    # Fallback to in-memory cache for WebAuthn challenges
    with _cache_lock:
        if key.startswith("webauthn_challenge:"):
            _webauthn_challenge_cache.pop(key, None)
            return True
    return False


# ── Boot helpers ─────────────────────────────────────────────────────────────
async def init_redis() -> bool:
    """Connect to Redis if configured. Never raises. Returns availability."""
    if aioredis is None:
        logger.warning("redis_package_unavailable")
        state.redis_available = False
        return False
    if not REDIS_URL or not REDIS_URL.startswith(("redis://", "rediss://", "unix://")):
        logger.info("redis_not_configured")
        state.redis_available = False
        return False
    temp_client = None
    try:
        temp_client = aioredis.from_url(REDIS_URL, decode_responses=True,
                                        max_connections=10)
        if not await temp_client.ping():
            logger.warning("redis_ping_failed")
            await temp_client.aclose()
            state.redis_available = False
            return False
    except Exception as e:
        if temp_client is not None:
            with contextlib.suppress(Exception):
                await temp_client.aclose()
        logger.warning("redis_connect_failed error=%s", e)
        state.redis_client, state.redis_available = None, False
        return False
    old, state.redis_client = state.redis_client, temp_client
    state.redis_available = True
    if old is not None:
        with contextlib.suppress(Exception):
            await old.aclose()
    logger.info("redis_connected")
    return True


async def init_db() -> bool:
    """Connect to MongoDB. Never raises; flips ``db_available`` accordingly."""
    if AsyncIOMotorClient is None:
        logger.critical("motor_package_unavailable_degraded_mode")
        state.db_available = False
        return False
    if not MONGO_URI:
        logger.critical("mongo_unavailable_degraded_mode")
        state.db_available = False
        return False

    last_err: Optional[Exception] = None
    for attempt in range(3):
        temp_client = None
        try:
            temp_client = AsyncIOMotorClient(
                MONGO_URI, serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000, maxPoolSize=20)
            await temp_client.admin.command("ping")
            try:
                db = temp_client.get_default_database()
            except Exception:
                db = temp_client[os.environ.get("MONGO_DB_NAME", "NexusDB")]
            old = state.client
            state.client, state.db = temp_client, db
            state.users_col = db.users
            state.sessions_col = db.conversations  # legacy name preserved
            state.reports_col = db.reports
            state.pr_reports_col = db.pr_reports
            state.projects_col = db.projects
            state.db_available = True
            if old is not None and old is not temp_client:
                with contextlib.suppress(Exception):
                    old.close()
            logger.info("mongo_connected attempt=%d", attempt + 1)
            return True
        except Exception as e:
            last_err = e
            if temp_client is not None:
                with contextlib.suppress(Exception):
                    temp_client.close()
            logger.warning("mongodb_connection_failed attempt=%d error=%s", attempt + 1, e)
            if attempt < 2:
                await asyncio.sleep(1)

    logger.critical("mongodb_unavailable_all_retries_failed error=%s", last_err)
    state.client = state.db = state.users_col = state.sessions_col = None
    state.reports_col = state.pr_reports_col = state.projects_col = None
    state.db_available = False
    return False


async def init_qstash() -> bool:
    """Best-effort validation of QStash token. Never raises.
    Sets state.qstash_available. Also warns if the webhook signing key is
    missing, because the webhook fails closed without it."""
    token = (os.getenv("QSTASH_TOKEN") or "").strip()
    base = (os.getenv("QSTASH_URL") or "https://qstash.upstash.io").strip().rstrip("/")
    signing = (os.getenv("QSTASH_CURRENT_SIGNING_KEY")
               or os.getenv("UPSTASH_QSTASH_CURRENT_SIGNING_KEY") or "").strip()
    if not signing:
        logger.warning("qstash_signing_key_missing_webhook_will_reject")
    if not token:
        logger.info("qstash_not_configured")
        state.qstash_available = False
        return False
    if len(token) < 20:
        logger.warning("qstash_token_too_short")
        state.qstash_available = False
        return False
    if httpx is None:
        logger.warning("httpx_unavailable_qstash_unchecked")
        state.qstash_available = False
        return False
    try:
        client = get_http_client()
        r = await client.get(f"{base}/v2/events",
                             headers={"Authorization": f"Bearer {token}"}, timeout=10.0)
        if r.status_code == 401:
            logger.error("qstash_unauthorized")
            state.qstash_available = False
            return False
        r.raise_for_status()
        state.qstash_available = True
        logger.info("qstash_configured")
        return True
    except Exception as e:
        logger.error("qstash_check_failed error=%s", e)
        state.qstash_available = False
        return False


async def shutdown_state() -> None:
    """Close Redis and Mongo. Call from lifespan shutdown; previously
    nothing ever closed them."""
    if state.redis_client is not None:
        with contextlib.suppress(Exception):
            await state.redis_client.aclose()
        state.redis_client, state.redis_available = None, False
    if state.client is not None:
        with contextlib.suppress(Exception):
            state.client.close()
        state.client = state.db = None
        state.users_col = state.sessions_col = state.reports_col = None
        state.pr_reports_col = state.projects_col = None
        state.db_available = False
    logger.info("state_shutdown_complete")


__all__ = [
    "RateLimitExceeded", "_rate_limit_exceeded_handler", "app_state",
    "delete_redis_cache", "get_object_id", "get_redis_cache",
    "init_db", "init_qstash", "init_redis", "limiter",
    "set_redis_cache", "shutdown_state", "state",
]
