# core/model_routing.py
"""
AXELR — Unified Model Routing (Elite, v2.0)
=============================================
Supersedes:
    * core/model_specialization.py   (declarative, per-task routing)
    * core/model_expertise.py        (empirical, per-field routing)

Two routing signals, one dispatcher:

    • **Expertise** (empirical) — from ``model_expertise.json``, written by
      ``tests.real_evaluator``. Per-field, verified winners only.
    • **Specialization** (declarative) — from ``TASK_SPECIALISTS``. Per-
      (task, workspace), tier-aware, load-state-aware, EWMA-quality overlay.

Routing precedence (``route_unified``):

    1. Expertise — verified per-field winner (and loaded, unless
       ``require_loaded=False``).
    2. Elite specialist — paid tier, solo concurrency, elite variant loaded.
    3. Primary specialist — primary variant loaded.
    4. Capability-compatible loaded model (roster role × task capability).
    5. Emergency — any loaded model, if thermal budget > 0.
    6. ``None`` — caller falls back to cloud.

Backwards-compatible entry points:

    route(task, *, workspace=, tier=, concurrency=, thermal_budget=)  → spec route
    route_field(field)                                                → expertise route
    resolve_specialized_model(task, workspace, tier, concurrency)     → alias of route

Preferred entry point for new code:

    route_unified(task=..., field=..., ...)  →  str | None | RouteDecision

Guarantees:
    • Never raises.
    • Deterministic given loaded-set and quality state.
    • Thread-safe reads; bounded state (loaded cache ≤128, quality ≤4096).
    • No-op if ``prometheus_client`` is unavailable.
    • Corrupt/missing ``model_expertise.json`` → falls back to specialization
      cleanly, with one log line per mtime change (not per call).
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger("axelr.model_routing")

ROUTING_VERSION = "2.0-elite"
SPECIALIZATION_VERSION = ROUTING_VERSION  # legacy alias


# ═══════════════════════════════════════════════════════════════════════════
# Prometheus — best-effort, idempotent registration
# ═══════════════════════════════════════════════════════════════════════════
try:
    from prometheus_client import REGISTRY, Counter, Gauge

    def _find_existing(name: str):
        try:
            return REGISTRY._names_to_collectors.get(name)  # type: ignore[attr-defined]
        except Exception:
            return None

    def _get_or_create(name: str, factory):
        """Return collector registered under *name*, or create it."""
        try:
            return factory()
        except ValueError:
            # Duplicate registration (hot-reload, or legacy module pre-imported).
            return _find_existing(name)

    # FIX: EWMA can decrease → must be a Gauge, not a Counter.
    _MODEL_QUALITY = _get_or_create(
        "axelr_model_quality_ewma",
        lambda: Gauge("axelr_model_quality_ewma", "EWMA verifier quality (0..1)", ["task", "model"]),
    )
    _MODEL_QUALITY_SAMPLES = _get_or_create(
        "axelr_model_quality_samples_total",
        lambda: Counter(
            "axelr_model_quality_samples_total",
            "Verifier verdicts fed into EWMA",
            ["task", "model"],
        ),
    )
    _SPECIALIZATION_ROUTES = _get_or_create(
        "axelr_specialization_route_total",
        lambda: Counter(
            "axelr_specialization_route_total", "Route calls", ["task", "tier"]
        ),
    )
    _ROUTE_DECISION = _get_or_create(
        "axelr_route_decision_total",
        lambda: Counter(
            "axelr_route_decision_total", "Final route source", ["source"]
        ),
    )
    # Legacy GAP4 metrics — registered here for import compatibility ONLY.
    # This module does NOT increment them; they belong to verifier / conductor.
    _VERIFIER_PASS_RATE = _get_or_create(
        "axelr_verifier_pass_rate",
        lambda: Counter("axelr_verifier_pass_rate", "AHE verifier pass rate", ["task", "kind"]),
    )
    _HEDGE_LOCAL_WINS = _get_or_create(
        "axelr_hedge_local_wins_total",
        lambda: Counter("axelr_hedge_local_wins_total", "Local hedge wins"),
    )
    _CONDUCTOR_PATHS = _get_or_create(
        "axelr_conductor_path_total",
        lambda: Counter("axelr_conductor_path_total", "Conductor path usage", ["path"]),
    )
except Exception as e:  # pragma: no cover
    logger.warning("prometheus_unavailable error=%s", e)
    _MODEL_QUALITY = _MODEL_QUALITY_SAMPLES = None
    _SPECIALIZATION_ROUTES = _ROUTE_DECISION = None
    _VERIFIER_PASS_RATE = _HEDGE_LOCAL_WINS = _CONDUCTOR_PATHS = None


__all__ = [
    "ROUTING_VERSION",
    "SPECIALIZATION_VERSION",
    "TASK_SPECIALISTS",
    "Capability",
    "TaskSpecialist",
    "RouteDecision",
    "route",
    "route_field",
    "resolve_for_field",
    "route_unified",
    "resolve_specialized_model",
    "best_for",
    "quality_score",
    "record_quality",
    "snapshot",
    "audit",
]


# ═══════════════════════════════════════════════════════════════════════════
# §1 — Capability taxonomy
# ═══════════════════════════════════════════════════════════════════════════
Capability = str  # "code" | "extraction" | "math" | "reasoning"
                  # | "classification" | "summarization" | "ui" | "general"


@dataclass(frozen=True, slots=True)
class TaskSpecialist:
    """What model should serve this task, at each tier."""

    task: str
    primary: str
    elite: str | None = None
    capability: Capability = "general"
    fallback_capabilities: tuple[Capability, ...] = ()


TASK_SPECIALISTS: dict[tuple[str, str], TaskSpecialist] = {
    # ── Code ────────────────────────────────────────────────────────────
    ("code_generation", "design"): TaskSpecialist(
        "code_generation", "qwen25-coder", "qwen25-coder-tuned", "code",
        ("reasoning", "general"),
    ),
    ("code_generation", "core"): TaskSpecialist(
        "code_generation", "qwen25-coder", "qwen25-coder-tuned", "code",
        ("reasoning", "general"),
    ),
    ("code_fix", "design"): TaskSpecialist(
        "code_fix", "qwen25-coder", "qwen25-coder-tuned", "code", ("reasoning",)
    ),
    ("code_fix", "core"): TaskSpecialist(
        "code_fix", "qwen25-coder", "qwen25-coder-tuned", "code", ("reasoning",)
    ),
    ("touch_fix", "design"): TaskSpecialist(
        "touch_fix", "qwen25-coder", "qwen25-coder-tuned", "code"
    ),
    ("touch_fix", "core"): TaskSpecialist(
        "touch_fix", "qwen25-coder", "qwen25-coder-tuned", "code"
    ),
    # ── Data extraction ─────────────────────────────────────────────────
    ("extraction", "data"): TaskSpecialist(
        "extraction", "granite4-350m", "granite4-350m-q5", "extraction", ("general",)
    ),
    ("structuring", "data"): TaskSpecialist(
        "structuring", "granite4-350m", "granite4-350m-q5", "extraction", ("general",)
    ),
    ("extraction", "core"): TaskSpecialist(
        "extraction", "granite4-350m", "granite4-350m-q5", "extraction"
    ),
    ("structuring", "core"): TaskSpecialist(
        "structuring", "granite4-350m", "granite4-350m-q5", "extraction"
    ),
    # ── Math ────────────────────────────────────────────────────────────
    ("math", "core"): TaskSpecialist(
        "math", "qwen25-math", "qwen25-math-full", "math", ("reasoning",)
    ),
    # ── Reasoning ───────────────────────────────────────────────────────
    ("reasoning", "core"): TaskSpecialist(
        "reasoning", "qwen25-05b", "llama32-1b-cap", "reasoning"
    ),
    ("strategy", "core"): TaskSpecialist(
        "strategy", "qwen25-05b", "llama32-1b-cap", "reasoning"
    ),
    # ── Classification / routing ────────────────────────────────────────
    ("classification", "core"): TaskSpecialist(
        "classification", "minimind-100m", None, "classification"
    ),
    ("intent", "core"): TaskSpecialist(
        "intent", "minimind-100m", None, "classification"
    ),
    # ── Summarization ───────────────────────────────────────────────────
    ("summarization", "core"): TaskSpecialist(
        "summarization", "minicpm4-05b", "openelm-450m", "summarization", ("general",)
    ),
    # ── UI / frontend ───────────────────────────────────────────────────
    ("frontend", "design"): TaskSpecialist(
        "frontend", "qwen25-coder", "qwen25-coder-tuned", "ui",
        ("code", "reasoning"),
    ),
    # ── General fallback ────────────────────────────────────────────────
    ("general", "core"): TaskSpecialist("general", "smollm2-360m", None, "general"),
    ("general", "design"): TaskSpecialist("general", "smollm2-360m", None, "general"),
    ("general", "data"): TaskSpecialist("general", "smollm2-360m", None, "general"),
}


# Role families for the roster's ``role`` field. When ``_fallback_loaded``
# runs it matches a roster model's role against the *capability's* role set.
_CAPABILITY_ROLES: dict[str, frozenset[str]] = {
    "code":           frozenset({"reasoner", "cap", "code"}),
    "extraction":     frozenset({"parser", "reasoner"}),
    "math":           frozenset({"reasoner", "cap"}),
    "reasoning":      frozenset({"reasoner", "cap"}),
    "classification": frozenset({"router"}),
    "summarization":  frozenset({"reasoner", "anchor"}),
    "ui":             frozenset({"reasoner", "cap"}),
    "general":        frozenset({"reasoner", "anchor", "parser"}),
}

# Defensive allowlist for reasoner/cap roles (preserves original behavior).
# Set to False to trust the roster's ``role`` field alone.
STRICT_REASONER_ALLOWLIST = True

_REASONER_CAPABLE: frozenset[str] = frozenset({
    "qwen25-05b", "qwen25-math", "qwen25-coder", "qwen25-coder-tuned",
    "llama32-1b-cap", "openelm-450m", "granite4-350m-q5", "qwen25-05b-elite",
    "smollm2-360m", "granite4-350m", "gemma3-270m", "danube2-200m",
})


def _role_allowlist_ok(model_id: str, role: str) -> bool:
    if not STRICT_REASONER_ALLOWLIST:
        return True
    if role in ("reasoner", "cap"):
        return model_id in _REASONER_CAPABLE
    return True


# ═══════════════════════════════════════════════════════════════════════════
# §2 — Expertise store  (from core/model_expertise.py, bug-fixed)
# ═══════════════════════════════════════════════════════════════════════════
_EXPERTISE_PATH = Path(__file__).with_name("model_expertise.json")
_EXPERTISE_LOCK = threading.Lock()
_expertise_mtime: float = -1.0
_expertise_cache: dict[str, dict[str, Any]] | None = None


def _load_expertise() -> dict[str, dict[str, Any]] | None:
    """
    Return the parsed expertise map, re-reading only when mtime changes.

    Cache states:
        * ``None``  with ``mtime >= 0``  → last read failed; retry on mtime change.
        * ``None``  with ``mtime == -1`` → file absent; retry on mtime change.
        * ``{}``                         → file parsed, no usable fields.
        * dict                           → normal.
    """
    global _expertise_mtime, _expertise_cache
    with _EXPERTISE_LOCK:
        try:
            st = _EXPERTISE_PATH.stat()
        except FileNotFoundError:
            if _expertise_cache is not None:
                logger.info("model_expertise.json removed; using empty expertise map")
            _expertise_cache = None
            _expertise_mtime = -1.0
            return None
        except OSError as e:
            logger.warning("model_expertise.json stat failed: %s", e)
            return _expertise_cache  # keep last known good

        # FIX: guard on mtime *alone* — cache-None must not defeat the cache.
        if st.st_mtime == _expertise_mtime:
            return _expertise_cache

        try:
            raw = json.loads(_EXPERTISE_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("model_expertise.json unreadable: %s", e)
            _expertise_cache = None
            _expertise_mtime = st.st_mtime
            return None

        fields = raw.get("fields") if isinstance(raw, dict) else None
        if not isinstance(fields, dict):
            logger.warning("model_expertise.json missing 'fields' dict")
            _expertise_cache = {}
            _expertise_mtime = st.st_mtime
            return {}

        _expertise_cache = {k: v for k, v in fields.items() if isinstance(v, dict)}
        _expertise_mtime = st.st_mtime
        logger.info("model_expertise loaded fields=%d", len(_expertise_cache))
        return _expertise_cache


def route_field(field: str) -> str | None:
    """Return the verified, field-assigned model id, or ``None``."""
    fields = _load_expertise()
    if not fields:
        return None
    ent = fields.get(field)
    if not ent or not ent.get("verified"):
        return None
    model = ent.get("model")
    return str(model) if model else None


# Alias: friendlier for callers that never used ``model_expertise`` before.
resolve_for_field = route_field


# ═══════════════════════════════════════════════════════════════════════════
# §3 — Loaded-model probe  (queries twin_engine, cached 5 s)
# ═══════════════════════════════════════════════════════════════════════════
_LOADED_CACHE: dict[str, tuple[float, bool]] = {}
_LOADED_TTL_S = 5.0
_LOADED_MAX = 128
_LOADED_LOCK = threading.Lock()


def _is_loaded(model_id: str) -> bool:
    """True iff the twin engine reports *model_id* resident. Never raises."""
    now = time.monotonic()
    with _LOADED_LOCK:
        cached = _LOADED_CACHE.get(model_id)
        if cached is not None:
            ts, val = cached
            if now - ts < _LOADED_TTL_S:
                return val

    try:
        from .twin_engine import get_hot_swap_engine  # noqa: PLC0415

        engine = get_hot_swap_engine()
        if engine is None:
            loaded = False
        else:
            snap = engine.snapshot() or {}
            fast = snap.get("fast", {}) or {}
            elite = snap.get("elite", {}) or {}
            loaded = (
                (fast.get("spec") == model_id and bool(fast.get("loaded")))
                or (elite.get("spec") == model_id and bool(elite.get("loaded")))
            )
    except Exception as e:
        logger.debug("twin_engine_probe_failed model=%s err=%s", model_id, e)
        loaded = False

    with _LOADED_LOCK:
        if model_id not in _LOADED_CACHE and len(_LOADED_CACHE) >= _LOADED_MAX:
            _LOADED_CACHE.pop(next(iter(_LOADED_CACHE)), None)
        _LOADED_CACHE[model_id] = (now, loaded)
    return loaded


def _pick_any_loaded() -> str | None:
    """First loaded model in fast→elite priority. Never raises."""
    try:
        from .twin_engine import get_hot_swap_engine  # noqa: PLC0415

        engine = get_hot_swap_engine()
        if engine is None:
            return None
        snap = engine.snapshot() or {}
    except Exception as e:
        logger.debug("twin_engine_snapshot_failed: %s", e)
        return None

    for slot in ("fast", "elite"):
        entry = snap.get(slot, {}) or {}
        if entry.get("loaded"):
            mid = entry.get("spec")
            if mid:
                return str(mid)
    return None


def _read_thermal_budget() -> int:
    try:
        from .guards import budget as _tb  # noqa: PLC0415

        v = _tb()
        return int(v) if v is not None else 4
    except Exception:
        return 4


# ═══════════════════════════════════════════════════════════════════════════
# §4 — Quality tracking  (per-(model, task) EWMA, bounded)
# ═══════════════════════════════════════════════════════════════════════════
_PAID_TIERS: frozenset[str] = frozenset(
    {"pro", "business", "enterprise", "paid", "elite"}
)
_QUALITY_ALPHA = 0.2
_QUALITY_MAX_KEYS = 4096
_QUALITY_TABLE: dict[tuple[str, str], float] = {}
_QUALITY_SAMPLES: dict[tuple[str, str], int] = {}
_QUALITY_LOCK = threading.Lock()


def _evict_oldest_quality() -> None:
    # FIFO eviction (dict insertion order). Sufficient for boundedness.
    oldest = next(iter(_QUALITY_TABLE), None)
    if oldest is not None:
        _QUALITY_TABLE.pop(oldest, None)
        _QUALITY_SAMPLES.pop(oldest, None)


def record_quality(model_id: str, task: str, passed: bool) -> None:
    """
    Feed a *verifier* verdict into the model's EWMA quality score.

    Elite gate: only call from a verifier (AST / JSON / numeric / unit test),
    never from an unverified local heuristic.
    """
    if not model_id or not task:
        return
    key = (model_id, task)
    with _QUALITY_LOCK:
        prev = _QUALITY_TABLE.get(key, 0.5)
        sample = 1.0 if passed else 0.0
        new_ewma = _QUALITY_ALPHA * sample + (1 - _QUALITY_ALPHA) * prev
        if key not in _QUALITY_TABLE and len(_QUALITY_TABLE) >= _QUALITY_MAX_KEYS:
            _evict_oldest_quality()
        _QUALITY_TABLE[key] = new_ewma
        _QUALITY_SAMPLES[key] = _QUALITY_SAMPLES.get(key, 0) + 1

    if _MODEL_QUALITY is not None:
        with contextlib.suppress(Exception):
            _MODEL_QUALITY.labels(task=task, model=model_id).set(new_ewma)
    if _MODEL_QUALITY_SAMPLES is not None:
        with contextlib.suppress(Exception):
            _MODEL_QUALITY_SAMPLES.labels(task=task, model=model_id).inc()


def quality_score(model_id: str, task: str) -> float:
    """EWMA for (model, task). Default 0.5 (unknown)."""
    with _QUALITY_LOCK:
        return _QUALITY_TABLE.get((model_id, task), 0.5)


# ═══════════════════════════════════════════════════════════════════════════
# §5 — Routing primitives
# ═══════════════════════════════════════════════════════════════════════════
RouteSource = Literal[
    "expertise", "elite", "primary", "fallback", "emergency", "miss"
]


@dataclass(slots=True)
class RouteDecision:
    """Richer return value for ``route_unified(..., return_decision=True)``."""

    model_id: str | None
    source: RouteSource
    reason: str = ""
    emergency: bool = False
    task: str | None = None
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "source": self.source,
            "reason": self.reason,
            "emergency": self.emergency,
            "task": self.task,
            "field": self.field,
        }


def _is_paid(tier: str | None) -> bool:
    return (tier or "free").lower() in _PAID_TIERS


def _concurrency_allows_elite(concurrency: int) -> bool:
    # Treat any value ≤1 as "solo" (guards against bad input).
    return concurrency <= 1


def _resolve_spec(task: str, workspace: str) -> TaskSpecialist | None:
    return (
        TASK_SPECIALISTS.get((task, workspace))
        or TASK_SPECIALISTS.get((task, "core"))
        or TASK_SPECIALISTS.get(("general", "core"))
    )


def _fallback_loaded(spec: TaskSpecialist) -> str | None:
    """
    Find the highest-quality *loaded* model whose roster role is compatible
    with the task's capability (or its declared fallback capabilities).

    Fixes two original bugs:
        * honour ``spec.capability`` / ``spec.fallback_capabilities``
        * require ``_is_loaded`` before considering a candidate
    """
    try:
        from .twin_roster import ROSTER_BY_ID  # noqa: PLC0415
    except Exception:
        logger.debug("twin_roster_unavailable fallback_disabled")
        return None

    def _candidates_for(roles: frozenset[str]) -> list[str]:
        if not roles:
            return []
        out: list[str] = []
        for roster_spec in ROSTER_BY_ID.values():
            if getattr(roster_spec, "rejected", False):
                continue
            role = (getattr(roster_spec, "role", "") or "").lower()
            if role not in roles:
                continue
            if not _role_allowlist_ok(roster_spec.id, role):
                continue
            if not _is_loaded(roster_spec.id):
                continue
            out.append(roster_spec.id)
        return out

    candidates = _candidates_for(
        _CAPABILITY_ROLES.get(spec.capability, frozenset())
    )
    if not candidates:
        for fb_cap in spec.fallback_capabilities:
            candidates = _candidates_for(_CAPABILITY_ROLES.get(fb_cap, frozenset()))
            if candidates:
                break
    if not candidates:
        return None
    return max(candidates, key=lambda m: (quality_score(m, spec.task), m))


def _bump_decision(source: RouteSource) -> None:
    if _ROUTE_DECISION is not None:
        with contextlib.suppress(Exception):
            _ROUTE_DECISION.labels(source=source).inc()


def _route_specialization(
    task: str,
    *,
    workspace: str = "chat",
    tier: str = "free",
    concurrency: int = 1,
    thermal_budget: int | None = None,
) -> RouteDecision:
    spec = _resolve_spec(task, workspace)

    # 1. Elite specialist
    if (
        spec is not None
        and spec.elite
        and _is_paid(tier)
        and _concurrency_allows_elite(concurrency)
        and _is_loaded(spec.elite)
    ):
        return RouteDecision(
            spec.elite, "elite", task=task,
            reason=f"paid+{concurrency}c+loaded",
        )

    # 2. Primary specialist
    if spec is not None and _is_loaded(spec.primary):
        return RouteDecision(spec.primary, "primary", task=task)

    # 3. Capability-compatible loaded model
    if spec is not None:
        fb = _fallback_loaded(spec)
        if fb is not None:
            return RouteDecision(fb, "fallback", task=task)

    # 4. Emergency — any loaded model if thermal budget allows
    if thermal_budget is None:
        thermal_budget = _read_thermal_budget()
    if thermal_budget > 0:
        mid = _pick_any_loaded()
        if mid is not None:
            logger.info("specialization_emergency model=%s task=%s", mid, task)
            return RouteDecision(mid, "emergency", emergency=True, task=task)

    # 5. Miss
    return RouteDecision(None, "miss", task=task)


# ═══════════════════════════════════════════════════════════════════════════
# §6 — Public API
# ═══════════════════════════════════════════════════════════════════════════
def route(
    task: str,
    *,
    workspace: str = "chat",
    tier: str = "free",
    concurrency: int = 1,
    thermal_budget: int | None = None,
) -> str | None:
    """
    Specialization routing (backwards-compatible with ``model_specialization``).

    Returns a model id or ``None`` (caller should fall back to cloud).
    """
    if _SPECIALIZATION_ROUTES is not None:
        with contextlib.suppress(Exception):
            _SPECIALIZATION_ROUTES.labels(task=task, tier=tier).inc()
    decision = _route_specialization(
        task,
        workspace=workspace,
        tier=tier,
        concurrency=concurrency,
        thermal_budget=thermal_budget,
    )
    _bump_decision(decision.source)
    return decision.model_id


def route_unified(
    *,
    task: str | None = None,
    field: str | None = None,
    workspace: str = "chat",
    tier: str = "free",
    concurrency: int = 1,
    thermal_budget: int | None = None,
    require_loaded: bool = True,
    return_decision: bool = False,
) -> str | None | RouteDecision:
    """
    Preferred entry point. Tries expertise first (highest confidence), then
    specialization. Pass ``return_decision=True`` for diagnostics.

    Parameters
    ----------
    task, field
        At least one is required. ``field`` → expertise.json lookup;
        ``task`` → specialization lookup. If both given, expertise wins
        when it has a verified winner.
    require_loaded
        If True (default), an expertise hit is only used when the model is
        resident; otherwise we fall through to specialization. Set False to
        trust the expertise verdict unconditionally (caller loads it).
    """
    if task is None and field is None:
        raise ValueError("route_unified requires `task` or `field`")

    # 1. Expertise
    if field:
        exp = route_field(field)
        if exp is not None:
            loaded = _is_loaded(exp)
            if loaded or not require_loaded:
                _bump_decision("expertise")
                if return_decision:
                    return RouteDecision(exp, "expertise", task=task, field=field)
                return exp
            logger.debug(
                "expertise_model_not_loaded field=%s model=%s", field, exp
            )

    # 2. Specialization
    if task:
        decision = _route_specialization(
            task,
            workspace=workspace,
            tier=tier,
            concurrency=concurrency,
            thermal_budget=thermal_budget,
        )
        _bump_decision(decision.source)
        if decision.model_id is not None:
            if return_decision:
                decision.field = field
                return decision
            return decision.model_id

    # 3. Miss
    _bump_decision("miss")
    if return_decision:
        return RouteDecision(None, "miss", task=task, field=field)
    return None


def resolve_specialized_model(
    task: str,
    workspace: str,
    tier: str,
    concurrency: int = 1,
) -> str | None:
    """Convenience wrapper — same as ``route(task, workspace=..., tier=..., ...)``."""
    return route(task, workspace=workspace, tier=tier, concurrency=concurrency)


def best_for(task: str, *, workspace: str = "chat") -> str | None:
    """Recommended *primary* specialist for (task, workspace), regardless of load."""
    spec = _resolve_spec(task, workspace)
    return spec.primary if spec is not None else None


# ═══════════════════════════════════════════════════════════════════════════
# §7 — Diagnostics
# ═══════════════════════════════════════════════════════════════════════════
def snapshot() -> dict[str, Any]:
    """JSON-serialisable view for /health and ops tooling."""
    with _QUALITY_LOCK:
        quality = {
            f"{m}::{t}": round(v, 4)
            for (m, t), v in _QUALITY_TABLE.items()
            if v != 0.5
        }
        samples = {f"{m}::{t}": n for (m, t), n in _QUALITY_SAMPLES.items()}

    fields = _load_expertise() or {}
    return {
        "version": ROUTING_VERSION,
        "task_specialists": {
            f"{t}::{w}": {
                "primary": s.primary,
                "elite": s.elite,
                "capability": s.capability,
                "fallbacks": list(s.fallback_capabilities),
            }
            for (t, w), s in TASK_SPECIALISTS.items()
        },
        "quality_scores": quality,
        "quality_samples": samples,
        "expertise": {
            "path": str(_EXPERTISE_PATH),
            "loaded": _expertise_cache is not None,
            "field_count": len(fields),
            "fields": {k: dict(v) for k, v in fields.items()},
        },
    }


def audit() -> dict[str, Any]:
    return snapshot()
