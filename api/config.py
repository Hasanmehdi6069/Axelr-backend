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
        "huggingface": "HUGGINGFACE_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "mistral": "MISTRAL_API_KEY",
        "github_models": "GITHUB_MODELS_TOKEN",
        "nrouter": "NROUTER_API_KEY",
        "text_cortex": "TEXT_CORTEX_API_KEY",
        "nara_router": "NARAROUTER_API_KEY",
        "bazaarlink": "BAZAARLINK_API_KEY",
        "siliconflow": "SILICONFLOW_API_KEY",
        "agnes_ai": "AGNES_API_KEY",
        "ollama_cloud": "OLLAMA_API_KEY",
        "anyapi": "ANYAPI_API_KEY",
        "modelscope": "MODELSCOPE_API_KEY",
        "ovhcloud": "OVHCLOUD_API_KEY",
        "requesty": "REQUESTY_API_KEY",
        "manifest": "MANIFEST_API_KEY",
        "glama": "GLAMA_API_KEY",
        "zhipuai": "ZAI_API_KEY",
        "teamorouter": "TEAMOROUTER_API_KEY",
        "qoder": "QODER_API_KEY",
        "free_llm_gateway": "FREE_LLM_GATEWAY_URL",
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
MISTRAL_API_KEY = (os.getenv("MISTRAL_API_KEY") or "").strip()
HF_API_KEY = (os.getenv("HUGGINGFACE_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
GITHUB_MODELS_TOKEN = (os.getenv("GITHUB_MODELS_TOKEN") or "").strip()
MODELSCOPE_API_KEY = (os.getenv("MODELSCOPE_API_KEY") or "").strip()
NARAROUTER_API_KEY = (os.getenv("NARAROUTER_API_KEY") or "").strip()
NROUTER_API_KEY = (os.getenv("NROUTER_API_KEY") or "").strip()
OLLAMA_API_KEY = (os.getenv("OLLAMA_API_KEY") or "").strip()
OVHCLOUD_API_KEY = (os.getenv("OVHCLOUD_API_KEY") or "").strip()
REQUESTY_API_KEY = (os.getenv("REQUESTY_API_KEY") or "").strip()
REQUESTY_MODEL = os.getenv("REQUESTY_MODEL", "auto:free")
SILICONFLOW_API_KEY = (os.getenv("SILICONFLOW_API_KEY") or "").strip()
TEAMOROUTER_API_KEY = (os.getenv("TEAMOROUTER_API_KEY") or "").strip()
TEAMOROUTER_MODEL = os.getenv("TEAMOROUTER_MODEL", "teamorouter-free")
ZAI_API_KEY = (os.getenv("ZAI_API_KEY") or "").strip()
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


GEMINI_MODELS = _csv_env("GEMINI_MODEL", "gemini-1.5-flash")
GEMINI_MODEL = GEMINI_MODELS[0] if GEMINI_MODELS else "gemini-1.5-flash"
GROQ_MODELS = _csv_env("GROQ_MODELS", "llama3-70b-8192,mixtral-8x7b-32768,gemma2-9b-it")
OPENROUTER_MODELS = _csv_env(
    "OPENROUTER_MODELS", "openrouter/auto,mistralai/mistral-7b-instruct:free,deepseek/deepseek-chat:free"
)
CLOUDFLARE_MODEL = os.getenv("CLOUDFLARE_MODEL", "@cf/meta/llama-3.1-8b-instruct")
MODELSCOPE_MODELS = _csv_env("MODELSCOPE_MODELS", "qwen-max,deepseek-v3")
OLLAMA_MODELS = _csv_env("OLLAMA_MODELS", "mistral-large-3:675b-cloud,kimi-k2.6,glm-5.3")
NARA_MODELS = _csv_env("NARA_MODELS", "minimax-m3,deepseek-v3")
MISTRAL_MODELS = _csv_env("MISTRAL_MODELS", "open-mistral-7b,mistral-small-latest")
HF_MODELS = _csv_env("HUGGINGFACE_MODELS", "meta-llama/Llama-3.2-3B-Instruct,mistralai/Mistral-7B-Instruct-v0.3")
GITHUB_MODEL = os.getenv("GITHUB_MODEL", "gpt-4o-mini")
OVHCLOUD_MODELS = _csv_env("OVHCLOUD_MODELS", "llama-3.3-70b-instruct,mistral-7b-instruct")
SILICONFLOW_MODELS = _csv_env("SILICONFLOW_MODELS", "deepseek-ai/DeepSeek-V3,Qwen/Qwen2.5-7B-Instruct")
AGNES_MODEL = os.getenv("AGNES_MODEL", "agnes-2.0-flash")
ZHIPU_MODEL = os.getenv("ZHIPU_MODEL", "glm-4.5-flash")
TEAMOROUTER_MODEL = os.getenv("TEAMOROUTER_MODEL", "teamorouter-free")
BAZAARLINK_MODEL = os.getenv("BAZAARLINK_MODEL", "auto:free")
REQUESTY_MODEL = os.getenv("REQUESTY_MODEL", "auto:free")
NROUTER_MODEL = os.getenv("NROUTER_MODEL", "meta-llama/llama-3.1-8b-instruct")
GLAMA_MODEL = os.getenv("GLAMA_MODEL", "gpt-3.5-turbo")

# Static lists for the "free" providers
BIFROST_MODELS = ["llama3.1:70b", "mistral:7b"]
FREEGPT4_MODELS = ["gpt-4"]
PUTER_MODEL = "gpt-3.5-turbo"
FREETHEAI_MODEL = "gpt-3.5-turbo"
OMNIGPT_MODELS = ["gpt-3.5-turbo"]
OPENDODE_MODELS = ["qwen3-coder"]
FREEFLOW_MODEL = "gpt-3.5-turbo"
QODER_MODEL = "qwen3-coder"
MANIFEST_MODEL = "auto:free"
KEYLESS_MODEL = "gpt-3.5-turbo"
CHUBVENUS_MODEL = "gpt-3.5-turbo"
BLOCKRUN_MODELS = ["deepseek-v4-flash"]
ANYAPI_MODEL = "poolside/laguna-xs.2:free"
AYMO_MODELS = ["gemini-flash", "deepseek-v3.2", "qwen3"]
ZEROTWO_MODELS = ["gpt-5-mini", "gemini-flash-lite"]
AIHUBMIX_MODELS = ["gpt-5.5", "gemini-3", "glm-5.1", "kimi", "minimax"]
AISURE_MODEL = "gpt-4o"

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

# ── Nebius (restored) ────────────────────────────────────────────────────────
NEBIUS_API_KEY = (os.getenv("NEBIUS_API_KEY") or "").strip()
NEBIUS_MODELS = [
    m.strip() for m in os.getenv("NEBIUS_MODELS", "llama3-70b-instruct,mistral-large-2").split(",") if m.strip()
]

# ── Vultr (restored) ─────────────────────────────────────────────────────────
VULTR_API_KEY = (os.getenv("VULTR_API_KEY") or "").strip()
VULTR_API_BASE = os.getenv("VULTR_API_BASE", "https://api.vultr.com/v2").strip()


# ── Public surface ───────────────────────────────────────────────────────────
__all__ = [
    # core config
    "GOOGLE_CLIENT_ID",
    "ADMIN_EMAIL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASS",
    "NETLIFY_ACCESS_TOKEN",
    "MONGO_URI",
    "DATA_WORKER_URL",
    "REDIS_URL",
    # provider keys
    "GROQ_API_KEY",
    "CLOUDFLARE_API_KEY",
    "CLOUDFLARE_ACCOUNT_ID",
    "OPENROUTER_API_KEY",
    "HF_API_KEY",
    "GEMINI_API_KEY",
    "MISTRAL_API_KEY",
    "GITHUB_MODELS_TOKEN",
    "NROUTER_API_KEY",
    "TEXT_CORTEX_API_KEY",
    "NARAROUTER_API_KEY",
    "BAZAARLINK_API_KEY",
    "SILICONFLOW_API_KEY",
    "AGNES_API_KEY",
    "OLLAMA_API_KEY",
    "ANYAPI_API_KEY",
    "MODELSCOPE_API_KEY",
    "OVHCLOUD_API_KEY",
    "REQUESTY_API_KEY",
    "MANIFEST_API_KEY",
    "GLAMA_API_KEY",
    "ZAI_API_KEY",
    "TEAMOROUTER_API_KEY",
    "CLOUDFLARE_R2_ACCESS_KEY_ID",
    "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
    "CLOUDFLARE_R2_BUCKET",
    "CLOUDFLARE_KV_NAMESPACE_ID",
    # oauth / webauthn
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "GITHUB_REDIRECT_URI",
    "RP_ID",
    "RP_NAME",
    "ORIGIN",
    # jwt
    "ALGORITHM",
    "ACCESS_TOKEN_EXPIRE_MINUTES",
    "SECRET_KEY",
    # flags
    "ENABLE_INTENT_CLASSIFIER",
    "ENABLE_CONTEXT_REGISTRY",
    "ENABLE_CRITIC",
    "ENABLE_SELF_HEAL",
    "ENABLE_BLAST_RADIUS",
    "ENABLE_PR_DEFENSE",
    "WORKSPACE_ROOT",
    # Hot Swap Engine flags
    "ENABLE_HOT_SWAP",
    "ENABLE_TWIN_TELEMETRY",
    "ENABLE_TWIN_PREWARM",
    "ENABLE_OVERRIDE_TIMER",
    "ENABLE_MICRO_VOLATILE",
    # model catalogs
    "GEMINI_MODELS",
    "GEMINI_MODEL",
    "GROQ_MODELS",
    "OPENROUTER_MODELS",
    "CLOUDFLARE_MODEL",
    "MODELSCOPE_MODELS",
    "OLLAMA_MODELS",
    "NARA_MODELS",
    "MISTRAL_MODELS",
    "HF_MODELS",
    "GITHUB_MODEL",
    "OVHCLOUD_MODELS",
    "SILICONFLOW_MODELS",
    "AGNES_MODEL",
    "ZHIPU_MODEL",
    "TEAMOROUTER_MODEL",
    "BAZAARLINK_MODEL",
    "REQUESTY_MODEL",
    "NROUTER_MODEL",
    "GLAMA_MODEL",
    "BIFROST_MODELS",
    "FREEGPT4_MODELS",
    "PUTER_MODEL",
    "FREETHEAI_MODEL",
    "OMNIGPT_MODELS",
    "OPENDODE_MODELS",
    "FREEFLOW_MODEL",
    "QODER_MODEL",
    "MANIFEST_MODEL",
    "KEYLESS_MODEL",
    "CHUBVENUS_MODEL",
    "BLOCKRUN_MODELS",
    "ANYAPI_MODEL",
    "AYMO_MODELS",
    "ZEROTWO_MODELS",
    "AIHUBMIX_MODELS",
    "AISURE_MODEL",
    "FREE_TIER_TOKEN_LIMIT",
    "PROVIDER_COOLDOWN",
    # workspace config
    "WORKSPACE_LLM_CONFIG",
    "RATE_LIMITS",
    # shared clients
    "get_http_client",
    # supabase
    "SUPABASE_URL",
    "SUPABASE_KEY",
    "SUPABASE_BUCKET",
    "TIER_LABELS",
    "VALID_TIERS",
    "VALID_SUBTIERS",
    "VALID_PERIODS",
    # nebius
    "NEBIUS_API_KEY",
    "NEBIUS_MODELS",
    # vultr
    "VULTR_API_KEY",
    "VULTR_API_BASE",
]
