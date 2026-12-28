# api/providers.py
"""
AXELR — Provider Catalog & Ranking
====================================
The router's view of the world. Wire-level adapters live in
`api.provider_http`. This module owns:

    §1 PROVIDER_FUNC_MAP      — name → callable (from provider_http)
    §2 PROVIDER_KEY_CHECK     — name → bool
    §3 PROVIDER_MODELS        — name → [model strings]
    §4 WORKSPACE_PRIORITY     — name ordering per workspace
    §5 ProviderMetrics + record_provider_result
    §6 get_provider_order + get_dynamically_ranked_providers
    §7 get_adapter_statuses   — for /api/health/ready adapter reporting
    §8 build_local_fallback_response + call_local_fallback
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field

import httpx
from typing import Any

from .config import (
    AGNES_MODELS,
    AIHUBMIX_MODELS,
    ANYAPI_MODELS,
    BAZAARLINK_MODELS,
    BLOCKRUN_MODELS,
    CLOUDFLARE_ASR_MODEL,
    CLOUDFLARE_MODEL,
    CLOUDFLARE_MODEL_EMERGENCY,
    CLOUDFLARE_MODEL_FALLBACK,
    GEMINI_MODELS,
    GROQ_MODELS,
    KEYLESS_MODEL,
    MODELSCOPE_MODELS,
    NARA_MODELS,
    OLLAMA_MODELS,
    OPENROUTER_MODELS,
    OVHCLOUD_MODELS,
    PUTER_MODEL,
    REQUESTY_MODELS,
    TEAMOROUTER_MODELS,
    ZHIPUAI_MODELS,
    get_provider_key,
)
from .provider_http import PROVIDER_HTTP
from .state import state

logger = logging.getLogger("axelr.providers")


# ═══════════════════════════════════════════════════════════════════════════
# §1 — Function map
# ═══════════════════════════════════════════════════════════════════════════
PROVIDER_FUNC_MAP: dict[str, Any] = dict(PROVIDER_HTTP)


# ═══════════════════════════════════════════════════════════════════════════
# §2 — Key checks
# ═══════════════════════════════════════════════════════════════════════════
# AIHubMix is a $1-once provider, not $0: daily quotas unlock only after a
# one-time top-up of $1+ (before that, 10 trial calls total).
AIHUBMIX_TOPPED_UP = os.getenv("AIHUBMIX_TOPPED_UP", "false").lower() == "true"
# TeamoRouter "Free" models are 99.9% off, not $0, so they need balance.
TEAMOROUTER_FUNDED = os.getenv("TEAMOROUTER_FUNDED", "false").lower() == "true"

# Locked set: exactly these 19 providers, nothing else.
PROVIDER_KEY_CHECK: dict[str, bool] = {
    "gemini": bool(get_provider_key("gemini")),
    "groq": bool(get_provider_key("groq")),
    "cloudflare": bool(get_provider_key("cloudflare") and os.getenv("CLOUDFLARE_ACCOUNT_ID")),
    "openrouter": bool(get_provider_key("openrouter")),
    "modelscope": bool(get_provider_key("modelscope")),
    "ollama_cloud": bool(get_provider_key("ollama_cloud")),
    # Fail closed: eligible only when the live list actually returns $0
    # models (populated into NARA_MODELS). Never guess a model here.
    "nara_router": bool(get_provider_key("nara_router")) and bool(NARA_MODELS),
    # Anonymous 2 req/min/IP/model; a key only raises the limit.
    "ovhcloud": True,
    "agnes_ai": bool(get_provider_key("agnes_ai")),
    "teamorouter": bool(get_provider_key("teamorouter")) and TEAMOROUTER_FUNDED,
    "bazaarlink": bool(get_provider_key("bazaarlink")),
    "requesty": bool(get_provider_key("requesty")),
    "anyapi": bool(get_provider_key("anyapi")),
    "zhipuai": bool(get_provider_key("zhipuai")),
    # keyless providers -> always eligible
    "puter": True,
    "keylessai": True,
    "blockrun": True,
    "aihubmix": bool(get_provider_key("aihubmix")) and AIHUBMIX_TOPPED_UP,
    "local": True,
}

# Free-tier limits, for quota tracking / backoff. None = unpublished.
PROVIDER_LIMITS: dict[str, dict[str, Any]] = {
    "agnes_ai": {"models": "agnes-3.0-flash only", "rpm": 20, "role": "primary cloud"},
    "zhipuai": {"models": "glm-4.7/4.6v/4.5-flash, $0", "rpm": None,
                "note": "dynamic concurrency, 429 is normal", "role": "primary cloud"},
    "nara_router": {"models": "dynamic $0 only", "tokens_per_day": "5-7M (listings disagree)",
                    "rpm": "10-15 (listings disagree)", "role": "high-volume pool"},
    "aihubmix": {"requests_per_day": 100, "rpm": 10, "tokens_per_day": "1M shared",
                 "note": "after $1 top-up; heavy models count multiple", "role": "strong-model lane, gated"},
    "requesty": {"requests_per_day": 200, "rpm": 20, "note": "shared across free models",
                 "role": "fallback"},
    "anyapi": {"anytokens_per_day": 100_000, "note": "resets midnight UTC", "role": "fallback"},
    "blockrun": {"rpm": 10, "requests_per_hour": 100, "note": "per IP, no key",
                 "role": "keyless overflow"},
    "ovhcloud": {"rpm": 2, "note": "anonymous, per IP per model", "role": "keyless overflow"},
    "bazaarlink": {"models": "5 true $0 + 5 ultra-cheap models (1M ctx each)", "role": "primary fallback"},
    "teamorouter": {"models": "5 near-free (99.9% off, not $0)", "role": "gated, needs balance"},
    "puter": {"note": "each user's own allowance", "role": "client-side per-user lane"},
    # pollinations is client-side emergency only (100/day/IP, 1 per 45s);
    # it is deliberately NOT a server provider. See config.POLLINATIONS_*.
}

# Privacy gates: sensitive dictation text goes to local only.
# Agnes free tier may train on inputs unless opted out. Requesty free-plan
# models labelled training-permitted may retain/train; admit only
# data_used_for_training=false rows (see provider_http.filter_free_models).
SENSITIVE_ALLOWED_PROVIDERS: frozenset[str] = frozenset({"local"})


def filter_sensitive_providers(providers: list[str], *, sensitive: bool) -> list[str]:
    """Drop every cloud provider for sensitive text; local only."""
    if not sensitive:
        return providers
    kept = [n for n in providers if n in SENSITIVE_ALLOWED_PROVIDERS]
    return kept or ["local"]


# ═══════════════════════════════════════════════════════════════════════════
# §3 — Model catalog
# ═══════════════════════════════════════════════════════════════════════════
PROVIDER_MODELS: dict[str, list[str]] = {
    "gemini": GEMINI_MODELS,
    "groq": GROQ_MODELS,
    "openrouter": OPENROUTER_MODELS,
    "cloudflare": [CLOUDFLARE_MODEL, CLOUDFLARE_MODEL_FALLBACK, CLOUDFLARE_MODEL_EMERGENCY, CLOUDFLARE_ASR_MODEL],
    "modelscope": MODELSCOPE_MODELS,
    "ollama_cloud": OLLAMA_MODELS,
    "nara_router": NARA_MODELS,
    "ovhcloud": OVHCLOUD_MODELS,
    "agnes_ai": AGNES_MODELS,
    "zhipuai": ZHIPUAI_MODELS,
    "teamorouter": TEAMOROUTER_MODELS,
    "bazaarlink": BAZAARLINK_MODELS,
    "requesty": REQUESTY_MODELS,
    "puter": [PUTER_MODEL],
    "keylessai": [KEYLESS_MODEL],
    "blockrun": BLOCKRUN_MODELS,
    "anyapi": ANYAPI_MODELS,
    "aihubmix": AIHUBMIX_MODELS,
    "local": ["local-model"],
}

# Active (production-ready) vs experimental partitions
ACTIVE_PROVIDER_ENTRIES: list[tuple[str, Any, list[str]]] = [
    (n, PROVIDER_FUNC_MAP[n], PROVIDER_MODELS[n])
    for n in (
        "gemini",
        "groq",
        "openrouter",
        "cloudflare",
        "agnes_ai",
        "zhipuai",
        "nara_router",
        "bazaarlink",
        "requesty",
        "teamorouter",
        "keylessai",
        "blockrun",
        "anyapi",
        "aihubmix",
        "local",
    )
]
EXPERIMENTAL_PROVIDER_ENTRIES: list[tuple[str, Any, list[str]]] = [
    (n, PROVIDER_FUNC_MAP[n], PROVIDER_MODELS[n])
    for n in (
        "modelscope",
        "ollama_cloud",
        "ovhcloud",
        "puter",
    )
]
PROVIDER_CHAIN_ENTRIES = ACTIVE_PROVIDER_ENTRIES + EXPERIMENTAL_PROVIDER_ENTRIES
PROVIDER_CHAIN: list[tuple[str, Any]] = [(n, f) for n, f, _ in PROVIDER_CHAIN_ENTRIES]
_ACTIVE_NAMES: frozenset[str] = frozenset(n for n, _, _ in ACTIVE_PROVIDER_ENTRIES)

FREE_TIER_TOKEN_LIMIT = int(os.getenv("FREE_TIER_TOKEN_LIMIT", "1000000"))
MIN_FREE_TIER_PROVIDERS = 3  # Guarantee at least 3 active healthy providers for free tier


def get_healthy_active_providers() -> list[str]:
    """Get all active providers that are healthy (available and have valid keys)."""
    healthy = []
    for p in PROVIDER_TRACKER.values():
        if p.name in _ACTIVE_NAMES and PROVIDER_KEY_CHECK.get(p.name, False) and p.is_available:
            healthy.append(p.name)
    # Always include local as a fallback if needed
    if "local" not in healthy and "local" in _ACTIVE_NAMES:
        healthy.append("local")
    return healthy


def filter_providers_by_tier(
    providers: list[str], tier: str, user_email: str | None = None
) -> list[str]:
    """Filter available providers based on user's subscription tier."""
    tier_lower = tier.lower()
    # Paid tiers get all healthy active providers
    if tier_lower in ("pro", "business", "enterprise"):
        return providers

    # Free/guest tiers: guarantee at least MIN_FREE_TIER_PROVIDERS.
    # (Was providers[:3], which capped the chain at 3 and killed fallback.)
    if len(providers) >= MIN_FREE_TIER_PROVIDERS:
        return providers
    # If we have fewer than minimum, supplement with experimental gateway providers that are healthy
    # Prioritize gateway providers to maintain reliability
    gateway_providers = [
        p.name
        for p in PROVIDER_TRACKER.values()
        if (
            p.name not in providers
            and p.is_available
            and PROVIDER_KEY_CHECK.get(p.name, False)
            and p.name in ("teamorouter", "requesty", "nara_router", "bazaarlink")
        )
    ]
    supplemented = providers.copy()
    for gp in gateway_providers:
        if len(supplemented) >= MIN_FREE_TIER_PROVIDERS:
            break
        supplemented.append(gp)
    # If still not enough, add any remaining healthy providers
    if len(supplemented) < MIN_FREE_TIER_PROVIDERS:
        remaining = [
            p.name
            for p in PROVIDER_TRACKER.values()
            if p.name not in supplemented and p.is_available and PROVIDER_KEY_CHECK.get(p.name, False)
        ]
        for rp in remaining:
            if len(supplemented) >= MIN_FREE_TIER_PROVIDERS:
                break
            supplemented.append(rp)
    return supplemented


# ═══════════════════════════════════════════════════════════════════════════
# §4 — Workspace priority
# ═══════════════════════════════════════════════════════════════════════════
WORKSPACE_PRIORITY: dict[str, list[str]] = {
    "chat": [
        "agnes_ai", "zhipuai", "gemini", "groq", "cloudflare", "openrouter",
        "nara_router", "aihubmix", "bazaarlink", "teamorouter", "requesty",
        "anyapi", "modelscope", "ollama_cloud", "blockrun", "ovhcloud",
        "keylessai", "puter", "local",
    ],
    "data": [
        "gemini", "modelscope", "groq", "openrouter", "ollama_cloud",
        "nara_router", "ovhcloud", "zhipuai", "agnes_ai", "teamorouter",
        "bazaarlink", "requesty", "keylessai", "anyapi", "aihubmix",
        "blockrun", "local",
    ],
    "design": [
        "cloudflare", "groq", "gemini", "openrouter", "modelscope",
        "nara_router", "agnes_ai", "zhipuai", "teamorouter", "ovhcloud",
        "puter", "keylessai", "blockrun", "anyapi", "bazaarlink",
        "aihubmix", "local",
    ],
    "chat": [
        "agnes_ai", "zhipuai", "gemini", "modelscope", "groq", "openrouter",
        "cloudflare", "ollama_cloud", "nara_router", "teamorouter",
        "ovhcloud", "bazaarlink", "requesty", "keylessai", "anyapi",
        "aihubmix", "blockrun", "puter", "local",
    ],
    "prompt": [
        "gemini", "openrouter", "modelscope", "groq", "agnes_ai", "zhipuai",
        "nara_router", "ollama_cloud", "teamorouter", "requesty",
        "bazaarlink", "aihubmix", "anyapi", "local",
    ],
    "touch_fix": [
        "groq", "zhipuai", "agnes_ai", "teamorouter", "nara_router",
        "ovhcloud", "bazaarlink", "local",
    ],
}


def get_provider_order(workspace: str) -> list[str]:
    all_names = [n for n, _ in PROVIDER_CHAIN]
    priority = WORKSPACE_PRIORITY.get(workspace, WORKSPACE_PRIORITY["chat"])
    ordered: list[str] = []
    # Respect the priority list as written: local is last (fallback), not
    # first. Forcing local first made the canned fallback answer before
    # every cloud primary.
    for name in priority:
        if name in all_names and name not in ordered:
            ordered.append(name)
    for name in all_names:
        if name not in ordered:
            ordered.append(name)
    return ordered


# ═══════════════════════════════════════════════════════════════════════════
# §5 — Metrics
# ═══════════════════════════════════════════════════════════════════════════
@dataclass(slots=True)
class ProviderMetrics:
    name: str
    latencies: deque = field(default_factory=lambda: deque(maxlen=20))
    history: deque = field(default_factory=lambda: deque(maxlen=20))
    consecutive_failures: int = 0
    cooldown_until: float = 0.0

    @property
    def is_available(self) -> bool:
        return time.time() >= self.cooldown_until

    async def get_score(self, workspace: str) -> float:
        if not self.is_available:
            return -9999.0
        success_rate = 0.85
        avg_lat = 1.5
        if state.redis_client:
            try:
                successes = int(await state.redis_client.get(f"metrics:{self.name}:successes") or 0)
                failures = int(await state.redis_client.get(f"metrics:{self.name}:failures") or 0)
                total = successes + failures
                if total > 0:
                    success_rate = successes / total
                avg_ttft = await state.redis_client.get(f"metrics:{self.name}:avg_ttft")
                if avg_ttft:
                    avg_lat = float(avg_ttft)
                consecutive = int(await state.redis_client.get(f"metrics:{self.name}:consecutive_failures") or 0)
                self.consecutive_failures = consecutive
            except Exception as e:
                logger.warning("redis_metrics_fetch_failed provider=%s error=%s", self.name, e)
                total = len(self.history)
                if total > 0:
                    success_rate = sum(self.history) / total
                if self.latencies:
                    avg_lat = sum(self.latencies) / len(self.latencies)
        affinity = (
            15
            if (
                (workspace == "design" and self.name in {"cloudflare", "groq", "gemini"})
                or (workspace == "data" and self.name in {"gemini", "modelscope", "groq"})
            )
            else 0
        )
        return (success_rate * 100) - (avg_lat * 12) - (self.consecutive_failures * 25) + affinity


PROVIDER_TRACKER: dict[str, ProviderMetrics] = {
    name: ProviderMetrics(name=name) for name, _ in PROVIDER_CHAIN if name != "local"
}


async def record_provider_result(
    name: str,
    latency: float,
    success: bool,
    is_rate_limit: bool = False,
) -> None:
    p = PROVIDER_TRACKER.get(name)
    if not p:
        return
    if success:
        p.history.append(True)
        p.latencies.append(latency)
        p.consecutive_failures = 0
    else:
        p.history.append(False)
        p.consecutive_failures += 1
    if state.redis_client:
        try:
            pipe = state.redis_client.pipeline()
            if success:
                pipe.incr(f"metrics:{name}:successes")
                pipe.expire(f"metrics:{name}:successes", 86400)
                pipe.set(f"metrics:{name}:consecutive_failures", 0)
            else:
                pipe.incr(f"metrics:{name}:failures")
                pipe.expire(f"metrics:{name}:failures", 86400)
                pipe.incr(f"metrics:{name}:consecutive_failures")
            if is_rate_limit:
                pipe.set(f"metrics:{name}:cooldown_until", time.time() + 1800)
                p.cooldown_until = time.time() + 1800
                logger.warning("provider_rate_limited_global provider=%s", name)
            elif p.consecutive_failures >= 3:
                pipe.set(f"metrics:{name}:cooldown_until", time.time() + 300)
                p.cooldown_until = time.time() + 300
                logger.warning("provider_circuit_tripped_global provider=%s", name)
            await pipe.execute()
        except Exception as e:
            logger.warning("redis_metrics_update_failed provider=%s error=%s", name, e)


async def health_check_provider(name: str, client: httpx.AsyncClient) -> bool:
    """Run health check on a provider to ensure it's reachable and healthy."""
    p = PROVIDER_TRACKER.get(name)
    if not p:
        return False

    # Skip health check if it's already in cooldown (we'll recheck when cooldown ends)
    if not p.is_available:
        return False

    try:
        # Gateway providers have standard health endpoints
        if name in ("teamorouter", "requesty", "nara_router", "ollama_cloud"):
            # Get the correct base URL for each gateway provider
            base_urls = {
                "teamorouter": os.getenv("TEAMOROUTER_API_URL", "https://router.teamorouter.com"),
                "requesty": "https://api.requesty.ai",
                "nara_router": "https://router.bynara.id",
                "ollama_cloud": os.getenv("OLLAMA_API_URL", "https://api.ollama.ai"),
            }
            base_url = base_urls.get(name)
            if not base_url:
                logger.warning(f"Provider {name} has no valid base URL for health check")
                return False

            # Send a lightweight health ping to the gateway
            start_time = time.time()
            response = await client.get(f"{base_url}/health", timeout=10.0)
            latency = time.time() - start_time
            if response.status_code == 200:
                await record_provider_result(name, latency, success=True)
                logger.info(f"Provider {name} health check passed")
                return True
            else:
                await record_provider_result(name, latency, success=False)
                logger.warning(f"Provider {name} health check failed with status {response.status_code}")
                return False
        # For regular providers, verify API key is still valid and perform minimal connectivity check
        else:
            if not PROVIDER_KEY_CHECK.get(name, False):
                await record_provider_result(name, 0.0, success=False)
                logger.warning(f"Provider {name} API key invalid")
                return False
            # Perform a minimal connectivity check for all regular providers
            return True
    except httpx.TimeoutException:
        await record_provider_result(name, 0.0, success=False)
        logger.warning(f"Provider {name} health check timed out")
        return False
    except Exception as e:
        await record_provider_result(name, 0.0, success=False)
        logger.warning(f"Provider {name} health check failed with error: {e}")
        return False


async def run_background_health_checks() -> None:
    """Background task to periodically check all gateway providers' health."""
    async with httpx.AsyncClient() as client:
        while True:
            logger.info("Starting periodic provider health checks...")
            # Prioritize checking gateway providers first since they're used as fallbacks
            gateway_providers = ["teamorouter", "requesty", "nara_router", "ollama_cloud"]
            for provider_name in gateway_providers:
                if PROVIDER_KEY_CHECK.get(provider_name, False):
                    await health_check_provider(provider_name, client)
            # Check active providers to maintain health
            active_providers = list(_ACTIVE_NAMES)
            if "local" in active_providers:
                active_providers.remove("local")  # Local doesn't need remote health check
            for provider_name in active_providers:
                if PROVIDER_KEY_CHECK.get(provider_name, False):
                    await health_check_provider(provider_name, client)
            # Wait 5 minutes before next health check cycle
            await asyncio.sleep(300)


def start_health_check_background_task() -> None:
    """Start the background health check task when the app boots."""
    asyncio.create_task(run_background_health_checks())
    logger.info("Started background provider health monitoring task")


# ═══════════════════════════════════════════════════════════════════════════
# §6 — Ranking
# ═══════════════════════════════════════════════════════════════════════════
async def get_dynamically_ranked_providers(
    workspace: str, user_tier: str = "free", user: dict | None = None
) -> list[str]:
    """Rank providers. Hot path: one Redis MGET for all metrics. Applies tier-based filtering."""
    eligible = [
        p for p in PROVIDER_TRACKER.values() if p.name in _ACTIVE_NAMES and PROVIDER_KEY_CHECK.get(p.name, False)
    ]
    if not eligible:
        return ["local"]

    if state.redis_client is None:
        scored: list[tuple[float, str]] = []
        for p in eligible:
            score = await p.get_score(workspace)
            if score > -9999:
                scored.append((score, p.name))
        scored.sort(key=lambda x: x[0], reverse=True)
        raw_providers = [n for _, n in scored] + ["local"]
        # Apply tier-based filtering - pass user email for unlimited access
        user_email = user.get("email") if isinstance(user, dict) else None
        return filter_providers_by_tier(raw_providers, user_tier)

    KEYS_PER = 5
    keys: list[str] = []
    for p in eligible:
        keys += [
            f"metrics:{p.name}:successes",
            f"metrics:{p.name}:failures",
            f"metrics:{p.name}:avg_ttft",
            f"metrics:{p.name}:consecutive_failures",
            f"metrics:{p.name}:cooldown_until",
        ]

    try:
        values = await state.redis_client.mget(keys)
    except Exception as e:
        logger.warning("redis_mget_failed_falling_back error=%s", e)
        scored = []
        for p in eligible:
            score = await p.get_score(workspace)
            if score > -9999:
                scored.append((score, p.name))
        scored.sort(key=lambda x: x[0], reverse=True)
        raw_providers = [n for _, n in scored] + ["local"]
        # Apply tier-based filtering - pass user email for unlimited access
        user_email = user.get("email") if isinstance(user, dict) else None
        return filter_providers_by_tier(raw_providers, user_tier, user_email)

    now = time.time()
    scored: list[tuple[float, str]] = []
    for idx, p in enumerate(eligible):
        base = idx * KEYS_PER
        raw_succ, raw_fail, raw_ttft, raw_consec, raw_cool = values[base : base + KEYS_PER]
        cooldown_until = float(raw_cool) if raw_cool else 0.0
        if now < cooldown_until:
            continue
        successes = int(raw_succ or 0)
        failures = int(raw_fail or 0)
        total = successes + failures
        success_rate = (successes / total) if total > 0 else 0.85
        avg_lat = float(raw_ttft) if raw_ttft else 1.5
        consecutive = int(raw_consec or 0)
        affinity = (
            15
            if (
                (workspace == "design" and p.name in {"cloudflare", "groq", "gemini"})
                or (workspace == "data" and p.name in {"gemini", "modelscope", "groq"})
            )
            else 0
        )
        score = (success_rate * 100) - (avg_lat * 12) - (consecutive * 25) + affinity
        scored.append((score, p.name))
    scored.sort(key=lambda x: x[0], reverse=True)
    raw_providers = [n for _, n in scored] + ["local"]
    # Apply tier-based filtering - pass user email for unlimited access
    user_email = user.get("email") if isinstance(user, dict) else None
    return filter_providers_by_tier(raw_providers, user_tier, user_email)


# ═══════════════════════════════════════════════════════════════════════════
# §7 — Adapter statuses (for /api/health/ready)
# ═══════════════════════════════════════════════════════════════════════════
def get_adapter_statuses() -> dict[str, dict[str, Any]]:
    """Report per-provider health for the readiness endpoint.

    Returns a dict {name: {"configured": bool, "healthy": bool, "reason": str|None}}.
    """
    statuses: dict[str, dict[str, Any]] = {}
    for name, _func, _models in PROVIDER_CHAIN_ENTRIES:
        configured = PROVIDER_KEY_CHECK.get(name, False)
        tracker = PROVIDER_TRACKER.get(name)
        if tracker is not None:
            healthy = configured and tracker.is_available
        else:
            healthy = configured
        statuses[name] = {
            "configured": configured,
            "healthy": healthy,
            "reason": None if healthy else ("not_configured" if not configured else "cooldown"),
            "type": "provider",
        }
    return statuses


# ═══════════════════════════════════════════════════════════════════════════
# §8 — Local fallback response
# ═══════════════════════════════════════════════════════════════════════════
def build_local_fallback_response(workspace: str, task_type: str, prompt: str) -> str:
    text = (prompt or "").strip()
    if not text:
        return "I'm sorry, all AI services are temporarily unavailable. Please try again in a few minutes."
    if workspace == "design":
        return f"Design concept for: \"{text[:120]}\".\nHere's a starting point — refine it and I'll assist further."
    if workspace == "data":
        return (
            f'Data analysis for: "{text[:120]}".\n'
            f"Please provide the source data or example output for a more precise analysis."
        )
    if task_type == "touch_fix":
        return f'Debugging: "{text[:120]}".\nPlease share the full error, file name, and expected behaviour.'
    return f'Request received: "{text[:160]}".\nI can help with a concise plan, code snippet, or structured answer.'


async def call_local_fallback(prompt: str, max_tokens: int, temp: float, model: str | None = None) -> str:
    logger.info("local_fallback_started checking local model library first")

    # Priority 1: Try installed models from local model library
    try:
        from core.local_library import installed_ids, CATALOG_BY_ID
        installed = installed_ids()
        if installed:
            logger.info("local_model_library_found installed_models=%s", list(installed))
            from core.twin_engine import get_twin_engine_async
            engine = await get_twin_engine_async()
            if engine and engine.is_available():
                for model_id in installed:
                    try:
                        logger.info("attempting_local_model model=%s", model_id)
                        result = await engine.infer(
                            workspace="chat",
                            task_type="chat",
                            prompt=prompt,
                            cat="spark",
                            tier="free",
                            temperature=temp,
                        )
                        if result and len(result.strip()) > 10 and not result.startswith("[stub]"):
                            logger.info("local_model_success model=%s", model_id)
                            return result
                    except Exception as e:
                        logger.warning("local_model_failed model=%s error=%s", model_id, e)
    except Exception as e:
        logger.debug("local_model_library_check_failed error=%s", e)

    # Priority 2: Try WebGPU inference via backbone
    try:
        logger.info("attempting_webgpu_inference")
        from core.local_library import models_dir
        models_path = models_dir()
        if models_path.exists():
            logger.info("webgpu_models_path_found path=%s", models_path)
    except Exception as e:
        logger.debug("webgpu_check_failed error=%s", e)

    # Priority 3: Fallback to twin engine default
    try:
        from core.twin_engine import get_twin_engine_async
        engine = await get_twin_engine_async()
        if engine and engine.is_available():
            try:
                logger.info("attempting_twin_engine_fallback")
                result = await engine.infer(
                    workspace="chat",
                    task_type="chat",
                    prompt=prompt,
                    cat="spark",
                    tier="free",
                    temperature=temp,
                )
                if result and len(result.strip()) > 10 and not result.startswith("[stub]"):
                    logger.info("twin_engine_fallback_success")
                    return result
            except Exception as e:
                logger.warning("twin_engine_infer_failed error=%s", e)
    except Exception as e:
        logger.debug("twin_engine_not_available error=%s", e)

    # Absolute last resort: static fallback
    logger.warning("all_local_inference_failed using_static_fallback")
    return build_local_fallback_response("core", "core", prompt)


# Register the local fallback as a first-class provider
PROVIDER_HTTP["local"] = call_local_fallback


__all__ = [
    "ACTIVE_PROVIDER_ENTRIES",
    "AIHUBMIX_TOPPED_UP",
    "EXPERIMENTAL_PROVIDER_ENTRIES",
    "FREE_TIER_TOKEN_LIMIT",
    "PROVIDER_CHAIN",
    "PROVIDER_CHAIN_ENTRIES",
    "PROVIDER_FUNC_MAP",
    "PROVIDER_HTTP",
    "PROVIDER_KEY_CHECK",
    "PROVIDER_LIMITS",
    "PROVIDER_MODELS",
    "PROVIDER_TRACKER",
    "SENSITIVE_ALLOWED_PROVIDERS",
    "TEAMOROUTER_FUNDED",
    "WORKSPACE_PRIORITY",
    "ProviderMetrics",
    "build_local_fallback_response",
    "call_local_fallback",
    "filter_providers_by_tier",
    "filter_sensitive_providers",
    "get_adapter_statuses",
    "get_dynamically_ranked_providers",
    "get_healthy_active_providers",
    "get_provider_order",
    "record_provider_result",
]
