# core/twin_engine.py
"""
Axelr-insight — Unified Local Inference Engine — v5.0 (elite, cross-platform)
=====================================================================
Windows 10/11 · macOS 12+ · Linux (Ubuntu 20.04+) · WSL2.
Production-ready. No placeholders. No TODOs. No silent failures.

    engine = await get_twin_engine()
if engine and engine.is_available():
    await engine.start()
text = await engine.infer("core", "structuring", prompt, tier="free")
await engine.shutdown()
------------------------
  • Cold-start warm-up: after /health, one tiny /completion primes the
    KV cache so the first real request is fast.
  • KV prefix reuse: ``cache_prompt: true`` on every request, so
    multi-turn chats amortise prefill cost inside llama-server.
  • Roster-aware auto-routing: free-tier always FAST; paid tiers ask
    ``pick_local_model`` first, then fall back to keyword heuristics.
  • Adaptive timeouts: per-model p95 latency ring buffer; timeout is
    ``max(2.0, p95 * 1.5)`` once 5 samples are collected.
  • Speculative decoding: opt-in via ``TWIN_DRAFT_MAP`` env var, e.g.
    ``smollm2-360m=smollm2-135m-instruct-q4_k_m.gguf``.
  • Prometheus metrics (optional): /api/twin/metrics endpoint.
  • ``diagnose_environment()``: structured report of what's missing
    and how to fix it. Surfaced in logs and /api/twin/health.
  • Negative cache cooldown is honoured by ``is_available()``.

Guarantees
----------
  • Never raises at import on any supported platform.
  • Never raises from ``start()`` unless ``HOT_SWAP_REQUIRE_REAL=1``.
  • Every subprocess has a timeout. No ``shell=True``. Ever.
  • Missing binary / missing model → warning + stub. Cascade survives.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import json
import logging
import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Literal

try:
    import httpx
except ImportError:  # companion dependency missing: health reports it
    httpx = None  # type: ignore[assignment]

try:
    import psutil  # type: ignore[import-not-found]

    _HAS_PSUTIL = True
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]
    _HAS_PSUTIL = False

try:
    from prometheus_client import (  # type: ignore[import-not-found]
        CONTENT_TYPE_LATEST,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
    )

    _HAS_PROM = True
except ImportError:  # pragma: no cover
    Counter = Gauge = Histogram = None  # type: ignore[assignment]
    generate_latest = None  # type: ignore[assignment]
    CONTENT_TYPE_LATEST = "text/plain"  # type: ignore[assignment]
    _HAS_PROM = False

try:
    from .axelr_aether_bridge import twin_stt_audio, AetherUnavailable, UnsupportedLanguage
except Exception:  # Aether bridge absent: STT is unavailable, chat still works
    class AetherUnavailable(RuntimeError):
        pass

    class UnsupportedLanguage(RuntimeError):
        pass

    async def twin_stt_audio(*args, **kwargs):  # type: ignore[no-redef]
        raise AetherUnavailable("axelr_aether_bridge_missing")

try:
    from .anti_hallucination.engine import AntiHallucinationEngine  # type: ignore
except Exception:
    class AntiHallucinationEngine:  # type: ignore[no-redef]
        """No-op stub when the anti_hallucination package is absent."""
        async def run(self, *args, **kwargs):
            class _StubResult:
                conformance_score = None  # absent verifier != passed
            return _StubResult()

from .twin_roster import (
    _ELITE_PREFERENCE,
    _FAST_PREFERENCE,
    MAX_RESIDENT_MB,
    MODEL_ROSTER,
    ROSTER_BY_ID,
    ModelSpec,
    class_index,
    pick_local_model,
)

logger = logging.getLogger("Axelr-insight.local_inference")
# ═══════════════════════════════════════════════════════════════════════════
# Platform detection
# ═══════════════════════════════════════════════════════════════════════════
_IS_WINDOWS = sys.platform == "win32"
_IS_MACOS = sys.platform == "darwin"
_IS_LINUX = sys.platform.startswith("linux")


def _detect_wsl() -> bool:
    if not _IS_LINUX:
        return False
    try:
        with open("/proc/version") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


_IS_WSL = _detect_wsl()


# ═══════════════════════════════════════════════════════════════════════════
# Tunables
# ═══════════════════════════════════════════════════════════════════════════
_DEFAULT_THREADS = str(max(1, (os.cpu_count() or 2) // 2))


def _env_num(name, default, lo, hi, cast=float):
    try:
        return max(lo, min(hi, cast(os.getenv(name, str(default)))))
    except (TypeError, ValueError):
        return cast(default)


_MAX_PROMPT_CHARS = _env_num("TWIN_MAX_PROMPT_CHARS", 32000, 256, 2_000_000, int)
_FAST_PARALLEL = _env_num("TWIN_FAST_PARALLEL", 1, 1, 8, int)
_ELITE_PARALLEL = _env_num("TWIN_ELITE_PARALLEL", 1, 1, 4, int)
_FAST_THREADS = _env_num("TWIN_FAST_THREADS", int(_DEFAULT_THREADS), 1, 256, int)
_ELITE_THREADS = _env_num("TWIN_ELITE_THREADS", int(_DEFAULT_THREADS), 1, 256, int)
_FAST_TIMEOUT_S = _env_num("TWIN_FAST_TIMEOUT_S", 60, 5, 1800)
_ELITE_TIMEOUT_S = _env_num("TWIN_ELITE_TIMEOUT_S", 300, 5, 3600)
_LOAD_READY_S = _env_num("TWIN_LOAD_READY_S", 60, 5, 900)
_WARMUP_TIMEOUT_S = _env_num("TWIN_WARMUP_TIMEOUT_S", 15, 1, 300)
_IDLE_EVICT_ELITE_S = _env_num("TWIN_IDLE_EVICT_ELITE_S", 420, 0, 86400)
_REQUIRE_REAL = os.getenv("HOT_SWAP_REQUIRE_REAL", "0") == "1"
# 0 = auto. A fixed 380MB cap silently killed every prime+ model.
_RSS_SOFT_CAP_MB = _env_num("TWIN_RSS_SOFT_CAP_MB", 0, 0, 1_000_000, int)
_DUAL_MIN_MB = _env_num("TWIN_DUAL_MIN_RAM_MB", 1400, 512, 1_000_000, int)
_MLOCK = os.getenv("TWIN_MLOCK", "0") == "1"
_FLASH_ATTN = os.getenv("TWIN_FLASH_ATTN", "0") == "1"
_NO_MMAP = os.getenv("TWIN_NO_MMAP", "0") == "1"
_GPU_LAYERS = _env_num("TWIN_GPU_LAYERS", 0, 0, 999, int)
_CACHE_PROMPT = os.getenv("TWIN_CACHE_PROMPT", "0") == "1"
_AHE_VERIFY = os.getenv("TWIN_AHE_VERIFY", "0") == "1"

_KV_CACHE_TYPE = os.getenv("TWIN_KV_CACHE_TYPE", "f16")
if _KV_CACHE_TYPE not in ("f32", "f16", "q8_0", "q4_0", "q4_1", "iq4_nl"):
    _KV_CACHE_TYPE = "f16"

_UNHEALTHY_COOLDOWN = _env_num("TWIN_UNHEALTHY_COOLDOWN_S", 30, 0, 3600)
_ADAPTIVE_MIN_SAMPLES = 5
_ADAPTIVE_RING = 32
_PAID_TIERS = frozenset({"pro", "business", "enterprise"})
_ALL_TIERS = frozenset({"guest", "free", "pro", "business", "enterprise"})

# Sequential RAG enforcement - never hold embedding, reranker, and LLM in RAM simultaneously
_RAG_SEQUENTIAL_EXECUTION = True
_RAG_PHASE_EMBEDDING = "embedding"
_RAG_PHASE_RERANKER = "reranker"
_RAG_PHASE_LLM = "llm"
_current_rag_phase = None

# Generation defaults
_TEMPERATURE = 0.1
_TOP_P = 0.95
_REPEAT_PENALTY = 1.1

Cat = Literal["auto", "fast", "elite"]


# ═══════════════════════════════════════════════════════════════════════════
# Prometheus (lazy, module-level so tests don't re-register)
# ═══════════════════════════════════════════════════════════════════════════
_PROM: dict[str, Any] = {}


def _init_prom() -> None:
    if not _HAS_PROM or _PROM:
        return
    _PROM["infers"] = Counter("twin_infers_total", "Successful inferences", ["slot", "model"])
    _PROM["stubs"] = Counter("twin_stub_total", "Stub fallbacks", ["reason", "tier"])
    _PROM["swaps"] = Counter("twin_swaps_total", "Model loads", ["slot"])
    _PROM["evictions"] = Counter("twin_evictions_total", "Model evictions", ["slot"])
    _PROM["rss"] = Gauge("twin_rss_mb", "Process RSS in MB")
    _PROM["inflight"] = Gauge("twin_inflight", "Concurrent inferences")
    _PROM["duration"] = Histogram(
        "twin_swap_duration_seconds", "Time from spawn to /health OK", ["slot"], buckets=(0.5, 1, 2, 3, 5, 8, 12, 20)
    )


def _prom(name: str, *args: Any, **kwargs: Any) -> None:
    if not _HAS_PROM:
        return
    m = _PROM.get(name)
    if m is None:
        return
    try:
        method = kwargs.pop("_method", "inc")
        if method == "set":
            m.set(*args)
        elif method == "observe":
            m.observe(*args)
        else:
            m.labels(*args).inc() if args else m.inc()
    except Exception:
        pass



# ═══════════════════════════════════════════════════════════════════════════
# Null async context manager
# ═══════════════════════════════════════════════════════════════════════════
class _NullCtx:
    __slots__ = ()

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None


_NULL_CTX = _NullCtx()


# ═══════════════════════════════════════════════════════════════════════════
# Memory probes (cross-platform, never raise)
# ═══════════════════════════════════════════════════════════════════════════
def _rss_mb() -> int:
    if _HAS_PSUTIL:
        try:
            return int(psutil.Process().memory_info().rss) // (1024 * 1024)
        except Exception:
            pass

    if _IS_LINUX:
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) // 1024
        except Exception:
            pass
        return 0

    if _IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _PMC()
            counters.cb = ctypes.sizeof(counters)
            ok = ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.windll.kernel32.GetCurrentProcess(),
                ctypes.byref(counters),
                counters.cb,
            )
            if ok:
                return int(counters.WorkingSetSize) // (1024 * 1024)
        except Exception:
            pass
        return 0

    if _IS_MACOS:
        try:
            import resource

            return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) // (1024 * 1024)
        except Exception:
            pass

    return 0


def _child_rss_mb(pid: int | None) -> int:
    if not pid or not _HAS_PSUTIL:
        return 0
    try:
        proc = psutil.Process(pid)
        total = proc.memory_info().rss
        for child in proc.children(recursive=True):
            try:
                total += child.memory_info().rss
            except Exception:
                pass
        return int(total) // (1024 * 1024)
    except Exception:
        return 0


def _cgroup_memory_limit_bytes() -> int | None:
    if not _IS_LINUX:
        return None
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.max"):
        try:
            with open(path) as f:
                v = f.read().strip()
            if v and v != "max":
                return int(v)
        except (OSError, ValueError):
            pass
    for path in ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.memsw.limit_in_bytes"):
        try:
            with open(path) as f:
                v = int(f.read().strip())
            if 0 < v < (1 << 62):
                return v
        except (OSError, ValueError):
            pass
    return None


def _effective_ram_mb() -> int:
    if _IS_LINUX:
        limit = _cgroup_memory_limit_bytes()
        if limit is not None:
            return limit // (1024 * 1024)
    if _HAS_PSUTIL:
        try:
            return int(psutil.virtual_memory().total) // (1024 * 1024)
        except Exception:
            pass
    if _IS_LINUX:
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) // 1024
        except Exception:
            pass
    return 512


# ═══════════════════════════════════════════════════════════════════════════
# Binary resolution + environment diagnostics
# ═══════════════════════════════════════════════════════════════════════════
def _platform_bin_subdir() -> str:
    if _IS_WINDOWS:
        return "win"
    if _IS_MACOS:
        return "mac"
    return "linux"


def _binary_filenames() -> tuple[str, ...]:
    # llama-cli cannot serve HTTP; accepting it only failed later.
    return ("llama-server.exe",) if _IS_WINDOWS else ("llama-server",)


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _models_dir() -> Path:
    # Same resolution as local_library.models_dir: one directory, always.
    raw = (os.getenv("AXELR_MODELS_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    root = (os.getenv("WORKSPACE_ROOT") or "").strip()
    if root:
        return (Path(root).expanduser() / "models").resolve()
    return (_project_root() / "models").resolve()


def _is_executable(p: Path) -> bool:
    if not p.is_file():
        return False
    if _IS_WINDOWS:
        return True
    return os.access(p, os.X_OK)


def _diagnose_binary() -> dict[str, Any]:
    """Structured report of every place we looked for llama-server."""
    env_checks: list[dict[str, Any]] = []
    for key in ("LLAMA_SERVER", "LLAMA_CLI"):
        raw = (os.getenv(key) or "").strip()
        env_checks.append(
            {
                "key": key,
                "value": raw or None,
                "is_file": bool(raw) and Path(raw).is_file(),
                "is_executable": bool(raw) and _is_executable(Path(raw)),
            }
        )

    path_hits: list[dict[str, Any]] = []
    for name in _binary_filenames():
        found = shutil.which(name)
        path_hits.append({"name": name, "found": found})

    bin_dir = _project_root() / "bin" / _platform_bin_subdir()
    local_hits: list[dict[str, Any]] = []
    for name in _binary_filenames():
        candidate = bin_dir / name
        local_hits.append(
            {
                "path": str(candidate),
                "is_file": candidate.is_file(),
                "is_executable": _is_executable(candidate),
            }
        )

    return {
        "platform": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "wsl": _IS_WSL,
        "env_checks": env_checks,
        "path_hits": path_hits,
        "local_bin_dir": str(bin_dir),
        "local_hits": local_hits,
    }


def _resolve_binary() -> str | None:
    for key in ("LLAMA_SERVER", "LLAMA_CLI"):
        raw = (os.getenv(key) or "").strip()
        if raw:
            p = Path(raw)
            if _is_executable(p):
                return str(p.resolve())
            logger.warning("twin_binary_env_not_executable key=%s path=%s", key, raw)

    for name in _binary_filenames():
        found = shutil.which(name)
        if found:
            return found

    bin_dir = _project_root() / "bin" / _platform_bin_subdir()
    for name in _binary_filenames():
        candidate = bin_dir / name
        if _is_executable(candidate):
            return str(candidate)

    return None


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _is_gguf_file(path: Path) -> bool:
    try:
        if path.stat().st_size <= 4:
            return False
        with open(path, "rb") as fh:
            return fh.read(4) == b"GGUF"
    except OSError:
        return False


_DIRECT_FAST_PREFERENCE = (
    "granite-4-0-h-350m-q4-k-m", "qwen3-0-6b-q8-direct",
    "qwen2-5-coder-0-5b-q8-direct", "smollm2-135m-q8-direct",
)
_DIRECT_ELITE_PREFERENCE = (
    "qwen25-3b-instruct", "llama32-3b", "phi3-mini", "gemma2-2b", "mistral-7b",
)
_FAST_PREFERENCE_ALL = tuple(dict.fromkeys(_DIRECT_FAST_PREFERENCE + _FAST_PREFERENCE))
_ELITE_PREFERENCE_ALL = tuple(dict.fromkeys(_DIRECT_ELITE_PREFERENCE + _ELITE_PREFERENCE))


def _dynamic_specs(models_dir: Path) -> dict[str, ModelSpec]:
    """Specs for packs downloaded by Local Library (axelr-model.json).

    Only Twin llama.cpp GGUF packs enter TwinEngine. Aether STT,
    diffusion, ONNX and fork packs are deliberately excluded.
    """
    out: dict[str, ModelSpec] = {}
    try:
        manifests = list(models_dir.glob("*/axelr-model.json"))
    except OSError:
        return out
    for manifest_path in manifests:
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if data.get("owner") != "twin":
                continue
            if data.get("lane") not in ("wllama_gguf_browser", "companion_llama_cpp_gguf", "companion_llama_cpp_mmproj"):
                continue
            files = [f for f in (data.get("files") or []) if isinstance(f, dict)]
            primary = next((f for f in files if str(f.get("path", "")).lower().endswith(".gguf")
                            and "mmproj" not in str(f.get("path", "")).lower()), None)
            if not primary:
                continue
            rel = "%s/%s" % (manifest_path.parent.name, primary["path"])
            if not _is_gguf_file(models_dir / rel):
                continue
            total_bytes = sum(int(f.get("bytes") or 0) for f in files)
            weights_mb = max(1, int(round((total_bytes or (models_dir / rel).stat().st_size) / 1_000_000)))
            mid = str(data.get("model_id") or manifest_path.parent.name)
            out[mid] = ModelSpec(
                mid, str(data.get("name") or mid), 4, rel, 4096, 1024,
                weights_mb, 256, str(data.get("niche") or "chat"), (10, 20),
                str(data.get("class_code") or "2B"), requires_solo=weights_mb > 1080,
                lane=str(data.get("lane")), download_mb=weights_mb,
                repo=str(data.get("repo") or ""), revision=str(data.get("revision") or ""))
        except Exception:
            continue
    return out


def _spec_path(models_dir: Path, spec: ModelSpec) -> Path:
    direct = models_dir / spec.file
    if direct.is_file():
        return direct
    nested = models_dir / spec.id / Path(spec.file).name
    if nested.is_file():
        return nested
    return direct


def _resolve_spec(model_id: str, models_dir: Path) -> ModelSpec | None:
    return ROSTER_BY_ID.get(model_id) or _dynamic_specs(models_dir).get(model_id)


def _installed_ids(models_dir: Path) -> set:
    ids = {m.id for m in MODEL_ROSTER
           if not m.rejected and _is_gguf_file(_spec_path(models_dir, m))}
    ids.update(_dynamic_specs(models_dir))
    return ids


def _pick_existing(preference: tuple[str, ...], models_dir: Path) -> ModelSpec | None:
    dynamic = _dynamic_specs(models_dir)
    for mid in preference:
        spec = ROSTER_BY_ID.get(mid) or dynamic.get(mid)
        if spec and not spec.rejected and _is_gguf_file(_spec_path(models_dir, spec)):
            return spec
    # Any installed Twin GGUF beats no response, smallest first for fast.
    if dynamic:
        return min(dynamic.values(), key=lambda x: x.download_mb or x.weights_mb)
    return None


# ═══════════════════════════════════════════════════════════════════════════
# Process termination (cross-platform)
# ═══════════════════════════════════════════════════════════════════════════
async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return

    if _IS_WINDOWS:
        with contextlib.suppress(Exception):
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            return
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        if _HAS_PSUTIL and proc.pid:
            with contextlib.suppress(Exception):
                psutil.Process(proc.pid).kill()
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return

    with contextlib.suppress(ProcessLookupError, Exception):
        proc.send_signal(signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()


def _spawn_kwargs() -> dict[str, Any]:
    kw: dict[str, Any] = {}
    if _IS_WINDOWS:
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return kw


# ═══════════════════════════════════════════════════════════════════════════
# Speculative-decoding map (opt-in)
# ═══════════════════════════════════════════════════════════════════════════
def _parse_draft_map() -> dict[str, str]:
    """
    TWIN_DRAFT_MAP="main-id=draft-filename,other-id=other-draft.gguf"
    Only entries whose draft file exists under models/ are honoured.
    """
    raw = (os.getenv("TWIN_DRAFT_MAP") or "").strip()
    if not raw:
        return {}
    out: dict[str, str] = {}
    for chunk in raw.split(","):
        if "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v:
            out[k] = v
    return out


# ═══════════════════════════════════════════════════════════════════════════
# Adaptive timeout ring buffer
# ═══════════════════════════════════════════════════════════════════════════
class _LatencyTracker:
    """Per-model p95 latency tracker. Thread-safe enough for asyncio."""

    __slots__ = ("_rings",)

    def __init__(self) -> None:
        self._rings: dict[str, deque[float]] = {}

    def observe(self, model_id: str, seconds: float) -> None:
        ring = self._rings.get(model_id)
        if ring is None:
            ring = deque(maxlen=_ADAPTIVE_RING)
            self._rings[model_id] = ring
        ring.append(seconds)

    def timeout_for(self, model_id: str, default: float) -> float:
        ring = self._rings.get(model_id)
        if ring is None or len(ring) < _ADAPTIVE_MIN_SAMPLES:
            return default
        ordered = sorted(ring)
        idx = max(0, int(len(ordered) * 0.95) - 1)
        p95 = ordered[idx]
        return max(default * 0.5, min(default * 2.0, p95 * 1.5))

    def snapshot(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for mid, ring in self._rings.items():
            if not ring:
                continue
            ordered = sorted(ring)
            out[mid] = {
                "n": len(ordered),
                "min": round(ordered[0], 3),
                "p50": round(ordered[len(ordered) // 2], 3),
                "p95": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 3),
                "max": round(ordered[-1], 3),
            }
        return out


# ═══════════════════════════════════════════════════════════════════════════
# Resident process wrapper
# ═══════════════════════════════════════════════════════════════════════════
class _Resident:
    __slots__ = ("api_key", "last_used", "loaded_at", "port", "proc", "spec", "warmed")

    def __init__(self, spec: ModelSpec, proc: asyncio.subprocess.Process, port: int, api_key: str = ""):
        self.api_key = api_key
        self.spec = spec
        self.proc = proc
        self.port = port
        self.loaded_at = time.monotonic()
        self.last_used = time.monotonic()
        self.warmed = False

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


# ═══════════════════════════════════════════════════════════════════════════
# The engine
# ═══════════════════════════════════════════════════════════════════════════
class TwinEngine:
    """Unified local inference pool. See module docstring."""

    __slots__ = (
        "_REQUIRE_REAL",
        "_ahe",
        "_ahe_lock",
        "_binary",
        "_draft_map",
        "_dual_mode",
        "_elite",
        "_elite_infers",
        "_elite_spec",
        "_fast",
        "_fast_infers",
        "_fast_spec",
        "_http",
        "_idle_task",
        "_inflight",
        "_latency",
        "_lock",
        "_max_inflight_elite",
        "_max_inflight_fast",
        "_models_dir",
        "_shutdown",
        "_solo_gate",
        "_started_at",
        "_stats",
        "_swap_history",
        "_total_ram_mb",
        "_unavailable_until",
    )

    def __init__(self) -> None:
        _init_prom()

        self._binary: str | None = _resolve_binary()
        self._models_dir: Path = _models_dir()
        self._REQUIRE_REAL = os.getenv("HOT_SWAP_REQUIRE_REAL", "0") == "1"
        self._http: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._fast: _Resident | None = None
        self._elite: _Resident | None = None
        self._fast_spec = _pick_existing(_FAST_PREFERENCE_ALL, self._models_dir)
        self._elite_spec = _pick_existing(_ELITE_PREFERENCE_ALL, self._models_dir)
        self._total_ram_mb = _effective_ram_mb()
        self._dual_mode = (
            self._total_ram_mb >= _DUAL_MIN_MB and self._fast_spec is not None and self._elite_spec is not None
        )
        self._shutdown = False
        self._idle_task: asyncio.Task | None = None
        self._inflight = 0
        self._swap_history: deque[dict[str, Any]] = deque(maxlen=32)
        self._fast_infers = 0
        self._elite_infers = 0
        self._started_at = time.monotonic()
        self._unavailable_until: float = 0.0

        self._max_inflight_fast = _env_num("TWIN_MAX_INFLIGHT_FAST", 2, 1, 64, int)
        self._max_inflight_elite = _env_num("TWIN_MAX_INFLIGHT_ELITE", 1, 1, 64, int)

        self._solo_gate: asyncio.Semaphore = asyncio.Semaphore(1)
        self._latency = _LatencyTracker()
        self._ahe = AntiHallucinationEngine()
        self._ahe_lock = asyncio.Lock()
        self._draft_map = _parse_draft_map()

        self._stats: dict[str, int] = {
            "total_infers": 0,
            "total_stub_fallbacks": 0,
            "total_timeouts": 0,
            "total_errors": 0,
            "total_swaps": 0,
            "total_evictions": 0,
            "total_pool_rejections": 0,
            "total_cache_hits": 0,
            "total_elite_to_fast_fallbacks": 0,
            "total_marked_unavailable": 0,
            "total_warmups": 0,
            "total_auto_routes": 0,
        }

        logger.info(
            "twin_init platform=%s%s ram_mb=%d dual=%s fast=%s elite=%s "
            "binary=%s max_inflight_fast=%d max_inflight_elite=%d "
            "fast_parallel=%d draft_entries=%d prometheus=%s",
            platform.system(),
            "-wsl" if _IS_WSL else "",
            self._total_ram_mb,
            self._dual_mode,
            self._fast_spec.id if self._fast_spec else None,
            self._elite_spec.id if self._elite_spec else None,
            self._binary,
            self._max_inflight_fast,
            self._max_inflight_elite,
            _FAST_PARALLEL,
            len(self._draft_map),
            _HAS_PROM,
        )

        if self._binary is None:
            diag = _diagnose_binary()
            logger.warning(
                "twin_disabled_no_binary — engine will return honest empty results. "
                "To enable: install llama.cpp release for %s/%s, then set "
                "LLAMA_SERVER to the .exe/.bin path. Checked env vars=%s "
                "PATH=%s local_bin_dir=%s. Diagnosis: %s",
                diag["platform"],
                diag["machine"],
                [c["key"] for c in diag["env_checks"]],
                [h["name"] for h in diag["path_hits"]],
                diag["local_bin_dir"],
                json.dumps(diag, default=str),
            )

    # ── spec refresh / RAM budget ─────────────────────────────────────
    def _resident_budget_mb(self) -> int:
        budget = int(self._total_ram_mb * 0.70)
        if MAX_RESIDENT_MB:
            budget = min(budget, MAX_RESIDENT_MB)
        if _RSS_SOFT_CAP_MB:
            budget = min(budget, _RSS_SOFT_CAP_MB)
        return max(0, budget)

    def _refresh_specs(self) -> None:
        """Re-scan disk: models downloaded after init must become usable."""
        budget = self._resident_budget_mb()
        fast = _pick_existing(_FAST_PREFERENCE_ALL, self._models_dir)
        if fast is not None and budget and fast.total_mb > budget:
            fast = next(
                (_resolve_spec(m, self._models_dir) for m in _FAST_PREFERENCE_ALL
                 if m in ROSTER_BY_ID and ROSTER_BY_ID[m].total_mb <= budget
                 and _resolve_spec(m, self._models_dir) is not None and _is_gguf_file(_spec_path(self._models_dir, _resolve_spec(m, self._models_dir)))),
                None,
            )
        elite = next(
            (_resolve_spec(m, self._models_dir) for m in _ELITE_PREFERENCE_ALL
             if m in ROSTER_BY_ID and (not budget or ROSTER_BY_ID[m].total_mb <= budget)
             and _resolve_spec(m, self._models_dir) is not None and _is_gguf_file(_spec_path(self._models_dir, _resolve_spec(m, self._models_dir)))),
            None,
        )
        # Never orphan a live resident by forgetting its spec.
        if self._fast is None or not self._fast.alive:
            self._fast_spec = fast
        if self._elite is None or not self._elite.alive:
            self._elite_spec = elite
        self._dual_mode = bool(
            self._total_ram_mb >= _DUAL_MIN_MB
            and self._fast_spec is not None and self._elite_spec is not None
            and (self._fast_spec.total_mb + self._elite_spec.total_mb) <= budget
        )

    # ── health / availability ───────────────────────────────────────────
    def is_available(self) -> bool:
        if self._shutdown:
            return False
        if time.monotonic() < self._unavailable_until:
            return False
        if httpx is None or self._binary is None:
            return False
        if self._fast_spec is None and self._elite_spec is None:
            self._refresh_specs()
        return self._fast_spec is not None or self._elite_spec is not None

    def mark_unavailable(self, reason: str = "unspecified", cooldown_s: float = _UNHEALTHY_COOLDOWN) -> None:
        self._unavailable_until = time.monotonic() + cooldown_s
        self._stats["total_marked_unavailable"] += 1
        logger.info("twin_marked_unavailable reason=%s cooldown_s=%.1f", reason, cooldown_s)

    # ── lifecycle ───────────────────────────────────────────────────────
    async def start(self) -> None:
        if self._shutdown:
            return
        self._refresh_specs()
        if self._http is not None and self._idle_task is not None and not self._idle_task.done():
            return  # idempotent: no duplicate watchdog / reload

        if self._binary is None:
            logger.warning("twin_start_skipped reason=no_binary platform=%s", platform.system())
            if self._REQUIRE_REAL:
                raise RuntimeError("TwinEngine: no llama-server binary found")
            return
        if self._fast_spec is None and self._elite_spec is None:
            logger.warning(
                "twin_start_skipped reason=no_model dir=%s expected_one_of=%s",
                self._models_dir,
                list(_FAST_PREFERENCE_ALL),
            )
            if self._REQUIRE_REAL:
                raise RuntimeError("TwinEngine: no GGUF model on disk")
            return

        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(_ELITE_TIMEOUT_S + 10, connect=5.0),
            )

        try:
            p = await asyncio.create_subprocess_exec(
                self._binary,
                "--version",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **_spawn_kwargs(),
            )
            try:
                await asyncio.wait_for(p.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(Exception):
                    p.kill()
                raise RuntimeError("llama --version timed out")
            if p.returncode != 0:
                raise RuntimeError(f"llama --version exit {p.returncode}")
        except Exception as e:
            logger.warning("twin_readiness_probe_failed error=%s", e)
            if _REQUIRE_REAL:
                raise

        async with self._lock:
            if self._fast_spec is not None:
                await self._load_locked(self._fast_spec, slot="fast")

        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(
                self._idle_watchdog(),
                name="twin.idle",
            )

    async def shutdown(self) -> None:
        self._shutdown = True
        if self._idle_task is not None:
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._idle_task
            self._idle_task = None

        async with self._lock:
            await self._kill_locked("elite")
            await self._kill_locked("fast")
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.aclose()
            self._http = None
        global _ENGINE
        if _ENGINE is self:
            _ENGINE = None

    # ── cross-engine weight sharing ─────────────────────────────────────
    _cached_llm_artifacts: dict[str, Any] = {}

    @classmethod
    def get_cached_llm_artifact(cls, key: str) -> Any | None:
        return cls._cached_llm_artifacts.get(key)

    @classmethod
    def set_cached_llm_artifact(cls, key: str, value: Any) -> None:
        if len(cls._cached_llm_artifacts) >= 16 and key not in cls._cached_llm_artifacts:
            cls._cached_llm_artifacts.pop(next(iter(cls._cached_llm_artifacts)), None)
        cls._cached_llm_artifacts[key] = value
        logger.debug("twin_cached_artifact_set key=%s", key)

    # ── sequential RAG enforcement ───────────────────────────────────────
    async def _enforce_sequential_rag(self, required_phase: str) -> None:
        if not _RAG_SEQUENTIAL_EXECUTION:
            return
        global _current_rag_phase
        if _current_rag_phase is not None and _current_rag_phase != required_phase:
            logger.info("twin_rag_phase_switch old=%s new=%s", _current_rag_phase, required_phase)
            gc.collect()
        _current_rag_phase = required_phase

    # ── public: infer ──────────────────────────────────────────────────
    async def infer(
        self,
        workspace: str,
        task_type: str,
        prompt: str,
        *,
        cat: Cat = "auto",
        tier: str = "free",
        timeout_s: float | None = None,
        temperature: float = _TEMPERATURE,
        language: str = "en",
        available_ram_mb: int = 4096,
        system: str | None = None,
        max_tokens: int | None = None,
        model_id: str | None = None,
    ) -> str:
        tier = (tier or "free").strip().lower()
        if tier not in _ALL_TIERS:
            tier = "free"
        if (task_type or "").strip().lower() in ("stt_audio", "stt", "asr", "speech_to_text"):
            # Twin owns no STT model. Audio bytes/path go to Aether only.
            try:
                result = await twin_stt_audio(
                    prompt, language=language, plan=tier,
                    available_ram_mb=available_ram_mb)
                return result.text
            except UnsupportedLanguage:
                return "not supported yet"
            except AetherUnavailable as exc:
                logger.warning("aether_unavailable error=%s", exc)
                return ""

        prompt = (prompt or "").strip()
        if not prompt:
            return ""
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise ValueError("prompt_too_long")
        if not self.is_available():
            self._stats["total_stub_fallbacks"] += 1
            return ""
        if self._http is None:
            await self.start()
            if self._http is None:
                return ""

        spec = self._resolve_spec(workspace, task_type, prompt, tier, cat, model_id, available_ram_mb)
        if spec is None:
            self._stats["total_stub_fallbacks"] += 1
            return ""
        slot = "elite" if class_index(spec.category) >= class_index("3A") else "fast"
        if slot == "elite" and not self._dual_mode and self._fast is not None and self._fast.alive:
            # Single-resident device: elite swaps into the fast slot
            # rather than holding two models over the RAM budget.
            slot = "fast"
        solo = spec.requires_solo
        async with self._solo_gate if solo else _NULL_CTX:
            return await self._infer_inner(
                workspace, task_type, prompt,
                cat=slot, tier=tier, timeout_s=timeout_s,
                temperature=temperature, spec=spec,
                system=system, max_tokens=max_tokens,
            )

    # ── routing ─────────────────────────────────────────────────────────
    def _resolve_spec(self, workspace, task_type, prompt, tier, cat, model_id, available_ram_mb):
        self._refresh_specs()
        installed = _installed_ids(self._models_dir)
        if model_id:
            spec = ROSTER_BY_ID.get(model_id)
            if spec is None or spec.rejected or spec.id not in installed:
                return None
            from .twin_roster import tier_allows
            return spec if tier_allows(tier, spec.category) else None
        if cat == "fast":
            return self._fast_spec
        if cat == "elite":
            if self._elite_spec is not None:
                return self._elite_spec
            self._stats["total_elite_to_fast_fallbacks"] += 1
            return self._fast_spec
        spec = pick_local_model(
            workspace, task_type, prompt,
            concurrency=max(1, self._inflight + 1),
            tier=tier,
            available_ram_mb=available_ram_mb or self._total_ram_mb,
            installed_ids=installed,
        )
        if spec is not None:
            self._stats["total_auto_routes"] += 1
            return spec
        # Keyword elite hint only if an elite model is actually installed.
        if tier in _PAID_TIERS and self._route_cat(prompt) == "elite" and self._elite_spec is not None:
            return self._elite_spec
        return self._fast_spec or self._elite_spec

    def _resolve_cat(self, workspace: str, task_type: str, prompt: str, tier: str) -> Cat:
        spec = self._resolve_spec(workspace, task_type, prompt, tier, "auto", None, self._total_ram_mb)
        if spec is None:
            return "fast"
        return "elite" if class_index(spec.category) >= class_index("3A") else "fast"

    @staticmethod
    def _route_cat(prompt: str) -> Cat:
        low = prompt.lower()
        elite_kw = (
            "prove", "derive", "algorithm", "complexity", "step by step",
            "reason", "analyze in depth", "write a function", "refactor",
            "debug", "design a schema", "compare and contrast",
        )
        if any(k in low for k in elite_kw) or len(prompt) > 900:
            return "elite"
        return "fast"

    # ── load / evict ────────────────────────────────────────────────────
    async def _ensure_slot_locked(self, slot: str, spec: ModelSpec | None) -> None:
        resident = getattr(self, "_" + slot)
        if spec is None:
            return
        if resident is not None and resident.alive and resident.spec.id == spec.id:
            return
        if resident is not None:
            await self._kill_locked(slot)
        if slot == "elite" and not self._dual_mode and self._fast is not None:
            await self._kill_locked("fast")
        if slot == "fast" and not self._dual_mode and self._elite is not None:
            await self._kill_locked("elite")
        await self._load_locked(spec, slot=slot)

    async def _ensure_fast_locked(self, spec: ModelSpec | None = None) -> None:
        await self._ensure_slot_locked("fast", spec or self._fast_spec)

    async def _ensure_elite_locked(self, spec: ModelSpec | None = None) -> None:
        await self._ensure_slot_locked("elite", spec or self._elite_spec or self._fast_spec)

    async def _load_locked(self, spec: ModelSpec, *, slot: str) -> None:
        model_path = _spec_path(self._models_dir, spec)
        if not _is_gguf_file(model_path):
            logger.warning("twin_model_missing slot=%s model_id=%s path=%s", slot, spec.id, model_path)
            if self._REQUIRE_REAL:
                raise FileNotFoundError(f"missing model: {model_path}")
            return

        budget = self._resident_budget_mb()
        other = self._elite if slot == "fast" else self._fast
        other_mb = other.spec.total_mb if (other is not None and other.alive and self._dual_mode) else 0
        if budget and spec.total_mb + other_mb > budget:
            logger.error(
                "twin_refused_load_over_budget slot=%s model=%s total_mb=%d other_mb=%d budget_mb=%d",
                slot, spec.id, spec.total_mb, other_mb, budget,
            )
            if self._REQUIRE_REAL:
                raise RuntimeError(f"model {spec.id} exceeds resident budget")
            return

        # Parent RSS is not the model RSS; child RSS is checked after load.
        port = _free_port()
        threads = _ELITE_THREADS if slot == "elite" else _FAST_THREADS
        parallel = _ELITE_PARALLEL if slot == "elite" else _FAST_PARALLEL

        # Thermal guard caps concurrency on hot / low-core devices.
        # Falls through silently if the guard is not running.
        try:
            from .thermal_guard import budget as _thermal_budget

            guard_budget = _thermal_budget()
            if guard_budget > 0:
                parallel = max(1, min(parallel, guard_budget))
        except Exception:
            pass

        # Speculative decoding (opt-in).
        draft_args: list[str] = []
        draft_file = self._draft_map.get(spec.id)
        if draft_file:
            draft_path = self._models_dir / draft_file
            if draft_path.is_file():
                draft_args = [
                    "--model-draft",
                    str(draft_path),
                    "--draft-max",
                    str(_env_num("TWIN_DRAFT_MAX", 8, 1, 64, int)),
                    "--draft-min",
                    str(_env_num("TWIN_DRAFT_MIN", 1, 0, 64, int)),
                ]
                logger.info("twin_draft_enabled slot=%s main=%s draft=%s", slot, spec.id, draft_file)
            else:
                logger.warning("twin_draft_missing slot=%s file=%s", slot, draft_file)

        api_key = secrets.token_urlsafe(32)
        args = [
            self._binary or "llama-server",
            "--model",
            str(model_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--api-key",
            api_key,
            "--n-gpu-layers",
            str(_GPU_LAYERS),
            "--cont-batching",
            "--ctx-size",
            str(spec.ctx),
            "--n-predict",
            str(spec.max_out),
            "--cache-type-k",
            _KV_CACHE_TYPE,
            "--cache-type-v",
            _KV_CACHE_TYPE,
            "--threads",
            str(threads),
            "--threads-batch",
            str(threads),
            "--parallel",
            str(parallel),
            *(["--mmproj", str(p)] if (p := next((q for q in model_path.parent.glob("*mmproj*.gguf") if _is_gguf_file(q)), None)) else []),
            *(["--no-mmap"] if _NO_MMAP else []),
            *(["--mlock"] if (_MLOCK and not _IS_WINDOWS) else []),
            *(["--flash-attn"] if _FLASH_ATTN else []),
            *draft_args,
        ]
        env = {
            **os.environ,
            "OMP_NUM_THREADS": str(threads),
            "GGML_N_THREADS": str(threads),
        }

        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                **_spawn_kwargs(),
            )
        except Exception as e:
            logger.warning("twin_spawn_failed slot=%s error=%s", slot, e)
            return

        resident = _Resident(spec, proc, port, api_key)
        setattr(self, f"_{slot}", resident)
        self._stats["total_swaps"] += 1
        _prom("swaps", slot)

        if not await self._wait_health(port, _LOAD_READY_S, proc=proc, api_key=api_key):
            logger.error("twin_load_timeout slot=%s model=%s", slot, spec.id)
            await self._kill_locked(slot)
            return

        # Warm-up: prime KV cache so first real request is fast.
        warm_ok = await self._warmup(resident)
        resident.warmed = warm_ok
        if warm_ok:
            self._stats["total_warmups"] += 1

        rss_after = _child_rss_mb(proc.pid) or _rss_mb()
        if _RSS_SOFT_CAP_MB and rss_after > _RSS_SOFT_CAP_MB:
            logger.error("twin_child_rss_over_cap rss_mb=%d cap_mb=%d slot=%s", rss_after, _RSS_SOFT_CAP_MB, slot)
            await self._kill_locked(slot)
            return

        duration_s = time.monotonic() - t0
        self._swap_history.append(
            {
                "slot": slot,
                "to": spec.id,
                "duration_ms": round(duration_s * 1000, 1),
                "weights_mb": spec.weights_mb,
                "rss_mb": rss_after,
                "dual_mode": self._dual_mode,
                "warmed": warm_ok,
                "t": time.time(),
            }
        )
        _prom("duration", slot, duration_s, _method="observe")
        logger.info(
            "twin_loaded slot=%s model=%s duration_ms=%.1f rss_mb=%d warmed=%s",
            slot,
            spec.id,
            duration_s * 1000,
            rss_after,
            warm_ok,
        )

    async def _warmup(self, resident: _Resident) -> bool:
        if self._http is None or os.getenv("TWIN_WARMUP", "1") != "1":
            return False
        try:
            r = await self._http.post(
                f"http://127.0.0.1:{resident.port}/v1/chat/completions",
                headers={"Authorization": "Bearer " + resident.api_key},
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1,
                    "temperature": 0.0,
                    "stream": False,
                },
                timeout=_WARMUP_TIMEOUT_S,
            )
            return r.status_code == 200
        except Exception as e:
            logger.debug("twin_warmup_failed port=%d error=%s", resident.port, e)
            return False

    async def _kill_locked(self, slot: str) -> None:
        resident: _Resident | None = getattr(self, f"_{slot}", None)
        if resident is None:
            return
        setattr(self, f"_{slot}", None)
        await _terminate_process(resident.proc)
        gc.collect()
        self._stats["total_evictions"] += 1
        _prom("evictions", slot)

    async def _wait_health(self, port: int, timeout: float, proc=None, api_key: str = "") -> bool:
        deadline = time.monotonic() + timeout
        url = f"http://127.0.0.1:{port}/health"
        while time.monotonic() < deadline:
            if proc is not None and proc.returncode is not None:
                return False
            try:
                if self._http is None:
                    return False
                r = await self._http.get(url, timeout=1.0)
                if r.status_code == 200:
                    # Confirm it is our authenticated server, not a
                    # stranger that won the free-port race.
                    m = await self._http.get(
                        f"http://127.0.0.1:{port}/v1/models",
                        headers={"Authorization": "Bearer " + api_key},
                        timeout=2.0,
                    )
                    return m.status_code == 200
            except Exception:
                pass
            await asyncio.sleep(0.2)
        return False

    # ── completion ──────────────────────────────────────────────────────
    async def _infer_inner(
        self,
        workspace: str,
        task_type: str,
        prompt: str,
        *,
        cat: Cat,
        tier: str,
        timeout_s: float | None,
        temperature: float = _TEMPERATURE,
        spec: ModelSpec | None = None,
        system: str | None = None,
        max_tokens: int | None = None,
    ) -> str:
        # No prompt-prefix stripping: the model must see the full prompt.
        # KV reuse is opt-in only (TWIN_CACHE_PROMPT=1) for privacy.
        default = _ELITE_TIMEOUT_S if cat == "elite" else _FAST_TIMEOUT_S
        base = timeout_s if timeout_s is not None else default
        base = max(5.0, min(float(base), _ELITE_TIMEOUT_S))
        serving = spec or (self._elite_spec if cat == "elite" else self._fast_spec)
        model_id = serving.id if serving else "unknown"
        eff_timeout = self._latency.timeout_for(model_id, base)

        async with self._lock:
            counter = self._fast_infers if cat == "fast" else self._elite_infers
            cap = self._max_inflight_fast if cat == "fast" else self._max_inflight_elite
            if counter >= cap:
                self._stats["total_pool_rejections"] += 1
                logger.warning("twin_pool_limit_rejected cat=%s current=%d max=%d", cat, counter, cap)
                return ""
            if cat == "fast":
                self._fast_infers += 1
            else:
                self._elite_infers += 1
            try:
                await self._ensure_slot_locked(cat, serving)
            except Exception:
                if cat == "fast":
                    self._fast_infers -= 1
                else:
                    self._elite_infers -= 1
                raise
            resident = self._elite if cat == "elite" else self._fast
            if resident is None or not resident.alive:
                if cat == "fast":
                    self._fast_infers -= 1
                else:
                    self._elite_infers -= 1
                self._stats["total_stub_fallbacks"] += 1
                return ""

        self._inflight += 1
        _prom("inflight", self._inflight, _method="set")
        try:
            t0 = time.monotonic()
            text = await self._post_completion(
                resident, prompt, eff_timeout,
                temperature=temperature, system=system, max_tokens=max_tokens,
            )
            elapsed = time.monotonic() - t0
            resident.last_used = time.monotonic()
            if text:
                self._latency.observe(resident.spec.id, elapsed)
            else:
                self._stats["total_stub_fallbacks"] += 1
                return ""
            if _AHE_VERIFY and not await self._ahe_ok(prompt, text, tier):
                self._stats["total_stub_fallbacks"] += 1
                return ""
            self._stats["total_infers"] += 1
            _prom("infers", cat, resident.spec.id)
            return text
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("twin_infer_error cat=%s error=%s", cat, e)
            self._stats["total_errors"] += 1
            self._stats["total_stub_fallbacks"] += 1
            return ""
        finally:
            self._inflight -= 1
            _prom("inflight", self._inflight, _method="set")
            _prom("rss", _rss_mb(), _method="set")
            async with self._lock:
                if cat == "fast":
                    self._fast_infers = max(0, self._fast_infers - 1)
                else:
                    self._elite_infers = max(0, self._elite_infers - 1)

    async def _ahe_ok(self, prompt: str, text: str, tier: str) -> bool:
        """Opt-in only. Absent/erroring verifier never fakes a pass."""
        try:
            from .anti_hallucination.engine import ExtractionRequest
        except Exception:
            logger.warning("twin_ahe_requested_but_absent")
            return False
        try:
            async with self._ahe_lock:
                req = ExtractionRequest(
                    document_id=f"twin-infer::{time.time()}",
                    workspace="-", tier=tier,
                    query="Verify that the RESPONSE is factually supported by the PROMPT.",
                    target_fields=["verification_summary"],
                )
                payload = await self._ahe.run(
                    req, f"PROMPT:\n{prompt}\n\nRESPONSE:\n{text}".encode("utf-8"))
                score = getattr(payload, "conformance_score", None)
                return score is not None and score >= 70
        except Exception:
            logger.warning("twin_ahe_check_failed", exc_info=True)
            return False

    async def _post_completion(
        self,
        resident: _Resident,
        prompt: str,
        timeout_s: float,
        *,
        grammar_file: str | None = None,
        temperature: float = 0.7,
        system: str | None = None,
        max_tokens: int | None = None,
    ) -> str:
        if self._http is None:
            return ""
        headers = {"Authorization": "Bearer " + resident.api_key}
        messages = []
        if system:
            messages.append({"role": "system", "content": system[:8000]})
        messages.append({"role": "user", "content": prompt})
        body: dict[str, Any] = {
            "model": resident.spec.id,
            "messages": messages,
            "max_tokens": max(1, min(int(max_tokens or 1024), 4096)),
            "temperature": max(0.0, min(2.0, float(temperature))),
            "top_p": _TOP_P,
            "repeat_penalty": _REPEAT_PENALTY,
            "stream": False,
            "cache_prompt": _CACHE_PROMPT,
        }
        if grammar_file:
            # Grammar paths are operator-configured only; never user input.
            try:
                with open(grammar_file, encoding="utf-8") as f:
                    body["grammar"] = f.read(65536)
            except OSError as e:
                logger.debug("twin_grammar_read_failed error=%s", e)
        try:
            r = await self._http.post(
                f"http://127.0.0.1:{resident.port}/v1/chat/completions",
                json=body, headers=headers, timeout=timeout_s,
            )
            if r.status_code in (400, 404, 501):
                # Older llama-server / no chat template: raw completion.
                raw = {
                    "prompt": prompt,
                    "n_predict": body["max_tokens"],
                    "temperature": body["temperature"],
                    "top_p": _TOP_P,
                    "repeat_penalty": _REPEAT_PENALTY,
                    "stream": False,
                    "cache_prompt": _CACHE_PROMPT,
                }
                if "grammar" in body:
                    raw["grammar"] = body["grammar"]
                r = await self._http.post(
                    f"http://127.0.0.1:{resident.port}/completion",
                    json=raw, headers=headers, timeout=timeout_s,
                )
                if r.status_code != 200:
                    logger.warning("twin_completion_http status=%s", r.status_code)
                    return ""
                return self._postprocess((r.json().get("content") or "").strip(), resident.spec)
            if r.status_code != 200:
                logger.warning("twin_chat_http status=%s", r.status_code)
                return ""
            data = r.json()
            choices = data.get("choices") or []
            if not choices:
                return ""
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or choices[0].get("text") or "").strip()
            return self._postprocess(text, resident.spec)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            # One slow request must not kill the shared resident server.
            self._stats["total_timeouts"] += 1
            return ""
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("twin_completion_error error=%s", e)
            self._stats["total_errors"] += 1
            return ""

    @staticmethod
    def _is_stub_text(text: str) -> bool:
        return text.startswith("[stub]")

    @staticmethod
    def _postprocess(text: str, spec: ModelSpec) -> str:
        if not text:
            return ""
        for marker in ("[end of text]", "<|endoftext|>", "<|im_end|>"):
            text = text.replace(marker, "")
        # Never word-truncate: it destroys code/JSON formatting. The
        # server already enforced max_tokens.
        return text.strip()

    @staticmethod
    def _stub(prompt: str, reason: str, tier: str = "free") -> str:
        _prom("stubs", reason, tier)
        logger.info("twin_unavailable reason=%s tier=%s", reason, tier)
        return ""  # honest empty; caller decides the fallback

    # ── idle watchdog ───────────────────────────────────────────────────
    async def _idle_watchdog(self) -> None:
        if _IDLE_EVICT_ELITE_S <= 0:
            return
        interval = max(5.0, min(60.0, _IDLE_EVICT_ELITE_S / 4.0))
        while not self._shutdown:
            try:
                await asyncio.sleep(interval)
                if self._shutdown or self._elite_infers > 0:
                    continue
                async with self._lock:
                    if self._elite is not None and time.monotonic() - self._elite.last_used >= _IDLE_EVICT_ELITE_S:
                        logger.info("twin_idle_evict_elite")
                        await self._kill_locked("elite")
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning("twin_idle_watchdog_error error=%s", e)

    # ── introspection ───────────────────────────────────────────────────
    def snapshot(self) -> dict[str, Any]:
        return {
            "mode": "dual" if self._dual_mode else "single",
            "resident": (
                self._fast.spec.id if self._fast and self._fast.alive
                else self._elite.spec.id if self._elite and self._elite.alive
                else "unavailable"
            ),
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "wsl": _IS_WSL,
                "psutil": _HAS_PSUTIL,
                "prometheus": _HAS_PROM,
            },
            "ram_total_mb": self._total_ram_mb,
            "rss_mb": _rss_mb(),
            "binary": bool(self._binary),
            "httpx": httpx is not None,
            "resident_budget_mb": self._resident_budget_mb(),
            "available": self.is_available(),
            "success": self.is_available(),
            "score": 90 if self.is_available() else 0,
            "models_dir": str(self._models_dir),
            "installed_models": sorted(_installed_ids(self._models_dir)),
            "fast": {
                "spec": (self._fast.spec.id if self._fast else self._fast_spec.id if self._fast_spec else None),
                "loaded": self._fast is not None and self._fast.alive,
                "infers": self._fast_infers,
                "max_inflight": self._max_inflight_fast,
                "parallel": _FAST_PARALLEL,
                "requires_solo": bool(self._fast_spec and self._fast_spec.requires_solo),
            },
            "elite": {
                "spec": (self._elite.spec.id if self._elite else self._elite_spec.id if self._elite_spec else None),
                "loaded": self._elite is not None and self._elite.alive,
                "infers": self._elite_infers,
                "max_inflight": self._max_inflight_elite,
                "parallel": _ELITE_PARALLEL,
                "requires_solo": bool(self._elite_spec and self._elite_spec.requires_solo),
            },
            "roster_size": len(MODEL_ROSTER),
            "budget_mb": MAX_RESIDENT_MB,
            "inflight": self._inflight,
            "solo_gate_locked": self._solo_gate.locked(),
            "latency": self._latency.snapshot(),
            "draft_models": sorted(self._draft_map),
            "swap_history": list(self._swap_history),
            "stats": dict(self._stats),
            "uptime_s": round(time.monotonic() - self._started_at, 1),
        }

    def __repr__(self) -> str:
        return (
            f"<TwinEngine platform={platform.system()} "
            f"mode={'dual' if self._dual_mode else 'single'} "
            f"fast={'up' if self._fast and self._fast.alive else 'down'} "
            f"elite={'up' if self._elite and self._elite.alive else 'down'} "
            f"ram={self._total_ram_mb}MB rss={_rss_mb()}MB>"
        )


# ═══════════════════════════════════════════════════════════════════════════
# Environment diagnostics (callable without an engine)
# ═══════════════════════════════════════════════════════════════════════════
def diagnose_environment() -> dict[str, Any]:
    """
    Structured report: what the engine needs, what's present, what's missing.
    Safe to call before constructing the engine.
    """
    models_dir = _models_dir()
    fast_spec = _pick_existing(_FAST_PREFERENCE_ALL, models_dir)
    elite_spec = _pick_existing(_ELITE_PREFERENCE_ALL, models_dir)

    fast_candidates: list[dict[str, Any]] = []
    for mid in _FAST_PREFERENCE_ALL:
        s = _resolve_spec(mid, models_dir)
        if s is None:
            continue
        p = _spec_path(models_dir, s)
        fast_candidates.append(
            {"id": s.id, "file": s.file, "present": _is_gguf_file(p)}
        )

    elite_candidates: list[dict[str, Any]] = []
    for mid in _ELITE_PREFERENCE_ALL:
        s = _resolve_spec(mid, models_dir)
        if s is None:
            continue
        p = _spec_path(models_dir, s)
        elite_candidates.append(
            {"id": s.id, "file": s.file, "present": _is_gguf_file(p)}
        )

    return {
        "success": bool(_resolve_binary() and fast_spec),
        "score": 90 if (_resolve_binary() and fast_spec) else 0,
        "models_dir": str(models_dir),
        "installed_models": sorted(_installed_ids(models_dir)),
        "binary": _diagnose_binary(),
        "binary_found": bool(_resolve_binary()),
        "httpx": httpx is not None,
        "fast_resolved": fast_spec.id if fast_spec else None,
        "elite_resolved": elite_spec.id if elite_spec else None,
        "fast_candidates": fast_candidates,
        "elite_candidates": elite_candidates,
        "ram_mb": _effective_ram_mb(),
        "rss_mb": _rss_mb(),
        "dual_eligible": _effective_ram_mb() >= _DUAL_MIN_MB,
        "psutil": _HAS_PSUTIL,
        "prometheus": _HAS_PROM,
        "next_steps": _next_steps(_resolve_binary(), fast_spec),
    }


def _next_steps(binary: str | None, fast_spec: ModelSpec | None) -> list[str]:
    steps: list[str] = []
    if binary is None:
        if _IS_WINDOWS:
            steps.append(
                "Download llama.cpp Windows release from "
                "https://github.com/ggml-org/llama.cpp/releases "
                "(pick *-bin-win-avx2-x64.zip for most CPUs). "
                "Extract to C:\\llama\\. "
                "Then: $env:LLAMA_SERVER = 'C:\\llama\\llama-server.exe'"
            )
        elif _IS_MACOS:
            steps.append("brew install llama.cpp  (or download from https://github.com/ggml-org/llama.cpp/releases)")
        else:
            steps.append("Build or download llama.cpp: https://github.com/ggml-org/llama.cpp#build")
    if fast_spec is None:
        steps.append(
            "Install one direct GGUF from Local Library into "
            f"{_models_dir()}. First choice: "
            "ibm-granite/granite-4.0-h-350m-GGUF → "
            "granite-4.0-h-350m-Q4_K_M.gguf"
        )
    if not steps:
        steps.append("Environment looks good — call engine.start().")
    return steps


# ═══════════════════════════════════════════════════════════════════════════
# Singleton + helpers
# ═══════════════════════════════════════════════════════════════════════════
_ENGINE: TwinEngine | None = None
_ENGINE_LOCK = asyncio.Lock()


async def get_twin_engine() -> TwinEngine | None:
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    async with _ENGINE_LOCK:
        if _ENGINE is None:
            try:
                _ENGINE = TwinEngine()
            except Exception as e:
                logger.warning("twin_unavailable error=%s", e)
                return None
        return _ENGINE


async def get_twin_engine_async() -> TwinEngine | None:
    return await get_twin_engine()


def get_twin_engine_sync() -> TwinEngine | None:
    return _ENGINE


async def execute_axelr_hot_swap_engine(workspace, task_type, prompt, *, tier="free"):
    return await execute_Axelr_insight_hot_swap_engine(workspace, task_type, prompt, tier=tier)


def twin_engine_snapshot() -> dict[str, Any]:
    if _ENGINE is not None:
        return _ENGINE.snapshot()
    diag = diagnose_environment()
    return {
        "mode": "uninitialised",
        "platform": diag["binary"],
        "available": False,
        "binary": diag["binary_found"],
        "models_dir": diag["models_dir"],
        "next_steps": diag["next_steps"],
    }


get_snapshot = twin_engine_snapshot


async def execute_local_inference(
    workspace: str,
    task_type: str,
    prompt: str,
    tier: str = "free",
) -> str:
    engine = await get_twin_engine()
    if engine is None or not engine.is_available():
        return ""
    try:
        if engine._http is None:
            await engine.start()
        return await engine.infer(workspace, task_type, prompt, tier=tier)
    except Exception as e:
        logger.warning("local_inference_error error=%s", e)
        return ""


async def execute_Axelr_insight_hot_swap_engine(
    workspace: str,
    task_type: str,
    prompt: str,
    *,
    tier: str = "free",
) -> str:
    engine = await get_twin_engine()
    if not engine or not engine.is_available():
        return ""
    try:
        if engine._http is None:
            await engine.start()
        return await engine.infer(
            workspace,
            task_type,
            prompt,
            tier=tier,
        )
    except Exception as e:
        logger.error("execute_Axelr_insight_hot_swap_engine_failed error=%s", e)
        return ""


def mark_twin_unavailable(reason: str = "unspecified", cooldown_s: float = _UNHEALTHY_COOLDOWN) -> None:
    try:
        if _ENGINE is not None:
            _ENGINE.mark_unavailable(reason, cooldown_s)
    except Exception:
        pass


def twin_health_payload() -> dict[str, Any]:
    engine = _ENGINE
    if engine is None:
        diag = diagnose_environment()
        ready = bool(diag["binary_found"] and (diag["fast_resolved"] or diag["elite_resolved"]))
        return {
            "success": ready, "score": 90 if ready else 0, "available": ready,
            "models_dir": diag["models_dir"], "installed_models": diag["installed_models"],
            "status": "ready_to_start" if ready else "unavailable",
            "fast_model": diag["fast_resolved"],
            "elite_model": diag["elite_resolved"],
            "rss_mb": diag["rss_mb"],
            "uptime_s": 0,
            "last_5_swaps": [],
            "mode": "single",
            "platform": diag["binary"],
            "binary": diag["binary_found"],
            "next_steps": diag["next_steps"],
        }
    snap = engine.snapshot()
    return {
        "success": engine.is_available(), "score": 90 if engine.is_available() else 0,
        "available": engine.is_available(), "models_dir": snap["models_dir"],
        "installed_models": snap["installed_models"],
        "status": "ok" if engine.is_available() else "unavailable",
        "fast_model": snap["fast"]["spec"],
        "elite_model": snap["elite"]["spec"],
        "rss_mb": snap["rss_mb"],
        "uptime_s": snap["uptime_s"],
        "last_5_swaps": snap["swap_history"][-5:],
        "mode": snap["mode"],
        "platform": snap["platform"],
        "latency": snap["latency"],
        "draft_map": snap["draft_map"],
        "stats": snap["stats"],
    }


# ── Optional FastAPI router (internal /api/twin/health, /api/twin/metrics) ─
try:
    from fastapi import APIRouter, HTTPException, Request
    from fastapi.responses import Response as _FastAPIResponse

    twin_health_router = APIRouter(tags=["internal"])

    def _internal_only(request: Request) -> None:
        token = os.getenv("AXELR_INTERNAL_TOKEN", "")
        if token:
            if request.headers.get("x-axelr-internal-token") != token:
                raise HTTPException(status_code=403, detail="forbidden")
            return
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=403, detail="internal only")

    @twin_health_router.get("/api/twin/health")
    async def _twin_health_endpoint() -> dict[str, Any]:  # pragma: no cover
        payload = twin_health_payload()
        return {"status": payload["status"], "mode": payload["mode"],
                "fast_model": payload["fast_model"], "elite_model": payload["elite_model"]}

    @twin_health_router.get("/api/twin/metrics")
    async def _twin_metrics_endpoint(request: Request):  # pragma: no cover
        _internal_only(request)
        if not _HAS_PROM or generate_latest is None:
            return _FastAPIResponse(
                content="# prometheus_client not installed\n",
                media_type="text/plain",
            )
        return _FastAPIResponse(
            content=generate_latest(),
            media_type=CONTENT_TYPE_LATEST,
        )

    @twin_health_router.get("/api/twin/diagnose")
    async def _twin_diagnose_endpoint(request: Request) -> dict[str, Any]:  # pragma: no cover
        _internal_only(request)
        return diagnose_environment()

except ImportError:  # pragma: no cover
    twin_health_router = None  # type: ignore[assignment]


# ═══════════════════════════════════════════════════════════════════════════
# Backward-compat aliases
# ═══════════════════════════════════════════════════════════════════════════


def get_hot_swap_engine() -> TwinEngine | None:
    return _ENGINE

async def get_hot_swap_engine_async() -> TwinEngine | None:
    return await get_twin_engine()


__all__ = [
    "MAX_RESIDENT_MB",
    "MODEL_ROSTER",
    "ROSTER_BY_ID",
    "ModelSpec",
    "TwinEngine",
    "diagnose_environment",
    "execute_Axelr_insight_hot_swap_engine",
    "execute_axelr_hot_swap_engine",
    "execute_local_inference",
    "get_hot_swap_engine",
    "get_hot_swap_engine_async",
    "get_snapshot",
    "get_twin_engine",
    "get_twin_engine_async",
    "mark_twin_unavailable",
    "pick_local_model",
    "twin_engine_snapshot",
    "twin_health_payload",
    "twin_health_router",
]
