from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
from typing import AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

logger = logging.getLogger("axelr.qstash.webhook")
router = APIRouter()

CHUNK_SIZE = 1024 * 1024
MAX_TOKEN_BATCH = 1024
MAX_PAYLOAD_SIZE = 5 * 1024 * 1024


try:
    from opentelemetry import trace

    _tracer = trace.get_tracer("axelr.qstash")
except Exception:
    _tracer = None


class QStashTaskPayload(BaseModel):
    task_id: str = Field(..., description="Unique task identifier")
    task_type: str = Field(
        ...,
        pattern="^(embedding|inference|storage|persistence|health)$",
    )
    payload_stream_url: Optional[str] = Field(None)
    token_chunk: Optional[list[int]] = Field(None)
    metadata: dict = Field(default_factory=dict)

    @property
    def is_write_operation(self) -> bool:
        return self.task_type in ("storage", "persistence")


async def verify_qstash_signature(request: Request) -> bool:
    key = (os.getenv("UPSTASH_QSTASH_CURRENT_SIGNING_KEY") or "").strip()
    path = request.url.path
    is_dlq = path.endswith("/dlq")
    if not key:
        env = (os.getenv("ENVIRONMENT") or "development").lower()
        if env == "production" or is_dlq:
            logger.error("qstash_signing_key_missing_prod_or_dlq")
            return False
        logger.warning("qstash_signing_key_missing_dev_mode")
        return True
    try:
        body = await request.body()
        sig_header = request.headers.get("upstash-signature", "")
        if not sig_header:
            return False
        provided = sig_header.split("=", 1)[-1].strip()
        expected = base64.b64encode(hmac.new(key.encode(), body, hashlib.sha256).digest()).decode()
        return hmac.compare_digest(provided, expected)
    except Exception as e:
        logger.warning("qstash_signature_verify_failed error=%s", e)
        return False


def _is_url_allowed(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("https",):
        return False

    host = parsed.hostname or ""

    # Block cloud metadata endpoints
    cloud_metadata_hosts = {
        "169.254.169.254", "metadata.google.internal", "metadata",
        "instance-data.ec2.internal", "100.100.100.200",
        "k8s.default.svc.cluster.local", "kubernetes.default.svc",
        "192.0.0.192", "192.0.2.0", "198.51.100.0", "203.0.113.0"
    }
    if host.lower() in cloud_metadata_hosts:
        return False

    # Block private and reserved IP ranges
    private_subnet_prefixes = [
        "10.", "192.168.", "172.16.", "172.17.", "172.18.", "172.19.",
        "172.20.", "172.21.", "172.22.", "172.23.", "172.24.", "172.25.",
        "172.26.", "172.27.", "172.28.", "172.29.", "172.30.", "172.31.",
        "127.", "169.254.", "localhost", "0.", "fc00:", "fe80:", "::1",
        "fd00:", "100.64.", "192.0.0.", "192.0.2.", "198.51.100.", "203.0.113.",
        "224.", "239.", "255.", "ff00:", "ff02:"
    ]

    # Check hostname against prefixes
    host_lower = host.lower()
    if any(host_lower.startswith(prefix) for prefix in private_subnet_prefixes):
        return False

    # Try to parse as IP address for comprehensive range checking
    try:
        ip = ipaddress.ip_address(host)
        return not (
            ip.is_private or ip.is_loopback or ip.is_link_local or
            ip.is_reserved or ip.is_multicast or ip.is_site_local
        )
    except ValueError:
        # Not an IP address, additional hostname checks
        if ".internal" in host_lower or ".local" in host_lower or ".cluster" in host_lower:
            return False
        return True


async def stream_token_chunks(stream_url: str) -> AsyncIterator[list[int]]:
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.get(stream_url) as response:
            if response.status != 200:
                raise RuntimeError(f"stream_url returned {response.status}")
            buffer = bytearray()
            async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                buffer.extend(chunk)
                while len(buffer) >= MAX_TOKEN_BATCH * 4:
                    token_batch = [
                        int.from_bytes(buffer[i : i + 4], byteorder="little") for i in range(0, MAX_TOKEN_BATCH * 4, 4)
                    ]
                    yield token_batch
                    buffer = buffer[MAX_TOKEN_BATCH * 4 :]
            if buffer:
                token_batch = [
                    int.from_bytes(buffer[i : i + 4], byteorder="little") for i in range(0, len(buffer) - 3, 4)
                ]
                yield token_batch


async def _process_token_chunk(token_chunk_list: list[int], task_id: str) -> None:
    logger.debug("processing_token_chunk task_id=%s size=%d", task_id, len(token_chunk_list))
    await asyncio.sleep(0.01)


async def _process_simple_task(payload: QStashTaskPayload) -> None:
    logger.debug("processing_simple_task task_id=%s type=%s", payload.task_id, payload.task_type)
    if payload.task_type == "health":
        return
    await asyncio.sleep(0.05)


async def execute_ai_task(payload: QStashTaskPayload) -> dict:
    task_id = payload.task_id
    span_cm = _tracer.start_as_current_span(f"ai_task.{task_id}") if _tracer is not None else _null_context()
    try:
        with span_cm as span:
            try:
                if payload.payload_stream_url:
                    async for token_chunk in stream_token_chunks(payload.payload_stream_url):
                        await _process_token_chunk(token_chunk, task_id=task_id)
                elif payload.token_chunk:
                    await _process_token_chunk(payload.token_chunk, task_id=task_id)
                else:
                    await _process_simple_task(payload)
                return {"status": "completed", "task_id": task_id, "memory_released": True}
            except Exception as e:
                if span is not None:
                    span.record_exception(e)
                    span.set_attribute("task.status", "failure")
                raise
    finally:
        pass


class _null_context:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


@router.post("/api/qstash/webhook", tags=["qstash", "webhooks"])
async def qstash_webhook(
    request: Request,
    verified: bool = Depends(verify_qstash_signature),
) -> Response:
    if not verified:
        client_ip = request.client.host if request.client else "unknown"
        logger.warning("invalid_qstash_signature client_ip=%s", client_ip)
        raise HTTPException(status_code=403, detail="Invalid request signature")

    try:
        raw = await request.body()
        if len(raw) > MAX_PAYLOAD_SIZE:
            raise HTTPException(413, "Payload too large")
        try:
            payload = QStashTaskPayload(**json.loads(raw))
        except Exception as e:
            logger.error("invalid_payload error=%s", e)
            raise HTTPException(422, str(e)[:200])
        logger.info("qstash_task_received task_id=%s type=%s", payload.task_id, payload.task_type)
        if payload.payload_stream_url and not _is_url_allowed(payload.payload_stream_url):
            logger.warning("ssrf_attempt_blocked url=%s", payload.payload_stream_url)
            raise HTTPException(400, "Invalid payload stream URL")
        result = await execute_ai_task(payload)
        return Response(
            content=json.dumps(result),
            media_type="application/json",
            status_code=200,
        )
    except json.JSONDecodeError as e:
        logger.error("invalid_json_payload error=%s", e)
        raise HTTPException(400, "Invalid JSON payload")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("qstash_task_failed error=%s", e)
        raise HTTPException(500, f"Task processing failed: {str(e)[:200]}")


@router.post("/api/qstash/dlq", tags=["qstash", "webhooks"])
async def qstash_dlq(request: Request, verified: bool = Depends(verify_qstash_signature)) -> Response:
    if not verified:
        client_ip = request.client.host if request.client else "unknown"
        logger.warning("invalid_qstash_signature client_ip=%s", client_ip)
        raise HTTPException(status_code=403, detail="Invalid request signature")
    raw = await request.body()
    logger.error("qstash_dlq_received payload=%s", raw.decode("utf-8", errors="replace")[:500])
    return Response(status_code=200, content=json.dumps({"status": "received"}))


def init_instrumentation(app) -> None:
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app)
        logger.info("opentelemetry_instrumentation_initialized")
    except Exception:
        logger.info("opentelemetry_unavailable_skipping")


__all__ = ["router", "init_instrumentation"]
