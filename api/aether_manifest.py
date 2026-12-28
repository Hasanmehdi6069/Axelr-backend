# api/aether_manifest.py
"""
AXELR Aether — Model Manifest + Cloudflare Neuron Budget (MASTER)
==================================================================
Merged from: model_manifest.py + neuron_budget.py (delete both).

Why merged: they shared constants and disagreed. Single source of truth now:
  - per-user cloud cap: 2 min/day   (neuron_budget fallback said 120 — bug)
  - ASR neurons/minute: 46.63       (neuron_budget fallback said 10 — bug)
  - account pool: 10,000 neurons/day
If api/config.py exists, its values win and the manifest JSON is derived
from them, so client and guard can never drift again.

Import migration:
  from api.model_manifest import select_tier, get_model_manifest_json
  from api.neuron_budget import BUDGET_GUARD
    ->  from api.aether_manifest import select_tier, get_model_manifest_json, BUDGET_GUARD

Preferred cloud path is try_reserve() (atomic check + record).
can_use_cloud() + record_usage() are kept for compatibility but are
check-then-act: two concurrent requests can both pass and overshoot.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

logger = logging.getLogger("axelr.aether")

# ---------------------------------------------------------------- constants
try:
    from .config import (  # type: ignore
        CLOUDFLARE_ASR_NEURONS_PER_MINUTE,
        CLOUDFLARE_DAILY_NEURONS,
        PER_USER_CLOUD_MINUTES_PER_DAY,
    )
except Exception:  # no config module: manifest values are the truth
    CLOUDFLARE_DAILY_NEURONS = 10000.0
    CLOUDFLARE_ASR_NEURONS_PER_MINUTE = 46.63
    PER_USER_CLOUD_MINUTES_PER_DAY = 2.0

ASR_CLOUD_MODEL = os.environ.get("AXELR_ASR_CLOUD", "")  # disabled: offline-first
# Locked catalog single owner: core/axelr_aether_engine/aether_registry.json
# (22 Aether STT models). This manifest only mirrors it for the API.
CLEANUP_CLOUD_MODEL = os.environ.get("AXELR_CLEANUP_CLOUD", "@cf/qwen/qwen3-30b-a3b-fp8")
CLEANUP_FALLBACK_MODEL = os.environ.get("AXELR_CLEANUP_FALLBACK", "@cf/meta/llama-3.2-3b-instruct")
CLEANUP_EMERGENCY_MODEL = os.environ.get("AXELR_CLEANUP_EMERGENCY", "@cf/ibm-granite/granite-4.0-h-micro")

BUDGET_FILE = Path(os.environ.get("AXELR_BUDGET_FILE", "data/neuron_budget.json"))

DEVICE_TIER = Literal["lite", "standard", "pro"]
LANGUAGE_PRIORITY = Literal["en", "multi"]


def estimate_asr_neurons(minutes: float) -> float:
    if not math.isfinite(minutes) or minutes < 0:
        raise ValueError("minutes must be >= 0")
    return minutes * CLOUDFLARE_ASR_NEURONS_PER_MINUTE


# ------------------------------------------------------------- locked models
_REGISTRY_PATH = Path(os.environ.get(
    "AXELR_AETHER_REGISTRY",
    str(Path(__file__).resolve().parent.parent
        / "core" / "axelr_aether_engine" / "aether_registry.json")))
TIER_ORDER = {"Layer0": 0, "Nano": 1, "Feather": 2, "Spark": 3,
              "Prime": 4, "Apex": 5, "Master": 6}
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _load_registry() -> dict:
    data = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
    if "aether" not in str(data.get("owner") or "").lower() or len(data.get("models", [])) != 22:
        raise ValueError("locked Aether registry must contain exactly 22 aether models")
    return data


@dataclass(frozen=True)
class ModelTier:
    """Compat view of one locked Aether model. download_url/r2_path stay
    empty until the registry pin exists; model bytes go direct
    publisher-to-device, never through Axelr/R2."""
    tier: str
    language: str
    model_id: str
    size_mb: float
    download_url: str
    r2_path: str
    required_ram_mb: int
    engine: str = ""
    sha256: str = ""
    name: str = ""
    lane: str = ""
    role: str = ""
    primary_languages: tuple = ()
    languages: tuple = ()
    resident_peak_mb: object = None
    production_enabled: bool = False
    gate_reasons: tuple = ()
    status: str = ""


def _locked_models() -> list:
    out = []
    for m in _load_registry()["models"]:
        reasons = tuple(aether_production_reasons(m))
        files = m.get("files") or []
        first = files[0] if files and isinstance(files[0], dict) else {}
        primary = tuple(m.get("primary_languages") or ())
        out.append(ModelTier(
            tier=m["tier"], language=primary[0] if primary else "multi",
            model_id=m["model_id"], size_mb=float(m.get("download_mb") or 0),
            download_url=str(first.get("url") or ""), r2_path="",
            required_ram_mb=int(m.get("resident_peak_mb") or 0),
            engine=m["lane"], sha256=str(first.get("sha256") or ""),
            name=m["name"], lane=m["lane"], role=m.get("role", ""),
            primary_languages=primary,
            languages=tuple(m.get("languages") or ()),
            resident_peak_mb=m.get("resident_peak_mb"),
            production_enabled=not reasons, gate_reasons=reasons,
            status=m.get("status", "")))
    return out


LOCAL_MODEL_TIERS: list = []
LOCKED_MODEL_IDS: tuple = ()


def _refresh_locked() -> list:
    global LOCAL_MODEL_TIERS, LOCKED_MODEL_IDS
    LOCAL_MODEL_TIERS = _locked_models()
    LOCKED_MODEL_IDS = tuple(m.model_id for m in LOCAL_MODEL_TIERS)
    return LOCAL_MODEL_TIERS


_TIER_ORDER = TIER_ORDER


def select_tier(total_ram_mb: int, has_webgpu: bool = False,
                language: str = "en", free_ram_mb=None, tier_cap=None,
                allow_master: bool = False,
                allow_emergency: bool = False) -> ModelTier:
    """Best production-gated locked model. Resident peak <= 70% available
    free RAM; primary-language specialist first; Master never default;
    emergency Whisper only when allowed. Raises when gate is closed."""
    models = _refresh_locked()
    budget = int(max(0, int(free_ram_mb if free_ram_mb is not None else total_ram_mb)) * 0.70)
    cap = TIER_ORDER.get(tier_cap, 6) if tier_cap else 6
    lang = (language or "en").lower()
    pool = []
    for m in models:
        if not m.production_enabled or TIER_ORDER.get(m.tier, 99) > cap:
            continue
        if (m.tier == "Master" or "optional" in m.role.lower()) and not allow_master:
            continue
        if "emergency" in m.role.lower() and not allow_emergency:
            continue
        if m.resident_peak_mb is not None and int(m.resident_peak_mb) > budget:
            continue
        pool.append(m)
    if not pool:
        raise RuntimeError(
            "no production-gated Aether model fits resident budget %dMB" % budget)
    def lang_rank(m):
        if lang in [x.lower() for x in m.primary_languages]:
            return 0
        langs = [x.lower() for x in m.languages]
        if lang in langs or "*" in langs:
            return 1
        if any(x.startswith("broad") for x in langs):
            return 2
        return 3
    pool = [m for m in pool if lang_rank(m) < 3] or pool
    pool.sort(key=lambda m: (lang_rank(m),
                             1 if "emergency" in m.role.lower() else 0,
                             -TIER_ORDER.get(m.tier, 0), m.size_mb))
    return pool[0]


def _num(value: float):
    return int(value) if float(value).is_integer() else float(value)


def get_model_manifest_json() -> dict:
    """Client manifest from the locked registry. No download URL is exposed
    until pinned; then it is the direct publisher URL, never Axelr-hosted."""
    registry = _load_registry()
    models = _refresh_locked()
    return {
        "service": "axelr-aether", "version": "2.2.0", "owner": "aether",
        "entry": "core/axelr_aether_engine/axelr_main.py", "mode": "serve-ipc",
        "memoryRule": registry.get("memory_rule"), "tiers": registry.get("tiers"),
        "productionCount": sum(1 for m in models if m.production_enabled),
        "cloudDailyNeurons": _num(CLOUDFLARE_DAILY_NEURONS),
        "perUserCloudMinutesPerDay": _num(PER_USER_CLOUD_MINUTES_PER_DAY),
        "asrCloud": ASR_CLOUD_MODEL,
        "asrNeuronsPerMinute": CLOUDFLARE_ASR_NEURONS_PER_MINUTE,
        "cleanupCloud": CLEANUP_CLOUD_MODEL,
        "cleanupFallback": CLEANUP_FALLBACK_MODEL,
        "cleanupEmergency": CLEANUP_EMERGENCY_MODEL,
        "lockedModels": [{
            "modelId": m.model_id, "name": m.name, "tier": m.tier,
            "lane": m.lane, "role": m.role, "downloadMb": m.size_mb,
            "residentPeakMb": m.resident_peak_mb,
            "primaryLanguages": list(m.primary_languages),
            "languages": list(m.languages), "status": m.status,
            "productionEnabled": m.production_enabled,
            "gateReasons": list(m.gate_reasons),
        } for m in models],
        "modelTiers": [{
            "tier": m.tier, "language": m.language, "engine": m.engine,
            "modelId": m.model_id, "sizeMb": m.size_mb,
            "requiredRamMb": m.required_ram_mb, "sha256": m.sha256,
            "productionEnabled": m.production_enabled,
        } for m in models],
    }


# -------------------------------------------------------------- neuron guard
@dataclass
class BudgetState:
    date: str
    total_neurons_used: float
    user_usage: dict[str, dict]
    last_reset: str

    @classmethod
    def new_day(cls) -> "BudgetState":
        now = datetime.now(timezone.utc)
        return cls(date=now.strftime("%Y-%m-%d"), total_neurons_used=0.0,
                   user_usage={}, last_reset=now.isoformat())

    def to_dict(self) -> dict:
        return {"date": self.date, "total_neurons_used": self.total_neurons_used,
                "user_usage": self.user_usage, "last_reset": self.last_reset}


class NeuronBudgetGuard:
    """Daily shared-pool guard. Single-process only: the JSON file + asyncio
    lock do not coordinate multiple workers. Run one worker, or move this
    state to Redis/DB before scaling out. That limit is stated, not hidden."""

    def __init__(self, budget_file: Optional[Path] = None) -> None:
        self._file = budget_file or BUDGET_FILE
        self._lock_obj: Optional[asyncio.Lock] = None
        self._state: Optional[BudgetState] = None

    @property
    def _lock(self) -> asyncio.Lock:  # lazy: no loop binding at import
        if self._lock_obj is None:
            self._lock_obj = asyncio.Lock()
        return self._lock_obj

    # -- internals: caller must hold self._lock
    async def _load_locked(self) -> BudgetState:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._state is not None:
            if self._state.date != today:  # midnight rollover, server stayed up
                self._state = BudgetState.new_day()
                await self._save_locked()
            return self._state

        self._file.parent.mkdir(parents=True, exist_ok=True)
        if not self._file.exists():
            self._state = BudgetState.new_day()
            await self._save_locked()
            return self._state
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            if data.get("date") != today:
                self._state = BudgetState.new_day()
            else:
                self._state = BudgetState(
                    date=data["date"],
                    total_neurons_used=float(data.get("total_neurons_used", 0.0)),
                    user_usage=data.get("user_usage", {}),
                    last_reset=data.get("last_reset", datetime.now(timezone.utc).isoformat()),
                )
        except Exception:
            # Never silently reset a corrupt budget: that is a free-pool bypass.
            quarantine = self._file.with_suffix(
                f".corrupt-{datetime.now(timezone.utc):%Y%m%d%H%M%S}.json")
            try:
                self._file.replace(quarantine)
            except OSError:
                pass
            logger.exception("neuron budget corrupt, quarantined to %s", quarantine)
            raise RuntimeError("budget_state_corrupt_fail_closed")
        return self._state

    def _write_atomic(self, payload: dict) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_name(self._file.name + ".tmp-%d" % os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2))
            fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, self._file)

    async def _save_locked(self) -> None:
        if self._state is not None:
            await asyncio.to_thread(self._write_atomic, self._state.to_dict())

    # -- compatibility wrappers (old private API)
    async def _load(self) -> BudgetState:
        async with self._lock:
            return await self._load_locked()

    async def _save(self) -> None:
        async with self._lock:
            await self._save_locked()

    # -- core logic
    @staticmethod
    def _allowed(state: BudgetState, user_id: str,
                 neurons: float, minutes: float) -> bool:
        if not user_id or not math.isfinite(neurons) or not math.isfinite(minutes) \
                or neurons < 0 or minutes < 0:
            raise ValueError("user_id required; usage estimates finite and >= 0")
        if state.total_neurons_used + neurons > CLOUDFLARE_DAILY_NEURONS:
            return False
        used = state.user_usage.get(user_id, {}).get("asr_minutes_used", 0.0)
        return used < PER_USER_CLOUD_MINUTES_PER_DAY and \
            used + minutes <= PER_USER_CLOUD_MINUTES_PER_DAY

    @staticmethod
    def _record_locked(state: BudgetState, user_id: str, neurons: float,
                       minutes: float, is_cleanup: bool) -> None:
        state.total_neurons_used += neurons
        user = state.user_usage.setdefault(
            user_id, {"asr_minutes_used": 0.0, "cleanup_count": 0, "total_neurons": 0.0})
        user["asr_minutes_used"] = user.get("asr_minutes_used", 0.0) + minutes
        user["cleanup_count"] = user.get("cleanup_count", 0) + (1 if is_cleanup else 0)
        user["total_neurons"] = user.get("total_neurons", 0.0) + neurons

    async def try_reserve(self, user_id: str, neurons: float,
                          asr_minutes: float = 0.0, *, is_cleanup: bool = False) -> bool:
        """Atomic check + record. Use this before every cloud call."""
        async with self._lock:
            state = await self._load_locked()
            if not self._allowed(state, user_id, neurons, asr_minutes):
                return False
            self._record_locked(state, user_id, neurons, asr_minutes, is_cleanup)
            await self._save_locked()
            return True

    async def can_use_cloud(self, user_id: str, estimated_neurons: float,
                            estimated_minutes: float = 0.0) -> bool:
        async with self._lock:
            state = await self._load_locked()
            return self._allowed(state, user_id, estimated_neurons, estimated_minutes)

    async def record_usage(self, user_id: str, neurons_used: float,
                           asr_minutes: float = 0.0,
                           *, is_cleanup: Optional[bool] = None) -> None:
        # is_cleanup=None preserves the old inference (0 ASR minutes = cleanup).
        # Pass it explicitly in new code; the inference mislabels 0-min ASR.
        async with self._lock:
            state = await self._load_locked()
            self._record_locked(state, user_id, neurons_used, asr_minutes,
                                asr_minutes == 0 if is_cleanup is None else is_cleanup)
            await self._save_locked()

    async def get_remaining_budget(self) -> float:
        async with self._lock:
            state = await self._load_locked()
            return max(0.0, CLOUDFLARE_DAILY_NEURONS - state.total_neurons_used)

    async def get_user_usage(self, user_id: str) -> dict:
        async with self._lock:
            state = await self._load_locked()
            return dict(state.user_usage.get(user_id, {
                "asr_minutes_used": 0.0, "cleanup_count": 0, "total_neurons": 0.0}))

    async def get_status(self) -> dict:
        async with self._lock:
            state = await self._load_locked()
            return {"date": state.date,
                    "neurons_used": state.total_neurons_used,
                    "neurons_remaining": max(0.0, CLOUDFLARE_DAILY_NEURONS - state.total_neurons_used),
                    "daily_neurons": CLOUDFLARE_DAILY_NEURONS,
                    "per_user_minutes_per_day": PER_USER_CLOUD_MINUTES_PER_DAY,
                    "users_today": len(state.user_usage)}


BUDGET_GUARD = NeuronBudgetGuard()



# ═══════════════════════════════════════════════════════════════════
# AETHER LANES + PRODUCTION GATE (v2.2) — Aether only, classes separate
# from Twin. STT never runs in wllama.
# ═══════════════════════════════════════════════════════════════════
AETHER_LANES = {
    "os_native_verified_offline_only": "OS speech, only after offline verification",
    "onnx_web_sherpa_or_transformers": "ONNX ASR in browser: sherpa-onnx/transformers.js",
    "ggml_whisper_cpp_wasm_or_companion": "ggml Whisper: whisper.cpp WASM or companion",
    "native_aether_companion_or_onnx_export": "native Aether companion, or browser only with verified ONNX export pinned",
}

def aether_production_reasons(m: dict) -> list:
    reasons = []
    if m.get("owner") != "aether": reasons.append("not_aether_owned")
    if m.get("lane") not in AETHER_LANES: reasons.append("no_aether_lane:" + str(m.get("lane")))
    if m.get("model_id") == "os-native":
        if m.get("bench_gate") != "pass": reasons.append("offline_unverified")
        if not m.get("production_enabled"): reasons.append("production_disabled")
        return reasons
    if not m.get("repo"): reasons.append("repo_unpinned")
    if not m.get("revision") or m.get("revision") in ("main", "master", "latest"):
        reasons.append("revision_unpinned")
    files = m.get("files") or []
    if not files:
        reasons.append("files_unpinned")
    else:
        for f in files:
            if not isinstance(f, dict) or not f.get("path") or not str(f.get("url", "")).startswith("https://"):
                reasons.append("file_url_unpinned"); break
            if not _SHA256_RE.match(str(f.get("sha256") or "")):
                reasons.append("file_sha256_unpinned"); break
            if not isinstance(f.get("bytes"), int) or f["bytes"] <= 0:
                reasons.append("file_bytes_unpinned"); break
    if not m.get("resident_peak_mb"): reasons.append("resident_peak_unmeasured")
    if not m.get("license"): reasons.append("license_unverified")
    if m.get("bench_gate") != "pass": reasons.append("bench_not_passed")
    if not m.get("production_enabled"): reasons.append("production_disabled")
    return list(dict.fromkeys(reasons))

def aether_is_production(m: dict) -> bool:
    return not aether_production_reasons(m)

_refresh_locked()

__all__ = [
    "ASR_CLOUD_MODEL", "BUDGET_FILE", "BUDGET_GUARD", "BudgetState",
    "CLEANUP_CLOUD_MODEL", "CLEANUP_EMERGENCY_MODEL", "CLEANUP_FALLBACK_MODEL",
    "CLOUDFLARE_ASR_NEURONS_PER_MINUTE", "CLOUDFLARE_DAILY_NEURONS",
    "DEVICE_TIER", "LANGUAGE_PRIORITY", "LOCAL_MODEL_TIERS", "ModelTier",
    "NeuronBudgetGuard", "PER_USER_CLOUD_MINUTES_PER_DAY",
    "estimate_asr_neurons", "get_model_manifest_json", "select_tier",
    "AETHER_LANES", "aether_production_reasons", "aether_is_production",
    "LOCKED_MODEL_IDS", "TIER_ORDER",
]
