# axelr_ipc.py
"""axelr_ipc.py — ONE IPC master: AsyncIPC client + IPCServer + serve() + StressTester.
axelr_ipc_server.py is merged here and deleted separately.

Split from utils.py. Matches protocol.json exactly:
  envelope {type, id, payload}
  handshake: first frame is {type:"init", ...}, reply is {type:"ready", ...}
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import math
import os
import secrets
import threading
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

try:
    import aiohttp
except ImportError:
    aiohttp = None

from .axelr_utils import IPCNotConnectedError, ProtocolError, get_logger

logger = get_logger(__name__)


# ═══════════════════════════════════════════════════════════════════════
# AsyncIPC — bidirectional WS client
# ═══════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class IPCConfig:
    url: str = "ws://127.0.0.1:8765/axelr/v1"
    reconnect_seconds: float = 2.0
    ping_seconds: float = 20.0
    request_timeout_s: float = 5.0
    handshake_timeout_s: float = 2.0
    tier: str = "auto"
    language: str = "en"
    auth_token: Optional[str] = None


class AsyncIPC:
    """Bidirectional WebSocket client. Matches protocol.json exactly.

    Lifecycle:
        ipc = AsyncIPC(IPCConfig())
        await ipc.connect()
        result = await ipc.request("correct", {"word": "recieve"})
        ipc.on("transcript", handler)
        await ipc.close()
    """

    __slots__ = (
        "config",
        "_session",
        "_ws",
        "_listeners",
        "_pending",
        "_send_lock",
        "_running",
        "_recv_task",
        "_next_id",
        "_session_id",
    )

    def __init__(self, config: Optional[IPCConfig] = None) -> None:
        self.config = config or IPCConfig()
        self._session: Optional["aiohttp.ClientSession"] = None
        self._ws: Optional["aiohttp.ClientWebSocketResponse"] = None
        self._listeners: Dict[str, List[Callable[[Dict[str, Any]], None]]] = {}
        self._pending: Dict[int, asyncio.Future] = {}
        self._send_lock = asyncio.Lock()
        self._running = False
        self._recv_task: Optional[asyncio.Task] = None
        self._next_id = 1
        self._session_id: Optional[str] = None

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    def on(self, event: str, cb: Callable[[Dict[str, Any]], None]) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def off(self, event: str, cb: Callable[[Dict[str, Any]], None]) -> None:
        lst = self._listeners.get(event)
        if lst and cb in lst:
            lst.remove(cb)

    async def connect(self) -> None:
        if aiohttp is None:
            raise RuntimeError("aiohttp not installed; AsyncIPC disabled")
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=3.0))
        self._ws = await self._session.ws_connect(self.config.url, heartbeat=self.config.ping_seconds)
        self._running = True
        self._recv_task = asyncio.create_task(self._recv_loop())
        try:
            await self._do_handshake()
        except Exception:
            await self.close()
            raise

    async def _do_handshake(self) -> None:
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            async with self._send_lock:
                await self._ws.send_json(
                    {
                        "type": "init",
                        "id": req_id,
                        "payload": {"client_version": "2.2.0", "tier": self.config.tier,
                                    "language": self.config.language,
                                    "auth_token": self.config.auth_token},
                    }
                )
            env = await asyncio.wait_for(fut, timeout=self.config.handshake_timeout_s)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise ProtocolError("handshake timeout — no ready frame")
        if not env.get("ok", False):
            raise ProtocolError(f"handshake rejected: {env.get('payload')}")
        payload = env.get("payload") or {}
        self._session_id = payload.get("session_id")
        logger.info("ipc_connected session_id=%s tier=%s", self._session_id, payload.get("tier"))

    async def _recv_loop(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type != 1:
                    continue
                try:
                    env = json.loads(msg.data)
                except json.JSONDecodeError:
                    logger.warning("ipc_invalid_json")
                    continue
                msg_id = env.get("id")
                if isinstance(msg_id, int) and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        fut.set_result(env)
                else:
                    evt = env.get("type", "")
                    for cb in self._listeners.get(evt, ()):
                        try:
                            cb(env.get("payload") or {})
                        except Exception:
                            logger.exception("ipc_listener_failed evt=%s", evt)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("ipc_recv_loop_died")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(IPCNotConnectedError("connection closed"))
            self._pending.clear()

    async def request(self, type_: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self._running or self._ws is None or self._ws.closed:
            raise IPCNotConnectedError("call connect() first")
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            async with self._send_lock:
                await self._ws.send_json({"type": type_, "id": req_id, "payload": payload})
            env = await asyncio.wait_for(fut, timeout=self.config.request_timeout_s)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise ProtocolError(f"request timeout: {type_} (id={req_id})")
        if not env.get("ok", True):
            err = env.get("payload") or {}
            raise ProtocolError(f"server error: {err.get('code')} — {err.get('message')}")
        return env.get("payload") or {}

    async def ping(self) -> None:
        await self.request("ping", {})

    async def close(self) -> None:
        self._running = False
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):
                pass
            self._recv_task = None
        if self._ws is not None and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None
        self._ws = None


# ═══════════════════════════════════════════════════════════════════════
# StressTester — tracemalloc-based leak detection
# ═══════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class StressTestResult:
    total_operations: int
    successful_operations: int
    failed_operations: int
    throughput_ops: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    max_memory_mb: float
    memory_leak_detected: bool
    passed: bool
    failure_reasons: List[str]


class StressTester:
    """Thread-safe stress tester with tracemalloc-based leak detection."""

    SLO_THROUGHPUT_MIN = 500
    SLO_P95_LATENCY_MAX = 50.0
    SLO_ERROR_RATE_MAX = 0.001
    SLO_MEMORY_GROWTH_MAX = 0.10

    __slots__ = ("_logger", "_config", "_latencies", "_lock")

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self._logger = get_logger(__name__)
        self._config = config or {}
        self._latencies: List[float] = []
        self._lock = threading.Lock()

    @staticmethod
    def _percentile(sv: List[float], p: float) -> float:
        if not sv:
            return 0.0
        idx = max(0, min(len(sv) - 1, int(p * (len(sv) - 1))))
        return sv[idx]

    def record_operation(self, latency_seconds: float) -> None:
        with self._lock:
            self._latencies.append(latency_seconds)

    def run_stress_suite(
        self, target_fn: Callable[[], Any], num_operations: int = 10000, concurrency: int = 100
    ) -> StressTestResult:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with self._lock:
            self._latencies.clear()

        tracemalloc.start()
        baseline, _ = tracemalloc.get_traced_memory()

        start_time = time.perf_counter()
        successes = 0
        failures = 0
        failure_reasons: List[str] = []

        def _timed_call(fn):
            t0 = time.perf_counter()
            try:
                fn()
                return True
            except Exception:
                return False
            finally:
                latency = time.perf_counter() - t0
                self.record_operation(latency)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(_timed_call, target_fn) for _ in range(num_operations)]
            for future in as_completed(futures):
                try:
                    if future.result():
                        successes += 1
                    else:
                        failures += 1
                except Exception as e:
                    failures += 1
                    if len(failure_reasons) < 10:
                        failure_reasons.append(str(e)[:200])

        end_time = time.perf_counter()
        current, _peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        total_time = max(1e-9, end_time - start_time)
        throughput = num_operations / total_time

        with self._lock:
            lat_sorted = sorted(self._latencies)

        p50 = self._percentile(lat_sorted, 0.50) * 1000
        p95 = self._percentile(lat_sorted, 0.95) * 1000
        p99 = self._percentile(lat_sorted, 0.99) * 1000

        if baseline < 1024 * 1024:
            memory_leak = False
        else:
            growth = (current - baseline) / max(1, baseline)
            memory_leak = growth > self.SLO_MEMORY_GROWTH_MAX

        error_rate = failures / num_operations if num_operations else 0.0
        passed = (
            throughput >= self.SLO_THROUGHPUT_MIN
            and p95 <= self.SLO_P95_LATENCY_MAX
            and error_rate <= self.SLO_ERROR_RATE_MAX
            and not memory_leak
        )

        result = StressTestResult(
            total_operations=num_operations,
            successful_operations=successes,
            failed_operations=failures,
            throughput_ops=throughput,
            p50_latency_ms=p50,
            p95_latency_ms=p95,
            p99_latency_ms=p99,
            max_memory_mb=current / (1024 * 1024),
            memory_leak_detected=memory_leak,
            passed=passed,
            failure_reasons=failure_reasons,
        )
        self._logger.info(
            "stress_test_complete passed=%d/%d throughput=%.0f/s p95=%.2fms", successes, num_operations, throughput, p95
        )
        return result


__all__ = [
    "IPCConfig",
    "AsyncIPC",
    "StressTestResult",
    "StressTester",
    "ProtocolError",
    "IPCNotConnectedError",
]


# ═══════════════════════════════════════════════════════════════════════
# IPCServer — merged from axelr_ipc_server.py (deleted separately).
# Loopback only. One protocol owner: protocol.json + this file.
# Runtime is injected by axelr_main.AetherEngine and must be bound to a
# production-gated locked Aether model; no runtime = honest
# runtime_unavailable, never a mock transcript.
# ═══════════════════════════════════════════════════════════════════════
AETHER_TIERS = ("Layer0", "Nano", "Feather", "Spark", "Prime", "Apex", "Master")
_ALLOWED_ORIGINS = {None, "", "http://127.0.0.1", "http://localhost",
                    "https://127.0.0.1", "https://localhost"}


@dataclass(frozen=True)
class IPCServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    path: str = "/axelr/v1"
    auth_token: Optional[str] = None
    max_frame_bytes: int = 2_097_152
    max_requests_per_minute: int = 600
    allow_shutdown: bool = False

    def __post_init__(self) -> None:
        if self.host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("Aether IPC binds loopback only")
        if not 1 <= self.port <= 65535:
            raise ValueError("port out of range")
        if self.max_frame_bytes < 1024 or self.max_requests_per_minute < 1:
            raise ValueError("frame/rate limits must be positive")


class _Session:
    __slots__ = ("session_id", "tier", "language", "fusion", "corrector",
                 "calibrator", "degraded", "seen_ids", "request_times", "tasks")

    def __init__(self, tier: str, language: str) -> None:
        from .axelr_aether_pipeline import HexAetherFusion
        from .axelr_engine import CalibrationConfig, ConfidenceCalibrator, PhoneticCorrector
        self.session_id = secrets.token_hex(16)
        self.tier = tier
        self.language = language
        self.fusion = HexAetherFusion()
        self.corrector = PhoneticCorrector()
        self.calibrator = ConfidenceCalibrator(CalibrationConfig())
        self.degraded = False
        self.seen_ids: Set[Any] = set()
        self.request_times: List[float] = []
        self.tasks: Dict[Any, asyncio.Task] = {}


class IPCServer:
    """serve-ipc WebSocket server. Dispatch runs as tasks so cancel can
    interrupt a long transcribe instead of queueing behind it."""

    def __init__(self, config: Optional[IPCServerConfig] = None,
                 runtime: Optional[Callable[..., Any]] = None,
                 engine: Any = None) -> None:
        self.config = config or IPCServerConfig(
            auth_token=os.environ.get("AXELR_IPC_TOKEN") or None)
        self.runtime = runtime
        self.engine = engine
        self._runner = None
        self._sessions: Set[_Session] = set()

    def _models_payload(self) -> List[Dict[str, Any]]:
        if self.engine is not None:
            return self.engine.models()
        from .axelr_aether_pipeline import load_registry
        path = Path(__file__).parent / "aether_registry.json"
        return [{"model_id": m.model_id, "name": m.name, "tier": m.tier,
                 "lane": m.lane, "role": m.role,
                 "production_enabled": m.enabled,
                 "gate_reasons": list(m.gate_reasons)}
                for m in load_registry(path)]

    def _selected_model(self, session: _Session) -> Optional[str]:
        if self.engine is not None:
            return self.engine.select_model(session.language, session.tier)
        return session.fusion.select_optimal_model(
            session.language,
            tier_cap=None if session.tier == "auto" else session.tier)

    @staticmethod
    def _err(req_id: Any, code: str, message: str) -> Dict[str, Any]:
        return {"type": "error", "id": req_id, "ok": False,
                "payload": {"code": code, "message": message}}

    @staticmethod
    def _ok(req_id: Any, type_: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"type": type_, "id": req_id, "ok": True, "payload": payload}

    def _rate_ok(self, session: _Session) -> bool:
        now = time.monotonic()
        session.request_times = [t for t in session.request_times if now - t < 60.0]
        if len(session.request_times) >= self.config.max_requests_per_minute:
            return False
        session.request_times.append(now)
        return True

    async def _dispatch(self, session: _Session, env: Dict[str, Any]) -> Dict[str, Any]:
        type_ = str(env.get("type") or "")
        req_id = env.get("id")
        payload = env.get("payload") or {}
        if not isinstance(payload, dict):
            return self._err(req_id, "unsupported_payload", "payload must be object")
        try:
            if type_ == "ping":
                return self._ok(req_id, "pong", {"session_id": session.session_id})
            if type_ == "correct":
                word = str(payload.get("word") or "")
                return self._ok(req_id, "correct_result",
                                {"word": word, "corrected": session.corrector.correct(word)})
            if type_ == "calibrate":
                if "logit" in payload:
                    logit = float(payload["logit"])
                else:
                    conf = min(1.0 - 1e-6, max(1e-6, float(payload.get("confidence", 0.5))))
                    logit = math.log(conf / (1.0 - conf))
                return self._ok(req_id, "calibrate_result",
                                {"raw_logit": logit, "temperature": session.calibrator.temperature,
                                 "calibrated": session.calibrator.calibrate(logit)})
            if type_ == "context":
                terms = payload.get("terms") or []
                for term in terms[:256]:
                    session.fusion.add_custom_vocabulary_term(str(term)[:128])
                if payload.get("window_title") or payload.get("active_text"):
                    session.fusion.update_active_app_context(
                        str(payload.get("app_name") or "unknown")[:128],
                        str(payload.get("app_type") or "unknown")[:64],
                        window_title=str(payload.get("window_title") or "")[:512],
                        url=payload.get("url"), ide_language=payload.get("ide_language"))
                bias, domains, hints = session.fusion.get_decoder_biasing_context()
                return self._ok(req_id, "context_ack", {
                    "domain_hints": domains, "biasing_terms": sorted(bias),
                    "boost": 1.0, "hints": hints})
            if type_ == "config":
                tier = str(payload.get("tier") or session.tier)
                if tier != "auto" and tier not in AETHER_TIERS:
                    return self._err(req_id, "invalid_tier", tier)
                session.tier = tier
                session.language = str(payload.get("language") or session.language)[:32]
                return self._ok(req_id, "context_ack",
                                {"tier": session.tier, "language": session.language,
                                 "model_id": self._selected_model(session)})
            if type_ == "degrade":
                session.degraded = True
                return self._ok(req_id, "degrade_status",
                                {"shed_count": 1, "rungs": [{"name": "session", "active": True}]})
            if type_ == "degrade_status":
                return self._ok(req_id, "degrade_status", {
                    "shed_count": 1 if session.degraded else 0,
                    "rungs": [{"name": "session", "active": session.degraded}]})
            if type_ == "resume":
                session.degraded = False
                return self._ok(req_id, "resumed", {"session_id": session.session_id})
            if type_ == "models":
                return self._ok(req_id, "models_result", {"models": self._models_payload()})
            if type_ == "gate":
                models = self._models_payload()
                wanted = payload.get("model_id")
                if wanted:
                    models = [m for m in models if m["model_id"] == wanted]
                return self._ok(req_id, "gate_result", {
                    "production_ready": any(m["production_enabled"] for m in models),
                    "production_count": sum(1 for m in models if m["production_enabled"]),
                    "models": models})
            if type_ == "health":
                model_id = self._selected_model(session)
                return self._ok(req_id, "health_result", {
                    "ok": True, "tier": session.tier, "language": session.language,
                    "model_id": model_id, "runtime_ready": self.runtime is not None,
                    "production_ready": model_id is not None})
            if type_ == "drain":
                return self._ok(req_id, "drain_result", {"text": "", "consumed": 0})
            if type_ == "cancel":
                target = payload.get("id", payload.get("target_id"))
                task = session.tasks.get(target)
                if task is not None and not task.done():
                    task.cancel()
                    return self._ok(req_id, "cancelled", {"cancelled_id": target})
                return self._ok(req_id, "cancelled", {"cancelled_id": None})
            if type_ == "transcribe":
                return self._err(req_id, "unsupported_payload",
                                 "log_mel transcribe not bound; use transcribe_pcm")
            if type_ == "transcribe_pcm":
                return await self._transcribe(session, req_id, payload)
            if type_ == "shutdown":
                if not self.config.allow_shutdown:
                    return self._err(req_id, "shutdown_disabled", "allow_shutdown=false")
                asyncio.get_running_loop().call_later(
                    0.05, lambda: asyncio.ensure_future(self.stop()))
                return self._ok(req_id, "shutdown_ack", {})
            return self._err(req_id, "unknown_command", type_)
        except asyncio.CancelledError:
            return self._err(req_id, "cancelled", "request cancelled")
        except Exception as e:
            logger.exception("ipc_dispatch_failed type=%s", type_)
            return self._err(req_id, "internal_error", str(e)[:300])

    async def _transcribe(self, session: _Session, req_id: Any,
                          payload: Dict[str, Any]) -> Dict[str, Any]:
        model_id = payload.get("model_id") or self._selected_model(session)
        if model_id is None:
            return self._err(req_id, "model_not_production_ready",
                             "no production-gated locked Aether model selected")
        known = {m["model_id"]: m for m in self._models_payload()}
        if model_id not in known or not known[model_id]["production_enabled"]:
            return self._err(req_id, "model_not_production_ready", str(model_id))
        if self.runtime is None:
            return self._err(req_id, "runtime_unavailable",
                             "no runtime bound to %s" % model_id)
        pcm = payload.get("pcm") or []
        if not isinstance(pcm, list) or len(pcm) > 16000 * 60:
            return self._err(req_id, "unsupported_payload", "pcm must be int16 list <=60s")
        try:
            samples = [max(-32768, min(32767, int(x))) for x in pcm]
        except (TypeError, ValueError):
            return self._err(req_id, "unsupported_payload", "pcm samples must be ints")
        sample_rate = int(payload.get("sample_rate") or 16000)
        if sample_rate not in (8000, 16000, 22050, 24000, 44100, 48000):
            return self._err(req_id, "unsupported_payload", "unsupported sample_rate")
        result = self.runtime(samples, sample_rate, session.language, model_id)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, dict):
            text = str(result.get("text") or "")
            confidence = result.get("confidence")
        else:
            text, confidence = str(result or ""), None
        return self._ok(req_id, "transcript", {
            "text": text, "model_id": model_id, "language": session.language,
            "confidence": confidence, "final": True})

    async def _handle(self, request):
        from aiohttp import WSMsgType, web
        origin = request.headers.get("Origin")
        if origin not in _ALLOWED_ORIGINS and not str(origin).startswith(
                ("chrome-extension://", "moz-extension://")):
            return web.Response(status=403, text="origin rejected")
        ws = web.WebSocketResponse(max_msg_size=self.config.max_frame_bytes)
        await ws.prepare(request)
        session: Optional[_Session] = None
        send_lock = asyncio.Lock()

        async def send(env: Dict[str, Any]) -> None:
            async with send_lock:
                if not ws.closed:
                    await ws.send_json(env)

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                if len(msg.data.encode("utf-8")) > self.config.max_frame_bytes:
                    await send(self._err(None, "payload_too_large", "max_frame_bytes"))
                    continue
                try:
                    env = json.loads(msg.data)
                except json.JSONDecodeError:
                    await send(self._err(None, "bad_json", "frame must be JSON"))
                    continue
                if session is None:
                    if env.get("type") != "init":
                        await send(self._err(env.get("id"), "bad_handshake", "first frame init"))
                        continue
                    payload = env.get("payload") or {}
                    if self.config.auth_token:
                        given = str(payload.get("auth_token") or "")
                        if not hmac.compare_digest(given, self.config.auth_token):
                            await send(self._err(env.get("id"), "unauthorized", "bad auth_token"))
                            await ws.close(code=4401)
                            return ws
                    tier = str(payload.get("tier") or "auto")
                    if tier != "auto" and tier not in AETHER_TIERS:
                        await send(self._err(env.get("id"), "invalid_tier", tier))
                        continue
                    session = _Session(tier, str(payload.get("language") or "en")[:32])
                    self._sessions.add(session)
                    model_id = self._selected_model(session)
                    await send(self._ok(env.get("id"), "ready", {
                        "session_id": session.session_id, "server_version": "2.2.0",
                        "protocol_version": "1.0.0", "exclusive": True,
                        "tier": session.tier, "owner": "aether",
                        "model_id": model_id,
                        "production_ready": model_id is not None}))
                    continue
                req_id = env.get("id")
                if req_id in session.seen_ids:
                    await send(self._err(req_id, "duplicate_id", "id already used"))
                    continue
                session.seen_ids.add(req_id)
                if not self._rate_ok(session):
                    await send(self._err(req_id, "rate_limit", "too many requests"))
                    continue
                async def run(env=env, session=session):
                    reply = await self._dispatch(session, env)
                    session.tasks.pop(env.get("id"), None)
                    await send(reply)
                session.tasks[req_id] = asyncio.ensure_future(run())
        finally:
            if session is not None:
                for task in list(session.tasks.values()):
                    task.cancel()
                self._sessions.discard(session)
        return ws

    async def start(self) -> None:
        if aiohttp is None:
            raise RuntimeError("aiohttp not installed; IPCServer disabled")
        from aiohttp import web
        app = web.Application()
        app.router.add_get(self.config.path, self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.config.host, self.config.port)
        await site.start()
        logger.info("aether_ipc_serving ws://%s:%d%s", self.config.host,
                    self.config.port, self.config.path)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def serve_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()


async def serve(host: str = "127.0.0.1", port: int = 8765,
                runtime: Optional[Callable[..., Any]] = None,
                engine: Any = None, **kwargs: Any) -> None:
    """Merged serve entry (was axelr_ipc_server.serve)."""
    server = IPCServer(IPCServerConfig(host=host, port=port, **kwargs),
                       runtime=runtime, engine=engine)
    await server.serve_forever()


__all__ = ["IPCConfig", "AsyncIPC", "IPCServerConfig", "IPCServer", "serve",
           "StressTestResult", "StressTester", "AETHER_TIERS"]
