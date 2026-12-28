# core/orchestration.py
"""
AXELR — Orchestration (master)
================================
Merged: orchestration.py + misc_utils.py §1-3 (warmup/pacemaker,
prewarm, error explainer). Generic helpers went to core/utils.py.

    §1 TaskScheduler · Priority · Task
    §2 Lazy singletons (pipeline / memory / scheduler)
    §3 Warmup + pacemaker
    §4 Prewarm
    §5 Error explainer
    §6 Re-exports from canonical homes + audit

Canonical homes (unchanged):
    pipeline.py   — ResilientPipeline, ProviderCascade, tier constants
    resilience.py — Tier, TIERS, ladder_run, HotSwapDetector
    adaptive.py   — hedge_wrap, canonical_system, adapt_max_tokens

Fixes vs old files: scheduler no longer needs a running loop at
construction, no 10ms busy-poll, schedule-after-close raises instead of
silently leaking the coroutine, audit() no longer instantiates the
pipeline, and prewarm names are the real ones (old re-export imported
non-existent `signal`/`cancel`, so prewarm was always stubbed out).
"""
from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable

from .adaptive import adapt_max_tokens, canonical_system, hedge_wrap, record_token_ratio
from .pipeline import (
    AXELR_COGNITION_LEVEL, FAST_TIER_DEADLINE_S, MAX_ROUNDS,
    PIPELINE_DEADLINE_S, PRO_TIER_DEADLINE_S, RACE_WIDTH,
    ProviderCascade, ResilientPipeline,
)
from .resilience import (
    TIERS, HotSwapDetector, HotSwapResult, ProviderFunc, Tier,
    get_hot_swap_detector, ladder_run,
)

logger = logging.getLogger("axelr.orchestration")

__all__ = [
    "TaskScheduler", "Priority", "Task", "get_task_scheduler",
    "get_pipeline", "get_memory_pipeline", "run_pipeline", "stream_pipeline",
    "signal_warmup", "pacemaker_loop",
    "signal_prewarm", "cancel_prewarm", "prewarm_snapshot",
    "ErrorSignature", "detect_error", "explain",
    "get_hot_swap_detector", "ResilientPipeline", "ProviderCascade",
    "AXELR_COGNITION_LEVEL", "MAX_ROUNDS", "RACE_WIDTH",
    "PIPELINE_DEADLINE_S", "FAST_TIER_DEADLINE_S", "PRO_TIER_DEADLINE_S",
    "Tier", "TIERS", "ladder_run", "HotSwapResult", "HotSwapDetector",
    "ProviderFunc", "hedge_wrap", "canonical_system", "adapt_max_tokens",
    "record_token_ratio", "pipeline_stats", "audit",
]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


# ═══════════════════════════════════════════════════════════════════════════
# §1 — Task scheduler (event-driven heap, lazy start)
# ═══════════════════════════════════════════════════════════════════════════
class Priority(IntEnum):
    LOW = 0
    NORMAL = 1
    HIGH = 2
    CRITICAL = 3


@dataclass(slots=True)
class Task:
    id: str
    coro: Awaitable[Any]
    priority: int
    created_at: float = field(default_factory=time.time)
    executed_at: float | None = None
    completed_at: float | None = None
    success: bool | None = None
    error: str | None = None


class TaskScheduler:
    """Priority queue of fire-and-forget coroutines, bounded concurrency.

    Construct anywhere; the worker starts on first schedule() inside a
    running loop. schedule() after close() raises and closes the coro.
    """

    def __init__(self, max_concurrency: int = 10, max_queue: int = 1000) -> None:
        self._max_concurrency = max(1, int(max_concurrency))
        self._max_queue = max(1, int(max_queue))
        self._heap: list[tuple[int, int, Task]] = []  # (-priority, seq, task)
        self._seq = itertools.count()
        self._running: set[asyncio.Task[None]] = set()
        self._worker: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None  # created in schedule(), in-loop
        self._closed = False
        self._stats = {"scheduled": 0, "completed": 0, "failed": 0, "rejected": 0}

    def schedule(self, coro: Awaitable[Any], priority: int = Priority.NORMAL) -> str:
        if self._closed:
            _close_coro(coro)
            raise RuntimeError("TaskScheduler is closed")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _close_coro(coro)
            raise RuntimeError("schedule() requires a running event loop") from None
        if len(self._heap) >= self._max_queue:
            _close_coro(coro)
            self._stats["rejected"] += 1
            raise RuntimeError("TaskScheduler queue full")
        task = Task(id=uuid.uuid4().hex[:8], coro=coro, priority=int(priority))
        heapq.heappush(self._heap, (-task.priority, next(self._seq), task))
        self._stats["scheduled"] += 1
        if self._wake is None:
            self._wake = asyncio.Event()
        if self._worker is None or self._worker.done():
            self._worker = loop.create_task(self._worker_loop(), name="task_scheduler_worker")
        self._wake.set()
        return task.id

    async def _worker_loop(self) -> None:
        assert self._wake is not None
        while not self._closed or self._heap or self._running:
            while self._heap and len(self._running) < self._max_concurrency:
                _, _, task = heapq.heappop(self._heap)
                at = asyncio.create_task(self._execute_task(task), name=f"task_{task.id}")
                self._running.add(at)
                at.add_done_callback(self._running.discard)
            if self._closed and not self._heap and not self._running:
                break
            self._wake.clear()
            if self._heap and len(self._running) < self._max_concurrency:
                continue  # scheduled between check and clear; do not sleep
            if self._closed and not self._heap and not self._running:
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=0.5)
        # Never-run coroutines must be closed, not leaked.
        while self._heap:
            _close_coro(heapq.heappop(self._heap)[2].coro)

    async def _execute_task(self, task: Task) -> None:
        task.executed_at = time.time()
        try:
            await task.coro
            task.success = True
            self._stats["completed"] += 1
        except asyncio.CancelledError:
            task.success = False
            task.error = "cancelled"
            raise
        except Exception as e:
            task.success = False
            task.error = str(e)[:200]
            self._stats["failed"] += 1
            logger.error("task_failure id=%s error=%s", task.id, task.error)
        finally:
            task.completed_at = time.time()
            if self._wake is not None:
                self._wake.set()

    def snapshot(self) -> dict[str, Any]:
        return {"queued": len(self._heap), "running": len(self._running),
                "closed": self._closed, "stats": dict(self._stats)}

    async def close(self, *, wait: bool = True, timeout_s: float = 10.0) -> None:
        self._closed = True
        if self._wake is not None:
            self._wake.set()
        if self._worker is None:
            while self._heap:
                _close_coro(heapq.heappop(self._heap)[2].coro)
            return
        if wait:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(self._worker), timeout=timeout_s)
        if not self._worker.done():
            for t in list(self._running):
                t.cancel()
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._worker


def _close_coro(coro: Awaitable[Any]) -> None:
    close = getattr(coro, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


# ═══════════════════════════════════════════════════════════════════════════
# §2 — Lazy singletons
# ═══════════════════════════════════════════════════════════════════════════
_PIPELINE_LOCK = threading.Lock()
_PIPELINE: ResilientPipeline | None = None
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER: TaskScheduler | None = None
_MEMORY_PIPELINE_LOCK = threading.Lock()
_MEMORY_PIPELINE: Any | None = None


def get_memory_pipeline(db_path: str | None = None) -> Any:
    global _MEMORY_PIPELINE
    if _MEMORY_PIPELINE is not None:
        return _MEMORY_PIPELINE
    with _MEMORY_PIPELINE_LOCK:
        if _MEMORY_PIPELINE is None:
            from pathlib import Path
            from .elite_memory_pipeline import EliteMemoryPipeline
            path = Path(db_path) if db_path else Path.home() / ".axelr" / "memory.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            _MEMORY_PIPELINE = EliteMemoryPipeline(db_path=str(path))
        return _MEMORY_PIPELINE


def get_pipeline() -> ResilientPipeline:
    global _PIPELINE
    if _PIPELINE is not None:
        return _PIPELINE
    with _PIPELINE_LOCK:
        if _PIPELINE is None:
            _PIPELINE = ResilientPipeline()
        return _PIPELINE


async def run_pipeline(**kwargs: Any) -> dict[str, Any]:
    return await get_pipeline().run(**kwargs)


async def stream_pipeline(**kwargs: Any):
    async for item in get_pipeline().stream(**kwargs):
        yield item


def get_task_scheduler() -> TaskScheduler:
    global _SCHEDULER
    if _SCHEDULER is not None and not _SCHEDULER.snapshot()["closed"]:
        return _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None or _SCHEDULER.snapshot()["closed"]:
            _SCHEDULER = TaskScheduler()
        return _SCHEDULER


# ═══════════════════════════════════════════════════════════════════════════
# §3 — Predictive warmup + pacemaker (ex-misc_utils §1)
# ═══════════════════════════════════════════════════════════════════════════
_WARMUP_KEY = "axelr:warmup:signal"
_WARMUP_TTL_S = 5


async def signal_warmup(redis_client: Any) -> bool:
    if redis_client is None:
        return False
    try:
        await redis_client.setex(_WARMUP_KEY, _WARMUP_TTL_S, str(time.time()))
        return True
    except Exception:
        return False


async def pacemaker_loop(state: object, *, interval_s: float = 0.5) -> None:
    """Lifespan task: ping Redis/DB while a warmup signal is fresh."""
    while True:
        try:
            await asyncio.sleep(interval_s)
            redis = getattr(state, "redis_client", None)
            if redis is None:
                continue
            with contextlib.suppress(Exception):
                if await redis.get(_WARMUP_KEY) is None:
                    continue
            db = getattr(state, "db", None)
            if getattr(state, "db_available", False) and db is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(db.command("ping"), timeout=0.5)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(redis.ping(), timeout=0.3)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.debug("pacemaker_loop_error error=%s", e)


# ═══════════════════════════════════════════════════════════════════════════
# §4 — Prewarm (ex-misc_utils §2)
# ═══════════════════════════════════════════════════════════════════════════
_COOLDOWN_S = _env_float("AXELR_PREWARM_COOLDOWN_S", 90.0)
_MAX_CONCURRENT = max(1, _env_int("AXELR_PREWARM_MAX_CONCURRENT", 4))
_PREWARM_TIMEOUT_S = _env_float("AXELR_PREWARM_TIMEOUT_S", 6.0)
_PREWARM_ENABLED = os.getenv("AXELR_PREWARM", "true").lower() in ("1", "true", "yes")

_SYNTHETIC_PROMPTS: dict[str, str] = {
    "extraction": ("Extract the requested fields from the following record. "
                   "Return a compact JSON array inside ```json fences.\n\n"
                   "<record>\nfield1: value1\nfield2: value2\n</record>\n"),
    "structuring": ("Return a single JSON object with the requested keys.\n\n"
                    "<request>summarize the following in a structured form</request>\n"),
    "frontend": ("Produce a single self-contained HTML document with inline CSS "
                 "and JS. Modern styling.\n\n"
                 "<request>build a small landing page</request>\n"),
    "touch_fix": ("Fix the following code. Return the full corrected file inside "
                  "a single fenced block.\n\n<code>def f(): pass</code>\n"),
}


@dataclass(slots=True)
class _PrewarmEntry:
    workspace: str
    task_type: str
    started_at: float
    task: asyncio.Task[None] | None = None
    result: str = ""


_state: dict[str, Any] = {
    "in_flight": {}, "last_ts": {},
    "stats": {"signals": 0, "fires": 0, "coalesced": 0, "cancelled": 0,
              "skipped_cooldown": 0, "skipped_cap": 0,
              "skipped_disabled": 0, "skipped_unavailable": 0},
}


def _key(workspace: str, task_type: str) -> tuple[str, str]:
    return (workspace or "chat", task_type or "structuring")


async def _run_prewarm(workspace: str, task_type: str, prompt_hint: str) -> None:
    key = _key(workspace, task_type)
    entry: _PrewarmEntry | None = _state["in_flight"].get(key)
    try:
        try:
            from .twin_engine import execute_local_inference
        except Exception as e:
            logger.debug("prewarm_twin_import_failed error=%s", e)
            _state["stats"]["skipped_unavailable"] += 1
            if entry:
                entry.result = "skipped:no_engine"
            return
        synthetic = _SYNTHETIC_PROMPTS.get(task_type, _SYNTHETIC_PROMPTS["structuring"])
        if prompt_hint:
            synthetic = prompt_hint[:200] + "\n\n" + synthetic
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(
                execute_local_inference(workspace, task_type, synthetic),
                timeout=_PREWARM_TIMEOUT_S)
        except asyncio.TimeoutError:
            if entry:
                entry.result = "error:timeout"
            return
        except asyncio.CancelledError:
            if entry:
                entry.result = "cancelled"
            raise
        except Exception as e:
            if entry:
                entry.result = f"error:{type(e).__name__}"
            logger.debug("prewarm_inference_failed error=%s", e)
            return
        if entry:
            entry.result = "ok"
        _state["stats"]["fires"] += 1
        logger.debug("prewarm_done workspace=%s task=%s elapsed_ms=%.0f",
                     workspace, task_type, (time.monotonic() - t0) * 1000)
    finally:
        _state["in_flight"].pop(key, None)


def signal_prewarm(workspace: str, task_type: str, prompt_hint: str = "") -> bool:
    """Schedule a prewarm. Never raises. False = disabled/no loop/cap/cooldown."""
    if not _PREWARM_ENABLED:
        _state["stats"]["skipped_disabled"] += 1
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _state["stats"]["signals"] += 1
    key = _key(workspace, task_type)
    now = time.monotonic()
    if key in _state["in_flight"]:
        _state["stats"]["coalesced"] += 1
        return True
    if now - _state["last_ts"].get(key, 0.0) < _COOLDOWN_S:
        _state["stats"]["skipped_cooldown"] += 1
        return False
    if len(_state["in_flight"]) >= _MAX_CONCURRENT:
        _state["stats"]["skipped_cap"] += 1
        return False
    # Bound last_ts growth: drop entries older than 10x cooldown.
    if len(_state["last_ts"]) > 512:
        cutoff = now - _COOLDOWN_S * 10
        _state["last_ts"] = {k: v for k, v in _state["last_ts"].items() if v > cutoff}
    _state["last_ts"][key] = now
    entry = _PrewarmEntry(workspace=workspace, task_type=task_type, started_at=now)
    _state["in_flight"][key] = entry
    entry.task = loop.create_task(
        _run_prewarm(workspace, task_type, prompt_hint),
        name=f"prewarm::{key[0]}::{key[1]}")
    return True


def cancel_prewarm(workspace: str, task_type: str) -> bool:
    entry = _state["in_flight"].get(_key(workspace, task_type))
    if entry is None or entry.task is None or entry.task.done():
        return False
    entry.task.cancel()
    _state["stats"]["cancelled"] += 1
    return True


def prewarm_snapshot() -> dict[str, Any]:
    now = time.monotonic()
    return {"enabled": _PREWARM_ENABLED,
            "in_flight": [{"workspace": e.workspace, "task_type": e.task_type,
                           "started_s": now - e.started_at, "result": e.result}
                          for e in _state["in_flight"].values()],
            "stats": dict(_state["stats"])}


# ═══════════════════════════════════════════════════════════════════════════
# §5 — Error explainer (ex-misc_utils §3)
# ═══════════════════════════════════════════════════════════════════════════
RouteFn = Callable[..., Awaitable[dict[str, Any]]]
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):[\s\S]{0,3000}")
_JS_ERROR_RE = re.compile(r"^\s*(?:Uncaught\s+)?([A-Z][A-Za-z]+Error):\s*(.+)$", re.MULTILINE)
_HTTP_5XX_RE = re.compile(r"\bHTTP[/ ]?5\d\d\b|\bstatus[: ]+5\d\d\b", re.IGNORECASE)
_PY_EXC_RE = re.compile(r"^([A-Z][A-Za-z]+(?:Error|Exception|Warning)):\s*(.+)$", re.MULTILINE)
_MAX_SIGNATURE_CHARS = 1200

_EXPLAIN_PROMPT = """\
<instant_explainer>
You are a senior engineer. Explain this error in ≤ 80 words.
Error: {signature}
Return ONLY a compact JSON object with these exact keys:
{{"cause": "<one sentence>", "fix": "<one sentence>", "guard": "<one line code or check>"}}
No prose before or after. No markdown fence.
</instant_explainer>"""


@dataclass(frozen=True, slots=True)
class ErrorSignature:
    kind: str  # traceback | js_error | py_exception | http_5xx
    text: str
    line: int = 0


def detect_error(text: str) -> ErrorSignature | None:
    if not text:
        return None
    for kind, rx in (("traceback", _TRACEBACK_RE), ("js_error", _JS_ERROR_RE),
                     ("py_exception", _PY_EXC_RE), ("http_5xx", _HTTP_5XX_RE)):
        m = rx.search(text)
        if m:
            return ErrorSignature(kind, m.group(0)[:_MAX_SIGNATURE_CHARS])
    return None


def _static(signature: ErrorSignature) -> dict[str, Any]:
    return {"success": True, "kind": signature.kind,
            "cause": "Error detected; no live explanation available.",
            "fix": "Inspect the traceback and check the referenced line.",
            "guard": "Add an assertion or explicit try/except around the call site.",
            "source": "static"}


async def explain(signature: ErrorSignature, *, route_fn: RouteFn,
                  language: str = "en", tier: str = "free",
                  user: dict[str, Any] | None = None) -> dict[str, Any]:
    """One bounded LLM call -> {cause, fix, guard, source}. Never raises."""
    prompt = _EXPLAIN_PROMPT.format(signature=signature.text)
    try:
        result = await route_fn(workspace="chat", task_type="touch_fix", prompt=prompt,
                                history=[], files=[], max_tokens=512, temp=0.1,
                                tier=tier, user=user, context="")
    except Exception as e:
        logger.debug("explainer_route_failed error=%s", e)
        return _static(signature)
    if not isinstance(result, dict) or not result.get("success"):
        return _static(signature)
    try:
        m = re.search(r"\{[\s\S]*\}", (result.get("text") or "").strip())
        if not m:
            return _static(signature)
        data = json.loads(m.group(0))
        if not isinstance(data, dict):
            return _static(signature)
        return {"success": True, "kind": signature.kind,
                "cause": str(data.get("cause", ""))[:300],
                "fix": str(data.get("fix", ""))[:300],
                "guard": str(data.get("guard", ""))[:200],
                "source": "llm"}
    except Exception:
        return _static(signature)


# ═══════════════════════════════════════════════════════════════════════════
# §6 — Audit (no side effects: never instantiates the pipeline)
# ═══════════════════════════════════════════════════════════════════════════
def pipeline_stats() -> dict[str, int]:
    return dict(_PIPELINE.stats) if _PIPELINE is not None else {}


def audit() -> dict[str, Any]:
    return {"pipeline_stats": pipeline_stats(),
            "pipeline_initialized": _PIPELINE is not None,
            "tiers": list(TIERS.keys()),
            "cognition_level": AXELR_COGNITION_LEVEL,
            "max_rounds": MAX_ROUNDS, "race_width": RACE_WIDTH,
            "deadline_s": PIPELINE_DEADLINE_S,
            "fast_deadline_s": FAST_TIER_DEADLINE_S,
            "pro_deadline_s": PRO_TIER_DEADLINE_S,
            "scheduler_active": _SCHEDULER is not None,
            "scheduler": _SCHEDULER.snapshot() if _SCHEDULER else None,
            "prewarm": prewarm_snapshot()}
