# api/memory_guard.py
"""
AXELR Memory Guard — process RSS watchdog.
===========================================
Trims registered caches and forces GC before the container OOM-kills us.

Thresholds are env-tunable because 350/380/420MB is only right for one
container size. On a bigger host those defaults would GC and destroy
caches constantly; on a 512MB container they are the safety margin.
  AXELR_MEMORY_SOFT_MB / AXELR_MEMORY_AGGRESSIVE_MB / AXELR_MEMORY_HARD_MB
  AXELR_MEMORY_GC_INTERVAL_S

Honest limit: this guard can only free Python objects and ask glibc to
return arenas (malloc_trim). It cannot free model weights, mmap, or
native buffers held by other libraries. RSS may not drop after GC.
"""
from __future__ import annotations

import asyncio
import ctypes
import gc
import logging
import os
import threading
import time
from typing import Callable, List, Optional

logger = logging.getLogger("axelr.memory_guard")

try:
    import psutil
except ImportError:  # fall back to /proc, never kill the app over a watchdog
    psutil = None  # type: ignore


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        logger.warning("memory_guard_bad_env %s, using %s", name, default)
        return default


SOFT_TRIGGER_MB = _env_float("AXELR_MEMORY_SOFT_MB", 350)
AGGRESSIVE_TRIGGER_MB = _env_float("AXELR_MEMORY_AGGRESSIVE_MB", 380)
SAFE_HARD_LIMIT_MB = _env_float("AXELR_MEMORY_HARD_MB", 420)
GC_INTERVAL_S = _env_float("AXELR_MEMORY_GC_INTERVAL_S", 15)
CRITICAL_SLEEP_S = _env_float("AXELR_MEMORY_CRITICAL_RECHECK_S", 2)

if not (0 < SOFT_TRIGGER_MB < AGGRESSIVE_TRIGGER_MB < SAFE_HARD_LIMIT_MB):
    logger.warning("memory_guard_thresholds_invalid soft=%s aggressive=%s hard=%s, "
                   "falling back to 350/380/420",
                   SOFT_TRIGGER_MB, AGGRESSIVE_TRIGGER_MB, SAFE_HARD_LIMIT_MB)
    SOFT_TRIGGER_MB, AGGRESSIVE_TRIGGER_MB, SAFE_HARD_LIMIT_MB = 350.0, 380.0, 420.0


def _malloc_trim() -> None:
    """Ask glibc to return freed arenas to the OS. No-op elsewhere."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


class MemoryGuard:
    _instance: Optional["MemoryGuard"] = None
    _instance_lock = threading.Lock()

    def __new__(cls) -> "MemoryGuard":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        with self._instance_lock:
            if self._initialized:
                return
            self._initialized = True
            self._stop_event = threading.Event()
            self._thread: Optional[threading.Thread] = None
            self._lifecycle_lock = threading.Lock()
            self._trim_callbacks: List[Callable[[], None]] = []
            self._process = psutil.Process(os.getpid()) if psutil else None
            self._last_gc_time = 0.0
            self._last_rss_mb = 0.0
            self._passes = 0
            self._trims = 0

    # ------------------------------------------------------------ callbacks
    def register_trim_callback(self, callback: Callable[[], None]) -> None:
        if callback not in self._trim_callbacks:  # reloads must not stack dupes
            self._trim_callbacks.append(callback)

    def unregister_trim_callback(self, callback: Callable[[], None]) -> None:
        if callback in self._trim_callbacks:
            self._trim_callbacks.remove(callback)

    def trim_all_caches(self) -> None:
        self._trims += 1
        for callback in list(self._trim_callbacks):  # copy: registration may race
            try:
                callback()
            except Exception:
                logger.exception("memory_guard_trim_callback_failed %r", callback)

    # ------------------------------------------------------------ measuring
    def get_rss_mb(self) -> float:
        try:
            if self._process is not None:
                rss = self._process.memory_info().rss / (1024 * 1024)
            else:
                with open("/proc/self/status", encoding="utf-8") as fh:
                    rss = next(int(line.split()[1]) / 1024 for line in fh
                               if line.startswith("VmRSS:"))
            self._last_rss_mb = rss
            return rss
        except Exception:
            logger.debug("memory_guard_rss_failed", exc_info=True)
            return self._last_rss_mb  # last known, not a fake 0 = "all fine"

    def force_full_gc(self) -> float:
        before = self.get_rss_mb()
        gc.collect()  # one full collect; collect(2)+collect(1)+collect(0) was 3x cost
        _malloc_trim()
        self._last_gc_time = time.time()
        return max(0.0, before - self.get_rss_mb())

    def run_memory_pass(self) -> float:
        rss = self.get_rss_mb()
        if rss < SOFT_TRIGGER_MB:
            return rss
        self._passes += 1
        if rss >= AGGRESSIVE_TRIGGER_MB:
            self.trim_all_caches()  # free references first, then collect
        freed = self.force_full_gc()
        after = self.get_rss_mb()
        level = logger.error if after >= SAFE_HARD_LIMIT_MB else logger.warning
        level("memory_guard_pass rss_before=%.0fMB rss_after=%.0fMB freed=%.0fMB hard=%.0fMB",
              rss, after, freed, SAFE_HARD_LIMIT_MB)
        return after

    def status(self) -> dict:
        return {
            "rss_mb": round(self.get_rss_mb(), 1),
            "soft_mb": SOFT_TRIGGER_MB,
            "aggressive_mb": AGGRESSIVE_TRIGGER_MB,
            "hard_mb": SAFE_HARD_LIMIT_MB,
            "running": self._thread is not None and self._thread.is_alive(),
            "trim_callbacks": len(self._trim_callbacks),
            "passes": self._passes,
            "trims": self._trims,
            "last_gc_time": self._last_gc_time,
        }

    # ------------------------------------------------------------ lifecycle
    def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = GC_INTERVAL_S
            try:
                if self.run_memory_pass() >= SAFE_HARD_LIMIT_MB:
                    interval = CRITICAL_SLEEP_S  # recheck sooner, not sleep longer
            except Exception:
                logger.exception("memory_guard_pass_failed")
            self._stop_event.wait(interval)

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._monitor_loop, daemon=True, name="memory-guard")
            self._thread.start()
            logger.info("memory_guard_started soft=%.0f aggressive=%.0f hard=%.0f",
                        SOFT_TRIGGER_MB, AGGRESSIVE_TRIGGER_MB, SAFE_HARD_LIMIT_MB)

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_event.set()
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)  # Event.wait wakes instantly; no 15s zombie

    @property
    def _running(self) -> bool:  # backward compat for anything reading it
        return self._thread is not None and self._thread.is_alive()


def get_memory_guard() -> MemoryGuard:
    return MemoryGuard()


async def background_memory_guard() -> None:
    """Run the guard from an asyncio lifespan. Cancelling this task stops
    the guard only if this call started it."""
    guard = get_memory_guard()
    started_here = not guard._running
    guard.start()
    try:
        while True:
            await asyncio.sleep(GC_INTERVAL_S)
    finally:
        if started_here:
            guard.stop()


__all__ = [
    "AGGRESSIVE_TRIGGER_MB", "CRITICAL_SLEEP_S", "GC_INTERVAL_S",
    "SAFE_HARD_LIMIT_MB", "SOFT_TRIGGER_MB", "MemoryGuard",
    "background_memory_guard", "get_memory_guard",
]
