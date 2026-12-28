# api/provider_http.py
"""
AXELR — Wire-level HTTP provider adapters.
==========================================
Every adapter has the canonical signature:

    async def call(prompt: str, max_tokens: int, temp: float,
                   model: str | None = None) -> str

Adapters raise on failure. Callers in `providers.py` handle retries and
metric recording.

The registry `PROVIDER_HTTP` is a `dict[str, Callable]`.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, AsyncIterator

import aiohttp

from .config import (
    AGNES_API_KEY,
    AGNES_MODELS,
    AIHUBMIX_API_KEY,
    AIHUBMIX_MODELS,
    ANYAPI_API_KEY,
    ANYAPI_MODELS,
    BAZAARLINK_API_KEY,
    BAZAARLINK_MODELS,
    BLOCKRUN_MODELS,
    get_provider_key,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_KEY,
    CLOUDFLARE_MODEL,
    CLOUDFLARE_MODEL_EMERGENCY,
    CLOUDFLARE_MODEL_FALLBACK,
    GEMINI_API_KEY,
    GEMINI_MODELS,
    GROQ_API_KEY,
    GROQ_MODELS,
    KEYLESS_MODEL,
    MODELSCOPE_API_KEY,
    MODELSCOPE_MODELS,
    NARA_MODELS,
    NARAROUTER_API_KEY,
    OLLAMA_API_KEY,
    OLLAMA_MODELS,
    OPENROUTER_API_KEY,
    OPENROUTER_MODELS,
    OVHCLOUD_API_KEY,
    OVHCLOUD_MODELS,
    PUTER_MODEL,
    REQUESTY_API_KEY,
    REQUESTY_MODELS,
    TEAMOROUTER_API_KEY,
    TEAMOROUTER_MODELS,
    ZAI_API_KEY,
    ZHIPUAI_MODELS,
)

logger = logging.getLogger("axelr.provider_http")


# ═══════════════════════════════════════════════════════════════════════════
# §1 — Shared POST helper
# ═══════════════════════════════════════════════════════════════════════════
async def _post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = 60,
) -> dict[str, Any]:
    """POST JSON, return parsed body. Raises on non-2xx."""
    async with aiohttp.ClientSession() as session, session.post(
        url,
        headers=headers,
        json=payload,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as resp:
        if resp.status >= 400:
            err = await resp.text()
            logger.error(
                "provider_http_failed status=%d url=%s err=%s",
                resp.status,
                url,
                err[:300],
            )
            raise Exception(f"HTTP {resp.status}: {err[:200]}")  # noqa: TRY002
        return await resp.json()


async def _post_stream(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = 60,
) -> AsyncIterator[str]:
    """POST JSON with streaming, yield tokens as they arrive. Raises on non-2xx."""
    async with aiohttp.ClientSession() as session, session.post(
        url,
        headers=headers,
        json=payload,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as resp:
        if resp.status >= 400:
            err = await resp.text()
            logger.error(
                "provider_http_stream_failed status=%d url=%s err=%s",
                resp.status,
                url,
                err[:300],
            )
            raise Exception(f"HTTP {resp.status}: {err[:200]}")

        buffer = ""
        async for chunk in resp.content.iter_chunked(1024):
            buffer += chunk.decode("utf-8")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    return
                try:
                    json_data = json.loads(data)
                    if "choices" in json_data and len(json_data["choices"]) > 0:
                        delta = json_data["choices"][0].get("delta", {})
                        if "content" in delta and delta["content"]:
                            yield delta["content"]
                except Exception:
                    continue


# ═══════════════════════════════════════════════════════════════════════════
# §2 — Non-standard adapters
# ═══════════════════════════════════════════════════════════════════════════
async def gemini_adapter(
    prompt: str,
    max_tokens: int,
    temp: float,
    model: str | None = None,
) -> str:
    if not GEMINI_API_KEY:
        raise Exception("GEMINI_API_KEY missing")
    model_name = model or (GEMINI_MODELS[0] if GEMINI_MODELS else "gemini-4-carbon")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temp,
            "maxOutputTokens": max_tokens,
        },
        "safetySettings": [
            {"category": c, "threshold": "BLOCK_MEDIUM_AND_ABOVE"}
            for c in (
                "HARM_CATEGORY_HARASSMENT",
                "HARM_CATEGORY_HATE_SPEECH",
                "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                "HARM_CATEGORY_DANGEROUS_CONTENT",
            )
        ],
    }
    data = await _post_json(url, {"Content-Type": "application/json"}, payload)
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError) as e:
        raise Exception(f"Gemini malformed response: {data}") from e


async def cloudflare_adapter(
    prompt: str,
    max_tokens: int,
    temp: float,
    model: str | None = None,
) -> str:
    if not CLOUDFLARE_API_KEY or not CLOUDFLARE_ACCOUNT_ID:
        raise Exception("Cloudflare credentials missing")

    fallback_chain = [
        model or CLOUDFLARE_MODEL,
        CLOUDFLARE_MODEL_FALLBACK,
        CLOUDFLARE_MODEL_EMERGENCY,
    ]

    last_error = None
    for attempt_model in fallback_chain:
        try:
            url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{attempt_model}"
            payload = {
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "temperature": temp,
            }
            data = await _post_json(
                url,
                {"Authorization": f"Bearer {CLOUDFLARE_API_KEY}", "Content-Type": "application/json"},
                payload,
            )
            return data.get("result", {}).get("response", "")
        except Exception as e:
            last_error = e
            continue

    raise Exception(f"Cloudflare fallback chain failed: {last_error}") from last_error


# ═══════════════════════════════════════════════════════════════════════════
# §3 — OpenAI-compatible factory
# ═══════════════════════════════════════════════════════════════════════════
def _openai_compat(
    *,
    name: str,
    base_url: str,
    key: str,
    default_model: str | None = None,
    extra_headers: dict[str, str] | None = None,
    allow_keyless: bool = False,
) -> Any:
    async def _call(
        prompt: str,
        max_tokens: int,
        temp: float,
        model: str | None = None,
        stream: bool = False,
    ) -> str | AsyncIterator[str]:
        if not key and not allow_keyless:
            raise Exception(f"{name}: API key missing")
        if not (model or default_model):
            raise Exception(f"{name}: no model configured (dynamic free list empty)")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if extra_headers:
            headers.update(extra_headers)
        payload = {
            "model": model or default_model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temp,
            "stream": stream,
        }
        if stream:
            return _post_stream(base_url, headers, payload)
        try:
            data = await _post_json(base_url, headers, payload)
        except Exception as e:
            raise Exception(f"{name} error: {e}") from e
        if not data.get("choices"):
            raise Exception(f"{name}: no choices returned")
        return data["choices"][0]["message"]["content"]

    return _call


# ═══════════════════════════════════════════════════════════════════════════
# §4 — Local fallback (registered by providers.py)
# ═══════════════════════════════════════════════════════════════════════════
async def local_adapter(
    prompt: str,
    max_tokens: int,
    temp: float,
    model: str | None = None,
) -> str:
    # The actual message is built by providers.build_local_fallback_response.
    # This adapter is a thin passthrough so `PROVIDER_HTTP` has a `local` entry.
    # The proper implementation with workspace-aware messaging is registered
    # by `providers.call_local_fallback` which OVERWRITES this at import time.
    return "I'm sorry, all AI services are temporarily unavailable. Please try again in a few minutes."


# ═══════════════════════════════════════════════════════════════════════════
# §5 — Registry
# ═══════════════════════════════════════════════════════════════════════════
PROVIDER_HTTP: dict[str, Any] = {
    "gemini": gemini_adapter,
    "cloudflare": cloudflare_adapter,
    "groq": _openai_compat(
        name="groq",
        base_url="https://api.groq.com/openai/v1/chat/completions",
        key=GROQ_API_KEY,
        default_model=GROQ_MODELS[0] if GROQ_MODELS else None,
    ),
    "openrouter": _openai_compat(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1/chat/completions",
        key=OPENROUTER_API_KEY,
        default_model=OPENROUTER_MODELS[0] if OPENROUTER_MODELS else None,
        extra_headers={"HTTP-Referer": "https://axelr.in", "X-Title": "Axelr AI"},
    ),
    "modelscope": _openai_compat(
        name="modelscope",
        base_url="https://api-inference.modelscope.cn/v1/chat/completions",
        key=MODELSCOPE_API_KEY,
        default_model=MODELSCOPE_MODELS[0] if MODELSCOPE_MODELS else None,
    ),
    "ollama_cloud": _openai_compat(
        name="ollama_cloud",
        base_url=os.getenv("OLLAMA_API_URL", "https://api.ollama.ai/v1/chat/completions"),
        key=OLLAMA_API_KEY,
        default_model=OLLAMA_MODELS[0] if OLLAMA_MODELS else None,
    ),
    # Dynamic $0 models only; empty NARA_MODELS keeps it ineligible.
    "nara_router": _openai_compat(
        name="nara_router",
        base_url=os.getenv("NARAROUTER_API_URL", "https://api.nararouter.com/v1/chat/completions"),
        key=NARAROUTER_API_KEY,
        default_model=NARA_MODELS[0] if NARA_MODELS else None,
    ),
    # Anonymous 2 req/min/IP/model; key optional and only raises the limit.
    "ovhcloud": _openai_compat(
        name="ovhcloud",
        base_url="https://api.ai.cloud.ovh.net/v1/chat/completions",
        key=OVHCLOUD_API_KEY,
        default_model=OVHCLOUD_MODELS[0] if OVHCLOUD_MODELS else None,
        allow_keyless=True,
    ),
    # agnes-3.0-flash only, 20 RPM free. May train on inputs unless opted out.
    "agnes_ai": _openai_compat(
        name="agnes_ai",
        base_url="https://api.agnes.ai/v1/chat/completions",
        key=AGNES_API_KEY,
        default_model=AGNES_MODELS[0] if AGNES_MODELS else None,
    ),
    # Near-free (99.9% off), not $0. Gated on TEAMOROUTER_FUNDED in providers.py.
    "teamorouter": _openai_compat(
        name="teamorouter",
        base_url=os.getenv("TEAMOROUTER_API_URL", "https://api.teamorouter.com/v1/chat/completions"),
        key=TEAMOROUTER_API_KEY,
        default_model=TEAMOROUTER_MODELS[0] if TEAMOROUTER_MODELS else None,
    ),
    # True $0 chat models only (see config.BAZAARLINK_MODELS).
    "bazaarlink": _openai_compat(
        name="bazaarlink",
        base_url=os.getenv("BAZAARLINK_API_URL", "https://api.bazaarlink.ai/v1/chat/completions"),
        key=BAZAARLINK_API_KEY,
        default_model=BAZAARLINK_MODELS[0] if BAZAARLINK_MODELS else None,
    ),
    # Free models only; admit only data_used_for_training=false rows.
    "requesty": _openai_compat(
        name="requesty",
        base_url="https://api.requesty.ai/v1/chat/completions",
        key=REQUESTY_API_KEY,
        default_model=REQUESTY_MODELS[0] if REQUESTY_MODELS else None,
    ),
    # ":free" models only, fetched live. 100K AnyTokens/day.
    "anyapi": _openai_compat(
        name="anyapi",
        base_url=os.getenv("ANYAPI_API_URL", "https://api.anyapi.ai/v1/chat/completions"),
        key=ANYAPI_API_KEY,
        default_model=ANYAPI_MODELS[0] if ANYAPI_MODELS else None,
    ),
    # $0 flash models only; dynamic concurrency, treat 429 as normal.
    "zhipuai": _openai_compat(
        name="zhipuai",
        base_url="https://open.bigmodel.cn/api/paas/v4/chat/completions",
        key=ZAI_API_KEY,
        default_model=ZHIPUAI_MODELS[0] if ZHIPUAI_MODELS else None,
    ),
    # Client-side per-user lane; server entry is a placeholder only.
    "puter": _openai_compat(
        name="puter",
        base_url="https://api.puter.com/v1/chat/completions",
        key="",
        default_model=PUTER_MODEL,
        allow_keyless=True,
    ),
    "keylessai": _openai_compat(
        name="keylessai",
        base_url=os.getenv("KEYLESSAI_API_URL", "https://api.keylessai.ai/v1/chat/completions"),
        key="",
        default_model=KEYLESS_MODEL,
        allow_keyless=True,
    ),
    # billing_mode=free models only, authenticated with API key.
    "blockrun": _openai_compat(
        name="blockrun",
        base_url=os.getenv("BLOCKRUN_API_URL", "https://api.blockrun.ai/v1/chat/completions"),
        key=get_provider_key("blockrun"),
        default_model=BLOCKRUN_MODELS[0] if BLOCKRUN_MODELS else None,
    ),
    # $0 allowlist only; gated on AIHUBMIX_TOPPED_UP in providers.py.
    "aihubmix": _openai_compat(
        name="aihubmix",
        base_url=os.getenv("AIHUBMIX_API_URL", "https://api.aihubmix.ai/v1/chat/completions"),
        key=AIHUBMIX_API_KEY,
        default_model=AIHUBMIX_MODELS[0] if AIHUBMIX_MODELS else None,
    ),
    "local": local_adapter,
}


# ═══════════════════════════════════════════════════════════════════════════
# §6 — Live free-model filtering (fail closed)
# ═══════════════════════════════════════════════════════════════════════════
def _price_is_zero(value: Any) -> bool:
    try:
        return float(value) == 0.0
    except (TypeError, ValueError):
        return False


def filter_free_models(provider: str, payload: Any) -> list[str]:
    """Extract free model ids from a provider /v1/models payload.

    Fail closed: anything not provably free is dropped, never guessed.
      anyapi    -> id must end with ":free"
      requesty  -> data_used_for_training must be exactly False
      blockrun  -> billing_mode must be "free"
      others    -> input and output price must both be exactly 0, and the
                   model must not be retired
    Accepts {"data": [...]} or a bare list. Price shapes handled:
    pricing.{prompt,completion}, pricing.{input,output}, {input_price,
    output_price}, {price_input, price_output}.
    """
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id") or row.get("model") or row.get("name")
        if not isinstance(model_id, str) or not model_id:
            continue
        if str(row.get("status", "")).lower() in ("retired", "removed", "deprecated"):
            continue
        if provider == "anyapi":
            if model_id.endswith(":free"):
                out.append(model_id)
            continue
        if provider == "requesty":
            if row.get("data_used_for_training") is False:
                out.append(model_id)
            continue
        if provider == "blockrun":
            if str(row.get("billing_mode", "")).lower() == "free":
                out.append(model_id)
            continue
        pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        price_in = pricing.get("prompt", pricing.get("input", row.get("input_price", row.get("price_input"))))
        price_out = pricing.get(
            "completion", pricing.get("output", row.get("output_price", row.get("price_output")))
        )
        if _price_is_zero(price_in) and _price_is_zero(price_out):
            out.append(model_id)
    return out


async def fetch_free_model_ids(provider: str, models_url: str, key: str = "") -> list[str]:
    """GET a provider model list and return only provably-free ids.

    Returns [] on any error so the caller keeps the provider ineligible
    instead of falling back to a guessed (possibly paid) model.
    """
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        async with aiohttp.ClientSession() as session, session.get(
            models_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
        ) as resp:
            if resp.status >= 400:
                logger.warning("free_model_fetch_failed provider=%s status=%d", provider, resp.status)
                return []
            return filter_free_models(provider, await resp.json())
    except Exception as e:
        logger.warning("free_model_fetch_failed provider=%s error=%s", provider, e)
        return []


__all__ = [
    "PROVIDER_HTTP",
    "cloudflare_adapter",
    "gemini_adapter",
    "local_adapter",
    "filter_free_models",
    "fetch_free_model_ids",
]
