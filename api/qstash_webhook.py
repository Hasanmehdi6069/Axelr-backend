# api/qstash_webhook.py
"""
AXELR QStash webhook — verified task delivery.
================================================
Signature: QStash sends a JWT (HS256, signing key) in Upstash-Signature.
Claims checked: iss == "Upstash", sub == destination URL, exp/nbf valid,
body == base64url SHA-256 of the raw body. Current and next signing keys
both accepted for rotation. Env names, either spelling:
  QSTASH_CURRENT_SIGNING_KEY / UPSTASH_QSTASH_CURRENT_SIGNING_KEY
  QSTASH_NEXT_SIGNING_KEY    / UPSTASH_QSTASH_NEXT_SIGNING_KEY
Set AXELR_QSTASH_WEBHOOK_URL to the exact published URL in production for
an exact sub match; otherwise sub must be https and end with the path.

Fail closed: no signing key means reject, in every environment. The old
dev-mode bypass is available only as explicit opt-in:
  AXELR_ALLOW_UNSIGNED_QSTASH=1   (local development only)

Task execution: register real handlers, or tasks are rejected with 501 so
QStash retries and eventually dead-letters them instead of silently
losing them behind a fake "completed".
  register_task_handler("embedding", my_async_handler)  # fn(payload) -> dict
  AXELR_QSTASH_ALLOW_STUB_TASKS=1 restores the old sleep-and-ack stub.
Health tasks always complete. Duplicate deliveries (same
Upstash-Message-Id, else task_id) after success are acked, not re-run;
dedupe is in-memory, single-worker. Handlers must still be idempotent.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import time
from typing import AsyncIterator, Awaitable, Callable, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger("axelr.qstash.webhook")
router = APIRouter()

CHUNK_SIZE = 1024 * 1024
MAX_TOKEN_BATCH = 1024
MAX_PAYLOAD_SIZE = 5 * 1024 * 1024
MAX_STREAM_SIZE = int(os.environ.get("AXELR_QSTASH_MAX_STREAM_MB", "64")) * 1024 * 1024
_DEDUPE_TTL_S = 24 * 3600
_DEDUPE_MAX = 10000
_CLOCK_SKEW_S = 30

try:
    from opentelemetry import trace
    _tracer = trace.get_tracer("axelr.qstash")
except Exception:
    _tracer = None


class NoTaskHandlerError(RuntimeError):
    pass


class QStashTaskPayload(BaseModel):
    task_id: str = Field(min_length=1, max_length=128)
    task_type: str = Field(pattern="^(embedding|inference|storage|persistence|health)$")
    payload_stream_url: Optional[str] = Field(default=None, max_length=2048)
    token_chunk: Optional[list] = Field(default=None, max_length=100000)
    metadata: dict = Field(default_factory=dict)

    @field_validator("token_chunk")
    @classmethod
    def _tokens_valid(cls, value):
        if value is not None and any(
                not isinstance(t, int) or isinstance(t, bool) or t < 0 or t > 2**31 - 1
                for t in value):
            raise ValueError("token_chunk must be non-negative int32 token ids")
        return value

    @field_validator("metadata")
    @classmethod
    def _metadata_bounded(cls, value):
        if len(json.dumps(value)) > 16384:
            raise ValueError("metadata too large")
        return value

    @property
    def is_write_operation(self) -> bool:
        return self.task_type in ("storage", "persistence")


# ── Signature verification (real QStash JWT, stdlib only) ───────────────────
def _signing_keys() -> list:
    keys = []
    for name in ("QSTASH_CURRENT_SIGNING_KEY", "UPSTASH_QSTASH_CURRENT_SIGNING_KEY",
                 "QSTASH_NEXT_SIGNING_KEY", "UPSTASH_QSTASH_NEXT_SIGNING_KEY"):
        value = (os.getenv(name) or "").strip()
        if value and value not in keys:
            keys.append(value)
    return keys


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _verify_jwt(token: str, key: str, body: bytes, request: Request) -> bool:
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        if header.get("alg") != "HS256":
            return False
        expected_sig = hmac.new(key.encode(), f"{header_b64}.{payload_b64}".encode(),
                                hashlib.sha256).digest()
        if not hmac.compare_digest(_b64url_decode(signature_b64), expected_sig):
            return False
        claims = json.loads(_b64url_decode(payload_b64))
    except Exception:
        return False

    now = time.time()
    if claims.get("iss") != "Upstash":
        return False
    if float(claims.get("exp", 0)) < now - _CLOCK_SKEW_S:
        return False
    if float(claims.get("nbf", 0)) > now + _CLOCK_SKEW_S:
        return False
    sub = str(claims.get("sub", ""))
    expected_url = (os.environ.get("AXELR_QSTASH_WEBHOOK_URL") or "").strip()
    if expected_url:
        if sub != expected_url:
            return False
    elif not (sub.startswith("https://") and urlparse(sub).path == request.url.path):
        return False
    digest = hashlib.sha256(body).digest()
    accepted = {
        base64.urlsafe_b64encode(digest).decode(),
        base64.urlsafe_b64encode(digest).decode().rstrip("="),
        base64.b64encode(digest).decode(),
        base64.b64encode(digest).decode().rstrip("="),
    }
    return str(claims.get("body", "")) in accepted


async def verify_qstash_signature(request: Request) -> bool:
    keys = _signing_keys()
    if not keys:
        if os.environ.get("AXELR_ALLOW_UNSIGNED_QSTASH") == "1":
            logger.warning("qstash_unsigned_explicitly_allowed")
            return True
        logger.error("qstash_signing_key_missing_rejecting")
        return False
    token = request.headers.get("upstash-signature", "").strip()
    if not token:
        return False
    body = await request.body()
    if len(body) > MAX_PAYLOAD_SIZE:
        return False
    return any(_verify_jwt(token, key, body, request) for key in keys)


# ── SSRF guard for payload_stream_url ────────────────────────────────────────
def _is_url_allowed(url: str) -> bool:
    """Sync shape check. DNS is checked again at fetch time; residual
    rebinding risk between check and connect is why an allowlist is best:
    AXELR_QSTASH_STREAM_ALLOWLIST=host1,*.example.com"""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    host = parsed.hostname.lower().rstrip(".")
    allowlist = [h.strip().lower() for h in
                 os.environ.get("AXELR_QSTASH_STREAM_ALLOWLIST", "").split(",") if h.strip()]
    if allowlist:
        return any(host == entry or (entry.startswith("*.") and
                   host.endswith(entry[1:]) and host != entry[2:]) for entry in allowlist)
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal",
                                             ".cluster.local", ".svc")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    # Reject numeric/hex host forms resolvers may reinterpret as IPs.
    if all(c in "0123456789." for c in host) or host.startswith("0x"):
        return False
    return "." in host


async def _check_stream_dns(url: str) -> None:
    host = urlparse(url).hostname or ""
    try:
        ipaddress.ip_address(host)
        return  # literal already validated by _is_url_allowed
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, proto=6)
    if not infos:
        raise RuntimeError("stream_url_dns_empty")
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise RuntimeError("stream_url_resolves_to_non_global_ip")


async def stream_token_chunks(stream_url: str) -> AsyncIterator[list]:
    """Stream little-endian uint32 tokens. https only, no redirects,
    timeout and size capped. Trailing partial bytes are an error,
    not silently dropped."""
    if not _is_url_allowed(stream_url):
        raise RuntimeError("stream_url_not_allowed")
    await _check_stream_dns(stream_url)
    try:
        import httpx
    except ImportError:
        raise RuntimeError("httpx_unavailable")
    buffer = bytearray()
    total = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0),
                                 follow_redirects=False) as client:
        async with client.stream("GET", stream_url) as response:
            if response.status_code != 200:
                raise RuntimeError(f"stream_url returned {response.status_code}")
            async for chunk in response.aiter_bytes(CHUNK_SIZE):
                total += len(chunk)
                if total > MAX_STREAM_SIZE:
                    raise RuntimeError("stream_url_too_large")
                buffer.extend(chunk)
                while len(buffer) >= MAX_TOKEN_BATCH * 4:
                    yield [int.from_bytes(buffer[i:i + 4], "little")
                           for i in range(0, MAX_TOKEN_BATCH * 4, 4)]
                    del buffer[:MAX_TOKEN_BATCH * 4]
    if buffer:
        if len(buffer) % 4:
            raise RuntimeError("stream_url_trailing_partial_token")
        yield [int.from_bytes(buffer[i:i + 4], "little")
               for i in range(0, len(buffer), 4)]


# ── Task handlers ────────────────────────────────────────────────────────────
TaskHandler = Callable[[QStashTaskPayload], Awaitable[Optional[dict]]]
_HANDLERS: dict = {}
_DLQ_HANDLER: Optional[Callable[[bytes], Awaitable[None]]] = None


def register_task_handler(task_type: str, handler: TaskHandler) -> None:
    _HANDLERS[task_type] = handler


def unregister_task_handler(task_type: str) -> None:
    _HANDLERS.pop(task_type, None)


def register_dlq_handler(handler: Callable[[bytes], Awaitable[None]]) -> None:
    global _DLQ_HANDLER
    _DLQ_HANDLER = handler


async def _process_token_chunk(token_chunk_list: list, task_id: str) -> None:
    logger.debug("processing_token_chunk task_id=%s size=%d", task_id, len(token_chunk_list))
    await asyncio.sleep(0.01)


async def _process_simple_task(payload: QStashTaskPayload) -> None:
    logger.debug("processing_simple_task task_id=%s type=%s", payload.task_id, payload.task_type)
    if payload.task_type == "health":
        return
    await asyncio.sleep(0.05)


async def execute_ai_task(payload: QStashTaskPayload) -> dict:
    span_cm = (_tracer.start_as_current_span(f"ai_task.{payload.task_type}")
               if _tracer is not None else contextlib.nullcontext(None))
    with span_cm as span:
        try:
            handler = _HANDLERS.get(payload.task_type)
            if handler is not None:
                result = await handler(payload)
                return {"status": "completed", "task_id": payload.task_id,
                        **(result or {})}
            if payload.task_type == "health":
                return {"status": "completed", "task_id": payload.task_id}
            if os.environ.get("AXELR_QSTASH_ALLOW_STUB_TASKS") != "1":
                raise NoTaskHandlerError(f"no_handler_registered:{payload.task_type}")
            logger.warning("qstash_stub_task_acked task_id=%s type=%s",
                           payload.task_id, payload.task_type)
            if payload.payload_stream_url:
                async for token_chunk in stream_token_chunks(payload.payload_stream_url):
                    await _process_token_chunk(token_chunk, task_id=payload.task_id)
            elif payload.token_chunk:
                await _process_token_chunk(payload.token_chunk, task_id=payload.task_id)
            else:
                await _process_simple_task(payload)
            return {"status": "completed", "task_id": payload.task_id, "stub": True}
        except Exception as e:
            if span is not None:
                span.record_exception(e)
                span.set_attribute("task.status", "failure")
            raise


class _null_context(contextlib.nullcontext):  # backward compat
    pass


# ── Dedupe (successful deliveries only, single-worker) ───────────────────────
_seen: dict = {}
_seen_lock: Optional[asyncio.Lock] = None


def _dedupe_lock() -> asyncio.Lock:
    global _seen_lock
    if _seen_lock is None:
        _seen_lock = asyncio.Lock()
    return _seen_lock


async def _already_done(key: str) -> bool:
    async with _dedupe_lock():
        expiry = _seen.get(key)
        return expiry is not None and expiry > time.time()


async def _mark_done(key: str) -> None:
    async with _dedupe_lock():
        now = time.time()
        if len(_seen) >= _DEDUPE_MAX:
            for stale in [k for k, exp in _seen.items() if exp < now]:
                del _seen[stale]
        _seen[key] = now + _DEDUPE_TTL_S


# ── Routes ───────────────────────────────────────────────────────────────────
@router.post("/api/qstash/webhook", tags=["qstash", "webhooks"])
async def qstash_webhook(request: Request,
                         verified: bool = Depends(verify_qstash_signature)):
    if not verified:
        logger.warning("invalid_qstash_signature client_ip=%s",
                       request.client.host if request.client else "unknown")
        raise HTTPException(status_code=403, detail="Invalid request signature")
    raw = await request.body()
    if len(raw) > MAX_PAYLOAD_SIZE:
        raise HTTPException(413, "Payload too large")
    try:
        payload = QStashTaskPayload(**json.loads(raw))
    except Exception as e:
        logger.error("invalid_payload error=%s", e)
        raise HTTPException(422, "Invalid payload")
    if payload.payload_stream_url and not _is_url_allowed(payload.payload_stream_url):
        logger.warning("ssrf_attempt_blocked host=%s",
                       urlparse(payload.payload_stream_url).hostname)
        raise HTTPException(400, "Invalid payload stream URL")

    dedupe_key = request.headers.get("upstash-message-id") or payload.task_id
    if await _already_done(dedupe_key):
        return JSONResponse({"status": "completed", "task_id": payload.task_id,
                             "duplicate": True})
    logger.info("qstash_task_received task_id=%s type=%s",
                payload.task_id, payload.task_type)
    try:
        result = await execute_ai_task(payload)
    except NoTaskHandlerError as e:
        logger.error("qstash_no_handler task_id=%s error=%s", payload.task_id, e)
        raise HTTPException(501, "No handler registered for task type")
    except Exception as e:
        logger.error("qstash_task_failed task_id=%s error=%s", payload.task_id, e)
        raise HTTPException(500, "Task processing failed")
    await _mark_done(dedupe_key)
    return JSONResponse(result)


@router.post("/api/qstash/dlq", tags=["qstash", "webhooks"])
async def qstash_dlq(request: Request,
                     verified: bool = Depends(verify_qstash_signature)):
    if not verified:
        logger.warning("invalid_qstash_signature_dlq client_ip=%s",
                       request.client.host if request.client else "unknown")
        raise HTTPException(status_code=403, detail="Invalid request signature")
    raw = await request.body()
    if len(raw) > MAX_PAYLOAD_SIZE:
        raise HTTPException(413, "Payload too large")
    logger.error("qstash_dlq_received payload=%s",
                 raw.decode("utf-8", errors="replace")[:500])
    if _DLQ_HANDLER is not None:
        try:
            await _DLQ_HANDLER(raw)
        except Exception:
            logger.exception("qstash_dlq_handler_failed")
            raise HTTPException(500, "DLQ handler failed")
    # Without a DLQ handler this is log-only: dead letters are not persisted.
    return JSONResponse({"status": "received", "persisted": _DLQ_HANDLER is not None})


def init_instrumentation(app) -> None:
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app)
        logger.info("opentelemetry_instrumentation_initialized")
    except Exception:
        logger.info("opentelemetry_unavailable_skipping")


__all__ = [
    "CHUNK_SIZE", "MAX_PAYLOAD_SIZE", "MAX_STREAM_SIZE", "MAX_TOKEN_BATCH",
    "NoTaskHandlerError", "QStashTaskPayload", "execute_ai_task",
    "init_instrumentation", "register_dlq_handler", "register_task_handler",
    "router", "stream_token_chunks", "unregister_task_handler",
    "verify_qstash_signature",
]
