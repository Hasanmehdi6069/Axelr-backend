# api/config.py
"""
AXELR API configuration.
========================
Single source of truth for every env var, static model list,
and the shared HTTP client. Imported by every other `api/*` module and by
the `app.py` warhead.

Zero logic beyond reading env and building the shared clients.

Prompt construction lives in ``api.prompts`` — do not re-add it here.
"""

from __future__ import annotations

import logging
import os
import re as _re

import certifi
import httpx
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Bootstrap order — DO NOT REORDER
#   1. load_dotenv()   — populate os.environ from .env
#   2. read ENV        — now correct on every host (Render env, .env, CI)
#   3. validate secret — fail-fast in prod BEFORE any import side-effects
# ---------------------------------------------------------------------------
load_dotenv(override=False)

_ENV = (os.getenv("ENV") or "dev").lower()
_SECRET = (os.getenv("JWT_SECRET") or "").strip()
_SECRET_PREV = (os.getenv("JWT_SECRET_PREV") or "").strip()
_IS_PROD = _ENV not in ("dev", "local", "test", "development")

if _IS_PROD and len(_SECRET) < 32:
    raise RuntimeError("FATAL: JWT_SECRET must be set (>=32 chars) in production. Refusing to boot.")
if not _IS_PROD and not _SECRET:
    os.environ["JWT_SECRET"] = "dev-insecure-secret-do-not-use-in-prod"

JWT_SECRETS = [_SECRET]
if _SECRET_PREV and _SECRET_PREV != _SECRET:
    JWT_SECRETS.insert(0, _SECRET_PREV)

logger = logging.getLogger("axelr")


# ── Core config ──────────────────────────────────────────────────────────────

GOOGLE_CLIENT_ID = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")
NETLIFY_ACCESS_TOKEN = os.getenv("NETLIFY_ACCESS_TOKEN")

MONGO_URI = (os.getenv("MONGO_URI") or "").strip()
DATA_WORKER_URL = (os.getenv("DATA_WORKER_URL") or "").strip()

# Redis: accept either a canonical URL or an Upstash REST-embedded URL.
REDIS_URL = os.getenv("REDIS_URL") or ""
_upstash_raw = os.getenv("UPSTASH_REDIS_REST_URL", "")
if "redis://" in _upstash_raw:
    _m = _re.search(r"redis://[^\s]+", _upstash_raw)
    if _m:
        REDIS_URL = REDIS_URL or _m.group(0)


# ── AI provider API keys (lazy-loaded) ──────────────────────────────────────
# Provider API keys are loaded on-demand via get_provider_key() to prevent
# memory exposure of all secrets simultaneously. Only use these accessors:
#   get_provider_key("groq"), get_provider_key("gemini"), etc.

_PROVIDER_KEY_CACHE: dict[str, str] = {}

def get_provider_key(provider_name: str) -> str:
    """Lazy-load provider API key from environment. Returns empty string if not set."""
    if provider_name in _PROVIDER_KEY_CACHE:
        return _PROVIDER_KEY_CACHE[provider_name]

    env_var_map = {
        "groq": "GROQ_API_KEY",
        "cloudflare": "CLOUDFLARE_API_KEY",
        "cloudflare_account_id": "CLOUDFLARE_ACCOUNT_ID",
        "openrouter": "OPENROUTER_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "nara_router": "NARAROUTER_API_KEY",
        "bazaarlink": "BAZAARLINK_API_KEY",
        "agnes_ai": "AGNES_API_KEY",
        "ollama_cloud": "OLLAMA_API_KEY",
        "anyapi": "ANYAPI_API_KEY",
        "modelscope": "MODELSCOPE_API_KEY",
        "ovhcloud": "OVHCLOUD_API_KEY",
        "requesty": "REQUESTY_API_KEY",
        "zhipuai": "ZAI_API_KEY",
        "teamorouter": "TEAMOROUTER_API_KEY",
        "aihubmix": "AIHUBMIX_API_KEY",
    }

    env_var = env_var_map.get(provider_name, provider_name.upper().replace("-", "_") + "_API_KEY")
    value = (os.getenv(env_var) or "").strip()
    _PROVIDER_KEY_CACHE[provider_name] = value
    return value

# Cloudflare R2 / KV (required by api/integrations.py)
CLOUDFLARE_ACCOUNT_ID = (os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip()
CLOUDFLARE_API_KEY = (os.getenv("CLOUDFLARE_API_KEY") or "").strip()
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
MODELSCOPE_API_KEY = (os.getenv("MODELSCOPE_API_KEY") or "").strip()
NARAROUTER_API_KEY = (os.getenv("NARAROUTER_API_KEY") or "").strip()
OLLAMA_API_KEY = (os.getenv("OLLAMA_API_KEY") or "").strip()
# OVHcloud key is optional: anonymous access is 2 req/min/IP/model.
OVHCLOUD_API_KEY = (os.getenv("OVHCLOUD_API_KEY") or "").strip()
REQUESTY_API_KEY = (os.getenv("REQUESTY_API_KEY") or "").strip()
TEAMOROUTER_API_KEY = (os.getenv("TEAMOROUTER_API_KEY") or "").strip()
ZAI_API_KEY = (os.getenv("ZAI_API_KEY") or "").strip()
BAZAARLINK_API_KEY = (os.getenv("BAZAARLINK_API_KEY") or "").strip()
AGNES_API_KEY = (os.getenv("AGNES_API_KEY") or "").strip()
ANYAPI_API_KEY = (os.getenv("ANYAPI_API_KEY") or "").strip()
AIHUBMIX_API_KEY = (os.getenv("AIHUBMIX_API_KEY") or "").strip()
CLOUDFLARE_R2_ACCESS_KEY_ID = (os.getenv("CLOUDFLARE_R2_ACCESS_KEY_ID") or "").strip()
CLOUDFLARE_R2_SECRET_ACCESS_KEY = (os.getenv("CLOUDFLARE_R2_SECRET_ACCESS_KEY") or "").strip()
CLOUDFLARE_R2_BUCKET = (os.getenv("CLOUDFLARE_R2_BUCKET") or "").strip()
CLOUDFLARE_KV_NAMESPACE_ID = (os.getenv("CLOUDFLARE_KV_NAMESPACE_ID") or "").strip()


# ── OAuth / WebAuthn ─────────────────────────────────────────────────────────

GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "").strip()
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "").strip()
GITHUB_REDIRECT_URI = os.getenv(
    "GITHUB_REDIRECT_URI",
    "https://axelr-backend.onrender.com/api/auth/github/callback",
)
RP_ID = os.getenv("RP_ID", "axelr.in")
RP_NAME = os.getenv("RP_NAME", "AXELR AI")
ORIGIN = os.getenv("ORIGIN", "https://axelr.in").rstrip("/")


# ── Lazy HTTP client (single shared AsyncClient) ─────────────────────────────
_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """
    Lazy singleton AsyncClient. Pool sizes are bounded (2 per backend by
    default) so an idle process holds ~2 KB of socket state, not 100 KB.
    Override via HTTP_MAX_CONNECTIONS / HTTP_MAX_KEEPALIVE env vars.
    """
    global _http_client
    if _http_client is None:
        _max_conn = max(2, int(os.getenv("HTTP_MAX_CONNECTIONS", "2")))
        _max_keep = max(1, int(os.getenv("HTTP_MAX_KEEPALIVE", "2")))
        _http_client = httpx.AsyncClient(
            verify=certifi.where(),
            timeout=httpx.Timeout(30.0),
            limits=httpx.Limits(
                max_connections=_max_conn,
                max_keepalive_connections=_max_keep,
                keepalive_expiry=5.0,
            ),
        )
    return _http_client


# ── JWT ──────────────────────────────────────────────────────────────────────

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7

# SECRET_KEY is resolved in app.py with production hardening.
# Read here so other modules can import it as a stable symbol.
SECRET_KEY = (os.getenv("JWT_SECRET") or "").strip()


# ── Feature flags ────────────────────────────────────────────────────────────

ENABLE_INTENT_CLASSIFIER = os.getenv("ENABLE_INTENT_CLASSIFIER", "true").lower() == "true"
ENABLE_CONTEXT_REGISTRY = os.getenv("ENABLE_CONTEXT_REGISTRY", "true").lower() == "true"
ENABLE_CRITIC = os.getenv("ENABLE_CRITIC", "true").lower() == "true"
ENABLE_SELF_HEAL = os.getenv("ENABLE_SELF_HEAL", "true").lower() == "true"
ENABLE_BLAST_RADIUS = os.getenv("ENABLE_BLAST_RADIUS", "false").lower() == "true"
ENABLE_PR_DEFENSE = os.getenv("ENABLE_PR_DEFENSE", "true").lower() == "true"
WORKSPACE_ROOT = os.getenv("WORKSPACE_ROOT", "")
# ── Hot Swap Engine ─────────────────────────────────────────────────────────
ENABLE_HOT_SWAP = os.getenv("ENABLE_HOT_SWAP", "true").lower() == "true"
ENABLE_TWIN_TELEMETRY = os.getenv("ENABLE_TWIN_TELEMETRY", "true").lower() == "true"
ENABLE_TWIN_PREWARM = os.getenv("ENABLE_TWIN_PREWARM", "true").lower() == "true"
ENABLE_OVERRIDE_TIMER = os.getenv("ENABLE_OVERRIDE_TIMER", "true").lower() == "true"
ENABLE_MICRO_VOLATILE = os.getenv("ENABLE_MICRO_VOLATILE", "true").lower() == "true"

# ── Static model catalogs ────────────────────────────────────────────────────


def _csv_env(key: str, default: str) -> list[str]:
    return [m.strip() for m in os.getenv(key, default).split(",") if m.strip()]


GEMINI_MODELS = _csv_env(
    "GEMINI_MODEL",
    "gemini-4-carbon,"
    "gemini-4-neon,"
    "gemini-helium,"
    "gemini-4-hydrogen,"
    "gemini-3.8-flash,"
    "gemini-3.6-flash,"
    "gemini-3.5-flash-lite,"
    "gemini-3.1-flash-lite,"
    "gemini-live-1,"
    "gemini-live-duplex-1,"
    "gemini-4-live,"
    "gemini-4-live-translate,"
    "gemini-transcribe-1,"
    "gemini-transcribe-live-1,"
    "gemini-nano-banana-3,"
    "gemini-nano-banana-2.1,"
    "gemini-omni-1.2-flash,"
    "genie-4,"
    "lyria-4"
)
GEMINI_MODEL = GEMINI_MODELS[0] if GEMINI_MODELS else "gemini-4-carbon"
GROQ_MODELS = _csv_env(
    "GROQ_MODELS",
    "llama-3.1-8b-instant,"
    "llama-3.3-70b-versatile,"
    "openai/gpt-oss-120b,"
    "openai/gpt-oss-20b,"
    "whisper-large-v3,"
    "whisper-large-v3-turbo,"
    "canopylabs/orpheus-arabic-saudi,"
    "canopylabs/orpheus-v1-english,"
    "meta-llama/llama-prompt-guard-2-22m,"
    "meta-llama/llama-prompt-guard-2-86m,"
    "meta-models/muse-spark-open,"
    "minimaxai/minimax-m2.7,"
    "openai/gpt-oss-safeguard-20b,"
    "qwen/qwen3.8-27b"
)
# Free variants only. Never "openrouter/auto": it can route to paid models.
OPENROUTER_MODELS = _csv_env(
    "OPENROUTER_MODELS",
    "respan/span-01-lite,"
    "fishaudio/transcribe-2-pro,"
    "fishaudio/s3-pro,"
    "heygen/voice-turbo,"
    "fishaudio/s2.1-pro-free,"
    "recursive/flint-latest,"
    "nvidia/nemotron-3.5-embed-8b,"
    "perplexity/decider-flash-latest,"
    "perplexity/decider-latest,"
    "z-ai/glm-latest,"
    "openrouter/free-models-router"
)
CLOUDFLARE_MODEL = os.getenv("CLOUDFLARE_MODEL", "@cf/cloudflare/clef-flash")
CLOUDFLARE_MODEL_FALLBACK = os.getenv("CLOUDFLARE_MODEL_FALLBACK", "@cf/qwen/qwen3.8-27b")
CLOUDFLARE_MODEL_EMERGENCY = os.getenv("CLOUDFLARE_MODEL_EMERGENCY", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")
CLOUDFLARE_ASR_MODEL = os.getenv("CLOUDFLARE_ASR_MODEL", "@cf/openai/whisper-large-v3-turbo")
MODELSCOPE_MODELS = _csv_env("MODELSCOPE_MODELS", "qwen-max,deepseek-v3")
OLLAMA_MODELS = _csv_env("OLLAMA_MODELS", "mistral-large-3:675b-cloud,kimi-k2.6,glm-5.3")
# NaraRouter: dynamic $0 models only. Fail closed: empty until NARA_MODELS is
# populated from its live model list with models priced exactly $0.
# (Listings disagree: 5M vs 7M tokens/day, 10 vs 15 RPM; live card has shown
# "No models" included, so never hardcode a guessed model here.)
NARA_MODELS = _csv_env("NARA_MODELS", "")
# OVHcloud: dynamic catalog, anonymous 2 req/min/IP/model. Seed only;
# refresh from the live catalog.
OVHCLOUD_MODELS = _csv_env("OVHCLOUD_MODELS", "llama-3.3-70b-instruct,mistral-7b-instruct")
# Bazaarlink free chat models only ($0 in / $0 out), best first:
#   nvidia-nemotron-3.5-lightning-free  1M ctx, 100% uptime, $0/$0 - TOP FREE
#   reflection-beam-contributor         1M ctx, 100% uptime, $0/$0 - Contributor tier free
#   deepseek-deepseek-flash-free        1M ctx, 95.8% uptime, Free variant $0/$0
#   qwen-qwen3.7-flash                  1M ctx, 100% uptime, Free variant $0/$0
#   stealth-glyph-cluster               256K ctx, 83.3% uptime, $0/$0
#   qwen-qwen4-35b                      1M ctx, 100% uptime, $0.04/$0.15 ultra-cheap fallback
#   deepseek-deepseek-v4.1-flash-1214   1M ctx, 100% uptime, $0.05/$0.15 ultra-cheap
#   openai-gpt-6-luna                   1M ctx, 100% uptime, $0.09/$0.45 ultra-cheap
#   tencent-hy4-flash                   1M ctx, 100% uptime, $0.07/$0.28 ultra-cheap
#   xiaomi-mimo-v2.6-flash              1M ctx, 100% uptime, $0.11/$0.22 ultra-cheap
BAZAARLINK_MODELS = _csv_env(
    "BAZAARLINK_MODELS",
    "nvidia-nemotron-3.5-lightning-free,"
    "reflection-beam-contributor,"
    "deepseek-deepseek-flash-free,"
    "qwen-qwen3.7-flash,"
    "stealth-glyph-cluster,"
    "qwen-qwen4-35b,"
    "deepseek-deepseek-v4.1-flash-1214,"
    "openai-gpt-6-luna,"
    "tencent-hy4-flash,"
    "xiaomi-mimo-v2.6-flash",
)
BAZAARLINK_MODEL = os.getenv(
    "BAZAARLINK_MODEL", BAZAARLINK_MODELS[0] if BAZAARLINK_MODELS else ""
)
# Agnes: agnes-3.0-flash only. Free cap 20 RPM text. Free tier may train on
# inputs unless opted out - never route sensitive dictation here.
AGNES_MODELS = _csv_env("AGNES_MODELS", "agnes-3.0-flash")
AGNES_MODEL = AGNES_MODELS[0] if AGNES_MODELS else "agnes-3.0-flash"
# ZhipuAI (Z.AI): $0 flash models only. No published fixed rate limit;
# dynamic concurrency governs free traffic, so 429 is normal - back off.
ZHIPUAI_MODELS = _csv_env("ZHIPUAI_MODELS", "glm-4.7-flash,glm-4.6v-flash,glm-4.5-flash")
ZHIPU_MODEL = ZHIPUAI_MODELS[0] if ZHIPUAI_MODELS else "glm-4.7-flash"
# TeamoRouter: NO truly $0 model exists. Its "Free" rows are 99.9% off, still
# paid ($0.00015-$0.0015/M in, $0.0006-$0.0075/M out), so the provider is
# gated on TEAMOROUTER_FUNDED (see providers.py) like AIHubMix's $1 top-up.
# Verify ids against the live model list; only deepseek-flash-1214-free was
# shown as a literal id, the rest are slugs of the display names.
TEAMOROUTER_MODELS = _csv_env(
    "TEAMOROUTER_MODELS",
    "gemini-4-hydrogen-free,"
    "deepseek-v4.1-flash-free,"
    "deepseek-flash-1214-free,"
    "deepseek-v4-flash-free,"
    "glm-5.3-flash-free",
)
TEAMOROUTER_MODEL = TEAMOROUTER_MODELS[0] if TEAMOROUTER_MODELS else ""
# Requesty: free models only, 200 req/day + 20/min shared across all of them.
# Admit a model only when its models-API row has data_used_for_training=false.
# Verify ids against the live list.
REQUESTY_MODELS = _csv_env(
    "REQUESTY_MODELS",
    "nvidia/nemotron-3-ultra:free,"
    "nvidia/nemotron-3.5-lightning:free,"
    "nvidia/nemotron-nano-omni:free,"
    "google/gemma-4-31b:free",
)
REQUESTY_MODEL = REQUESTY_MODELS[0] if REQUESTY_MODELS else ""

# Puter: dynamic, each user's own allowance. Client-side per-user lane;
# the server adapter is a placeholder, do not count it as server capacity.
PUTER_MODEL = os.getenv("PUTER_MODEL", "gpt-3.5-turbo")
KEYLESS_MODEL = os.getenv("KEYLESS_MODEL", "gpt-3.5-turbo")
# BlockRun: billing_mode=free models only (~9, fetched live), 10/min +
# 100/hour per IP, no key. Seed only; refresh from the live catalog.
BLOCKRUN_MODELS = _csv_env("BLOCKRUN_MODELS", "nvidia/nemotron-3.5-lightning,nvidia/nemotron-3.5-bolt,nvidia/nemotron-3-super-120b,nvidia/nemotron-3-ultra-550b,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning,poolside/laguna-xs-2.1")
# AnyAPI: ":free" models only, fetched live. 100K AnyTokens/day, resets
# midnight UTC. Seed only; anything not ending in ":free" is rejected.
ANYAPI_MODELS = _csv_env("ANYAPI_MODELS", "google/gemma-4-26b-a4b-it:free,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,nvidia/nemotron-3-ultra-550b-a55b:free,nvidia/nemotron-3.5-lightning:free,mistralai/mistral-nemo,meta-llama/llama-3.2-1b-instruct,amazon/nova-micro-v1,cohere/command-r7b-12-2024,mistralai/mistral-small-3.2-24b-instruct,google/gemini-2.5-flash-lite,openai/gpt-4.1-nano,openai/gpt-4o-mini,openai/gpt-oss-20b,google/gemma-3-12b-it,microsoft/phi-4,qwen/qwen-2.5-7b-instruct,meta-llama/llama-4-scout,bytedance-seed/seed-1.6-flash,mistralai/ministral-3b-2512,mistralai/ministral-8b-2512,mistralai/ministral-14b-2512,amazon/nova-lite-v1,stepfun/step-3.5-flash,bytedance-seed/seed-2.0-mini,qwen/qwen3.5-flash-02-23,google/gemini-3.1-flash-lite-preview,google/gemini-2.5-flash,openai/gpt-oss-120b,amazon/nova-2-lite-v1,mistralai/mistral-small-24b-instruct-2501,mistralai/voxtral-small-24b-2507,respan/span-01-lite,convai/laya,qwen/qwen3-14b,qwen/qwen3-30b-a3b,tencent/hunyuan-a13b-instruct,mistralai/mistral-small-2603,openai/gpt-5-nano,openai/gpt-4.1-mini,openai/gpt-4.1,google/gemini-3.1-flash-image-preview,google/gemini-3-flash-preview,openai/gpt-5.1-codex-mini,openai/gpt-5-mini,deepseek/deepseek-chat-v3.1,deepseek/deepseek-chat-v3.0324,deepseek/deepseek-v3.2,qwen/qwen-plus,qwen/qwen3-coder-flash,meta-llama/llama-4-maverick,mistralai/mistral-saba,google/gemini-2.5-pro,qwen/qwen3-32b,qwen/qwen3-coder-30b-a3b-instruct,qwen/qwen3-coder,qwen/qwen3-vl-30b-a3b-instruct,openai/gpt-4o-2024-11-20,openai/gpt-4o-2024-08-06,openai/gpt-4o-mini-2024-07-18,qwen/qwen3.5-plus-02-15,z-ai/glm-4.5-air,z-ai/glm-4.7-flash")
ANYAPI_MODEL = ANYAPI_MODELS[0] if ANYAPI_MODELS else ""
# AIHubMix: $0 models, but daily quotas unlock only after a one-time $1+
# top-up (100 req/day, 10/min, 1M tok/day shared; heavy models count as
# multiple requests). Gated on AIHUBMIX_TOPPED_UP in providers.py.
# Allowlist only - retired models, paid ":free" rows ($0.02/$0.002 per M),
# decision models and tiny LFM models are deleted. Admit new models only
# via live /v1/models when price is exactly 0 and status is not retired.
AIHUBMIX_MODELS = _csv_env(
    "AIHUBMIX_MODELS",
    # best lane (5/min, 100/day, 1M tok/day per model, under shared cap)
    "coding-glm-5.4-free,coding-glm-5.3-free,coding-glm-5.3-flash-free,"
    "coding-glm-5.2-free,xiaomi-mimo-v2.6-pro-free,xiaomi-mimo-v2.6-flash-free,"
    # volume lane (500/day per model)
    "coding-minimax-m3-free,glm-4.7-flash,coding-glm-4.7-free",
)
# Pollinations: CLIENT-SIDE emergency lane only, never a server provider.
# Anonymous text is 100 replies/day per IP, 1 per 45s, 16K-char prompts,
# 1500-token replies - from the server that is 100/day for all users combined.
POLLINATIONS_CLIENT_ONLY = True
POLLINATIONS_MODEL = os.getenv("POLLINATIONS_MODEL", "openai")

FREE_TIER_TOKEN_LIMIT = int(os.getenv("FREE_TIER_TOKEN_LIMIT", "1000000"))

PROVIDER_COOLDOWN = 60  # seconds


# ── Workspace LLM config ─────────────────────────────────────────────────────

WORKSPACE_LLM_CONFIG = {
    "data": {"temperature": 0.1, "max_tokens": 4096, "rpm_limit": 15, "tpm_limit": 50000},
    "design": {"temperature": 0.6, "max_tokens": 8192, "rpm_limit": 10, "tpm_limit": 80000},
    "core": {"temperature": 0.5, "max_tokens": 8192, "rpm_limit": 15, "tpm_limit": 50000},
}
# ── Rate limits (tier → RPM) ─────────────────────────────────────────────────
# NOTE: This dict is a compatibility alias.  The canonical source of truth
# for enforced rate limits is ``rate_limiter.TIER_LIMITS``.  The reconciliation
# guard below logs a warning at import time if the two diverge, so nothing
# silently enforces the wrong value.

# Canonical values — MUST match `limits.TIERS`. Kept here for legacy imports.
RATE_LIMITS: dict[str, int] = {
    "guest": 3,
    "free": 3,
    "pro": 30,
    "business": 60,
    "enterprise": 500,
}


# ── Supabase ─────────────────────────────────────────────────────────────────
SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").rstrip("/")
SUPABASE_KEY = (os.getenv("SUPABASE_SERVICE_KEY") or "").strip()
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "axelr-uploads")

# ── PayPal payment processing ────────────────────────────────────────────────
PAYPAL_CLIENT_ID = (os.getenv("PAYPAL_CLIENT_ID") or "").strip()
PAYPAL_CLIENT_SECRET = (os.getenv("PAYPAL_CLIENT_SECRET") or "").strip()
PAYPAL_API_BASE = os.getenv(
    "PAYPAL_API_BASE", "https://api-m.paypal.com"
).strip()  # Use sandbox for testing: https://api-m.sandbox.paypal.com
PAYPAL_WEBHOOK_ID = (os.getenv("PAYPAL_WEBHOOK_ID") or "").strip()
PAYPAL_WEBHOOK_SECRET = (os.getenv("PAYPAL_WEBHOOK_SECRET") or "").strip()

TIER_LABELS: dict[tuple[str, str], str] = {
    ("pro", "full"): "Axelr Pro — Full Access",
    ("pro", "data"): "Axelr Pro — Data Workspace",
    ("pro", "design"): "Axelr Pro — Design Workspace",
    ("business", "full"): "Axelr Business — Full Access",
    ("business", "data"): "Axelr Business — Data Workspace",
    ("business", "design"): "Axelr Business — Design Workspace",
}
VALID_TIERS = ("pro", "business")
VALID_SUBTIERS = ("full", "data", "design")
VALID_PERIODS = ("monthly", "annual")

# Locked provider set (19): gemini, groq, cloudflare, openrouter, modelscope,
# ollama_cloud, nara_router, ovhcloud, agnes_ai, teamorouter, bazaarlink,
# requesty, anyapi, zhipuai, puter, keylessai, blockrun, aihubmix, local.
# Everything else (mistral, siliconflow, huggingface, github_models, nrouter,
# qoder, manifest, glama, bifrost, freegpt4, freetheai, omnigpt, opencode_zen,
# freeflow, chubvenus, aymo, zerotwo, aisure, proxygatellm, free_llm_gateway,
# ninerouter/9Router, nebius, vultr) is deleted. 9Router is a local dev tool
# only: never ship it in Axelr production.


# ── Public surface ───────────────────────────────────────────────────────────
__all__ = [
    # core config
    "GOOGLE_CLIENT_ID", "ADMIN_EMAIL", "SMTP_HOST", "SMTP_PORT", "SMTP_USER",
    "SMTP_PASS", "NETLIFY_ACCESS_TOKEN", "MONGO_URI", "DATA_WORKER_URL",
    "REDIS_URL",
    # provider keys (locked set only)
    "get_provider_key",
    "GEMINI_API_KEY", "GROQ_API_KEY", "CLOUDFLARE_API_KEY",
    "CLOUDFLARE_ACCOUNT_ID", "OPENROUTER_API_KEY", "MODELSCOPE_API_KEY",
    "OLLAMA_API_KEY", "NARAROUTER_API_KEY", "OVHCLOUD_API_KEY",
    "AGNES_API_KEY", "TEAMOROUTER_API_KEY", "BAZAARLINK_API_KEY",
    "REQUESTY_API_KEY", "ANYAPI_API_KEY", "ZAI_API_KEY", "AIHUBMIX_API_KEY",
    "CLOUDFLARE_R2_ACCESS_KEY_ID", "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
    "CLOUDFLARE_R2_BUCKET", "CLOUDFLARE_KV_NAMESPACE_ID",
    # oauth / webauthn
    "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "GITHUB_REDIRECT_URI",
    "RP_ID", "RP_NAME", "ORIGIN",
    # jwt
    "ALGORITHM", "ACCESS_TOKEN_EXPIRE_MINUTES", "SECRET_KEY", "JWT_SECRETS",
    # flags
    "ENABLE_INTENT_CLASSIFIER", "ENABLE_CONTEXT_REGISTRY", "ENABLE_CRITIC",
    "ENABLE_SELF_HEAL", "ENABLE_BLAST_RADIUS", "ENABLE_PR_DEFENSE",
    "WORKSPACE_ROOT", "ENABLE_HOT_SWAP", "ENABLE_TWIN_TELEMETRY",
    "ENABLE_TWIN_PREWARM", "ENABLE_OVERRIDE_TIMER", "ENABLE_MICRO_VOLATILE",
    # model catalogs (locked set only)
    "GEMINI_MODELS", "GEMINI_MODEL", "GROQ_MODELS", "OPENROUTER_MODELS",
    "CLOUDFLARE_MODEL", "CLOUDFLARE_MODEL_FALLBACK",
    "CLOUDFLARE_MODEL_EMERGENCY", "CLOUDFLARE_ASR_MODEL",
    "MODELSCOPE_MODELS", "OLLAMA_MODELS", "NARA_MODELS", "OVHCLOUD_MODELS",
    "AGNES_MODELS", "AGNES_MODEL", "ZHIPUAI_MODELS", "ZHIPU_MODEL",
    "TEAMOROUTER_MODELS", "TEAMOROUTER_MODEL",
    "BAZAARLINK_MODELS", "BAZAARLINK_MODEL",
    "REQUESTY_MODELS", "REQUESTY_MODEL",
    "ANYAPI_MODELS", "ANYAPI_MODEL", "BLOCKRUN_MODELS",
    "AIHUBMIX_MODELS", "PUTER_MODEL", "KEYLESS_MODEL",
    "POLLINATIONS_CLIENT_ONLY", "POLLINATIONS_MODEL",
    "FREE_TIER_TOKEN_LIMIT", "PROVIDER_COOLDOWN",
    # workspace config
    "WORKSPACE_LLM_CONFIG", "RATE_LIMITS",
    # shared clients
    "get_http_client",
    # supabase / paypal
    "SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_BUCKET",
    "PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "PAYPAL_API_BASE",
    "PAYPAL_WEBHOOK_ID", "PAYPAL_WEBHOOK_SECRET",
    "TIER_LABELS", "VALID_TIERS", "VALID_SUBTIERS", "VALID_PERIODS",
]
