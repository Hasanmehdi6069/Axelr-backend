# axelr_resource.py
"""axelr_resource.py — Memory pressure + graceful degradation ladder.

Kept separate from the pipeline/ring on purpose: this is a cold
monitoring thread; importing it must not tax the audio hot path.

Fixes vs previous version:
  * tracemalloc no longer starts globally in the constructor
    (opt-in via PressureConfig.use_tracemalloc).
  * Callbacks fire outside the lock.
  * A rung whose shed() raises is quarantined, not retried forever
    while shed_count keeps inflating.
  * Stop is prompt (Event wait, not sleep-then-check).
  * Gradient uses least-squares slope, not two noisy endpoints.
"""
from __future__ import annotations

import logging
import threading
import time
import tracemalloc
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Protocol, Tuple

try:
    from .axelr_utils import get_logger  # type: ignore
except Exception:
    def get_logger(name: str) -> logging.Logger:  # type: ignore
        return logging.getLogger(name)

logger = get_logger(__name__)

try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    psutil = None  # type: ignore
    _HAS_PSUTIL = False

__all__ = ["Rung", "GracefulFeatureLadder", "PressureConfig",
           "MemoryPressureMonitor", "TierConsistencyChecker",
           "MemoryGradientMonitor", "ColdStartProfiler"]


class Rung(Protocol):
    name: str
    def shed(self) -> None: ...
    def reinstate(self) -> None: ...


@dataclass
class _Rung:
    name: str
    shed_fn: Callable[[], None]
    reinstate_fn: Callable[[], None]
    active: bool = True

    def shed(self) -> bool:
        if not self.active:
            return False
        try:
            self.shed_fn()
        except Exception:
            logger.exception("degradation_shed_failed rung=%s (quarantined)", self.name)
        self.active = False  # even on failure: never retry-loop this rung
        logger.info("degradation_shed rung=%s", self.name)
        return True

    def reinstate(self) -> bool:
        if self.active:
            return False
        try:
            self.reinstate_fn()
        except Exception:
            logger.exception("degradation_reinstate_failed rung=%s", self.name)
            return False
        self.active = True
        logger.info("degradation_reinstate rung=%s", self.name)
        return True


class GracefulFeatureLadder:
    """Shed order = add order (cheapest to lose first).
    Reinstate = reverse (most valuable shed rung back first)."""

    __slots__ = ("_rungs", "_shed_count", "_lock")

    DEFAULT_ORDER = ["streaming_rerank", "structured_repair",
                     "phonetic_ensemble", "cloud_fallback", "warmup"]

    def __init__(self) -> None:
        self._rungs: List[_Rung] = []
        self._shed_count = 0
        self._lock = threading.Lock()

    def add(self, name: str, shed_fn: Callable[[], None],
            reinstate_fn: Callable[[], None]) -> None:
        with self._lock:
            if any(r.name == name for r in self._rungs):
                raise ValueError(f"duplicate rung: {name}")
            self._rungs.append(_Rung(name, shed_fn, reinstate_fn))

    def shed_one(self) -> bool:
        with self._lock:
            for rung in self._rungs:
                if rung.active and rung.shed():
                    self._shed_count += 1
                    return True
            return False

    def reinstate_one(self) -> bool:
        with self._lock:
            for rung in reversed(self._rungs):
                if not rung.active and rung.reinstate():
                    self._shed_count = max(0, self._shed_count - 1)
                    return True
            return False

    def on_high(self, ratio: float) -> None:
        for _ in range(2):
            if not self.shed_one():
                break

    def on_low(self, ratio: float) -> None:
        self.reinstate_one()

    def state(self) -> dict:
        with self._lock:
            return {"shed_count": self._shed_count,
                    "rungs": [{"name": r.name, "active": r.active}
                              for r in self._rungs]}


@dataclass(frozen=True)
class PressureConfig:
    budget_mb: float
    high_watermark: float = 0.85
    low_watermark: float = 0.65
    sustain_s: float = 30.0
    sample_ms: int = 500
    use_tracemalloc: bool = False

    def __post_init__(self) -> None:
        if self.budget_mb <= 0:
            raise ValueError("budget_mb must be > 0")
        if not 0 < self.low_watermark < self.high_watermark:
            raise ValueError("need 0 < low_watermark < high_watermark")
        if self.sample_ms < 50:
            raise ValueError("sample_ms < 50 wastes CPU")


class MemoryPressureMonitor:
    """Transition-only callbacks: on_high once when crossing up,
    on_low once after sustain_s below the low watermark."""

    __slots__ = ("config", "_proc", "_thread", "_stop", "_lock",
                 "_state", "_low_since", "_on_high", "_on_low", "_last_ratio")

    def __init__(self, config: PressureConfig,
                 on_high: Optional[Callable[[float], None]] = None,
                 on_low: Optional[Callable[[float], None]] = None) -> None:
        self.config = config
        self._proc = psutil.Process() if _HAS_PSUTIL else None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._state = "normal"
        self._low_since = 0.0
        self._on_high = on_high
        self._on_low = on_low
        self._last_ratio = 0.0
        if config.use_tracemalloc and not tracemalloc.is_tracing():
            tracemalloc.start()

    def _sample_ratio(self) -> float:
        rss = 0
        if self._proc is not None:
            try:
                rss = self._proc.memory_info().rss
            except Exception:
                rss = 0
        if rss == 0 and tracemalloc.is_tracing():
            rss, _ = tracemalloc.get_traced_memory()
        return rss / max(1.0, self.config.budget_mb * 1024 * 1024)

    def sample_once(self) -> float:
        ratio = self._sample_ratio()
        self._last_ratio = ratio
        now = time.monotonic()
        callback: Optional[Callable[[float], None]] = None
        with self._lock:
            if self._state == "normal" and ratio >= self.config.high_watermark:
                self._state, self._low_since = "high", 0.0
                callback = self._on_high
            elif self._state == "high":
                if ratio <= self.config.low_watermark:
                    if self._low_since == 0.0:
                        self._low_since = now
                        if self.config.sustain_s <= 0:
                            self._state, callback = "normal", self._on_low
                    elif now - self._low_since >= self.config.sustain_s:
                        self._state, self._low_since = "normal", 0.0
                        callback = self._on_low
                else:
                    self._low_since = 0.0
        if callback is not None:  # outside the lock: no deadlock path
            try:
                callback(ratio)
            except Exception:
                logger.exception("pressure callback failed")
            logger.warning("memory_pressure state=%s ratio=%.2f budget=%.0fmb",
                           self._state, ratio, self.config.budget_mb)
        return ratio

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="axelr-pressure")
        self._thread.start()

    def _run(self) -> None:
        interval = self.config.sample_ms / 1000.0
        while not self._stop.wait(interval):
            self.sample_once()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def last_ratio(self) -> float:
        return self._last_ratio


class TierConsistencyChecker:
    """Config / engine / IPC tier budgets must agree."""

    def __init__(self) -> None:
        self.violations: List[str] = []

    def check(self, config_budgets, engine_budgets, ipc_budgets
              ) -> Tuple[bool, List[str]]:
        issues: List[str] = []
        for tier, cfg in config_budgets.items():
            eng, ipc = engine_budgets.get(tier), ipc_budgets.get(tier)
            if eng is None:
                issues.append(f"{tier}: missing in engine")
                continue
            if ipc is None:
                issues.append(f"{tier}: missing in IPC")
                continue
            for key in ("max_claims", "max_chunk_chars"):
                if key not in cfg:
                    continue
                eng_val = eng.get(key) if isinstance(eng, dict) else getattr(eng, key, None)
                ipc_val = ipc.get(key) if isinstance(ipc, dict) else getattr(ipc, key, None)
                if eng_val is not None and eng_val != cfg[key]:
                    issues.append(f"{tier}.{key}: config={cfg[key]} engine={eng_val}")
                if ipc_val is not None and ipc_val != cfg[key]:
                    issues.append(f"{tier}.{key}: config={cfg[key]} ipc={ipc_val}")
        self.violations = list(issues)  # replace, never accumulate stale
        return (not issues, issues)


class MemoryGradientMonitor:
    """Least-squares RSS slope alarm (MB/min) over a sample window."""

    def __init__(self, threshold_mb_per_min: float = 1.0, sample_count: int = 20):
        self.threshold = threshold_mb_per_min
        self.sample_count = max(3, sample_count)
        self._samples: List[Tuple[float, float]] = []
        self.alarms = 0

    def _slope_mb_per_min(self) -> Optional[float]:
        n = len(self._samples)
        if n < 3:
            return None
        t0 = self._samples[0][0]
        xs = [(t - t0) / 60.0 for t, _ in self._samples]
        ys = [mb for _, mb in self._samples]
        mx, my = sum(xs) / n, sum(ys) / n
        denom = sum((x - mx) ** 2 for x in xs)
        if denom <= 0:
            return None
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom

    def sample(self, rss_mb: float, ts: Optional[float] = None) -> bool:
        self._samples.append((time.monotonic() if ts is None else ts, rss_mb))
        del self._samples[:-self.sample_count]
        if len(self._samples) < self.sample_count:
            return False
        slope = self._slope_mb_per_min()
        if slope is not None and slope > self.threshold:
            self.alarms += 1
            return True
        return False

    def stats(self) -> dict:
        slope = self._slope_mb_per_min()
        return {"samples": len(self._samples), "alarms": self.alarms,
                "gradient_mb_per_min": slope if slope is not None else 0.0}


class ColdStartProfiler:
    """Per-subsystem warmup durations; alarm beyond expected x1.5."""

    def __init__(self, expected_ms: Dict[str, float]):
        self.expected = dict(expected_ms)
        self._start: Dict[str, float] = {}
        self._durations: Dict[str, List[float]] = {}
        self.alarms = 0

    def start(self, subsystem: str) -> None:
        self._start[subsystem] = time.perf_counter()

    def stop(self, subsystem: str) -> Optional[float]:
        if subsystem not in self._start:
            return None
        dur = (time.perf_counter() - self._start.pop(subsystem)) * 1000
        hist = self._durations.setdefault(subsystem, [])
        hist.append(dur)
        del hist[:-64]
        expected = self.expected.get(subsystem, 100.0)
        if dur > expected * 1.5:
            self.alarms += 1
            logger.warning("cold_start_slow subsystem=%s dur=%.1fms expected=%.1fms",
                           subsystem, dur, expected)
        return dur

    def stats(self) -> Dict[str, List[float]]:
        return {k: sorted(v)[-5:] for k, v in self._durations.items()}
