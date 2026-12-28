# core/twin_roster.py
"""
AXELR Twin — companion GGUF candidate roster v2.2
==================================================
Twin classes are ONLY the architecture pack classes:

    1A 160MB · 1B 300MB · 1C 460MB · 2A 750MB · 2B 1080MB
    3A 1850MB · 3B 2650MB · 4A 3900MB · 4B 5400MB
    5A 10500MB · 5B 20000MB · 5C 65536MB

Nano/Feather/Spark/Prime/Apex/Master are Aether STT tiers. They are
not Twin classes and must never be used here.

Class basis is total download pack ceiling. Resident peak is a
separate device gate: resident <= 0.70 * available RAM. A listed
legacy candidate is downloadable/runnable only when its exact HF
repo+file is known; production additionally requires immutable
revision + bytes/SHA-256 + licence + measured resident + bench pass.

This roster is the llama.cpp companion candidate set. The full Twin
catalog (all niches/lanes) lives in axelr_model_registry.json.
STT is owned by Aether; Twin calls Aether only.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from typing import Iterable, Literal, Optional

Tier = Literal[1, 2, 3, 4, 5, 6, 7]
Category = Literal["1A","1B","1C","2A","2B","3A","3B","4A","4B","5A","5B","5C"]
TWIN_CLASSES_MB: dict[str,int] = {"1A":160,"1B":300,"1C":460,"2A":750,"2B":1080,"3A":1850,"3B":2650,"4A":3900,"4B":5400,"5A":10500,"5B":20000,"5C":65536}
CLASS_ORDER: tuple[str,...] = tuple(TWIN_CLASSES_MB)
PLAN_MAX_CLASS: dict[str,str] = {"guest":"2B","free":"2B","pro":"3B","business":"4B","enterprise":"5C"}
GRADE_MAX_CLASS: dict[str,str] = {"C":"2B","B":"3B","A":"4B","S":"5C"}

def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default

MAX_RESIDENT_MB: int = _env_int("AXELR_SERVER_RESIDENT_MB", 0, 0, 1_000_000)

def class_for_pack_mb(mb: float) -> Category:
    for code, ceiling in TWIN_CLASSES_MB.items():
        if mb <= ceiling:
            return code  # type: ignore[return-value]
    return "5C"

def class_for_mb(mb: float) -> Category:
    """Legacy name. Input is download pack MB, never resident MB."""
    return class_for_pack_mb(mb)

def class_index(code: str) -> int:
    return CLASS_ORDER.index(str(code).upper()) if str(code).upper() in CLASS_ORDER else -1

@dataclass(frozen=True)
class ModelSpec:
    id: str
    name: str
    tier: Tier
    file: str
    ctx: int
    max_out: int
    weights_mb: int
    cache_mb: int
    role: str
    latency_tps: tuple[int, int]
    category: Category = "2B"
    requires_solo: bool = False
    rejected: bool = False
    universal: bool = False
    # Candidate metadata only. Listing here never enables production.
    lane: str = "companion_llama_cpp_gguf"
    download_mb: int = 0
    repo: str = ""
    revision: str = ""
    architecture: str = "unknown"
    chat_template: str = "unknown"
    verified: bool = False

    @property
    def total_mb(self) -> int:
        return self.weights_mb + self.cache_mb

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", self.id or ""):
            raise ValueError("bad model id: %r" % (self.id,))
        if not self.file or self.file.startswith("/") or ".." in self.file.split("/") or not self.file.lower().endswith(".gguf"):
            raise ValueError("model file must be a safe relative .gguf path: %r" % (self.file,))
        if self.ctx <= 0 or self.max_out <= 0 or self.max_out > self.ctx:
            raise ValueError("bad ctx/max_out for %s" % self.id)
        if not self.rejected and (self.weights_mb <= 0 or self.cache_mb < 0):
            raise ValueError("bad resident MB for %s" % self.id)
        if len(self.latency_tps) != 2 or self.latency_tps[0] < 0 or self.latency_tps[1] < self.latency_tps[0]:
            raise ValueError("bad latency range for %s" % self.id)
        # Twin class derives from download pack MB. Legacy roster lines
        # have no download_mb, so weights_mb is the pack estimate.
        if not self.rejected:
            pack_mb = self.download_mb or self.weights_mb
            object.__setattr__(self, "download_mb", int(pack_mb))
            object.__setattr__(self, "category", class_for_pack_mb(pack_mb))


# ── Plan → allowed Twin classes ─────────────────────────────────────
def classes_up_to(max_class: str) -> tuple[Category, ...]:
    idx = class_index(max_class)
    return CLASS_ORDER[:idx+1] if idx >= 0 else ("1A","1B","1C","2A","2B")  # type: ignore[return-value]

TIER_CATEGORIES: dict[str, tuple[Category, ...]] = {plan: classes_up_to(mx) for plan, mx in PLAN_MAX_CLASS.items()}
PLAN_CATEGORIES = TIER_CATEGORIES

def tier_allows(tier: str, category: Category) -> bool:
    return str(category).upper() in TIER_CATEGORIES.get((tier or "free").strip().lower(), TIER_CATEGORIES["free"])


# ═══════════════════════════════════════════════════════════════════════
# Roster — category is recomputed from pack MB at import.
# requires_solo is concurrency only; it never changes class.
# ═══════════════════════════════════════════════════════════════════════
MODEL_ROSTER: tuple[ModelSpec, ...] = (
    # ── Legacy companion candidates, classed by pack MB at import ──
    ModelSpec("tinystories-8m",   "TinyStories-8M (Q8_0)",        1, "tinystories-8m-q8_0.gguf",       1024, 128,   10,  2, "router",  (140, 180), "2B"),
    ModelSpec("tinybert-6l",      "TinyBERT-6L-768D (encoder)",     1, "tinybert-6l-768d-fp16.gguf",     1024, 128,   28,  4, "router",  ( 80,  95), "2B"),
    ModelSpec("tinystories-33m",  "TinyStories-33M (Q8_0)",        1, "tinystories-33m-q8_0.gguf",      1024, 128,   35,  4, "router",  ( 90, 120), "2B"),
    ModelSpec("pythia-70m-q4",    "Pythia-70M (Q4_K_M)",           1, "pythia-70m-q4_k_m.gguf",         1024, 128,   45,  4, "router",  ( 80, 100), "2B"),
    ModelSpec("flan-t5-small",    "FLAN-T5-Small",                 2, "flan-t5-small-q4_k_m.gguf",      1024, 256,   48, 16, "anchor",  ( 35,  42), "2B"),
    ModelSpec("cerebras-111m",    "Cerebras-GPT-111M",             1, "cerebras-gpt-111m-q4_k_m.gguf",  1024, 128,   60,  8, "router",  ( 55,  65), "2B"),
    ModelSpec("mamba-130m",       "Mamba-130M",                    1, "mamba-130m-q4_k_m.gguf",         1024, 128,   65,  4, "router",  ( 50,  60), "2B"),
    ModelSpec("minimind-100m",    "MiniMind-Text-100M",            1, "minimind-text-100m-q4_k_m.gguf",  512, 128,   70,  8, "router",  ( 60,  70), "2B"),
    ModelSpec("opt-125m-q4",      "Facebook OPT-125M (Q4_K_M)",    1, "opt-125m-q4_k_m.gguf",           1024, 128,   75,  8, "router",  ( 65,  80), "2B"),
    ModelSpec("mobilellm-125m",   "Meta MobileLLM-125M",           1, "mobilellm-125m-q4_k_m.gguf",      512, 128,   75, 10, "router",  ( 48,  58), "2B"),
    ModelSpec("smollm2-135m",     "SmolLM2-135M-Instruct",         1, "smollm2-135m-instruct-q4_k_m.gguf", 512, 128, 85, 12, "router",  ( 45,  55), "2B"),
    ModelSpec("smollm2-135m-q5",  "SmolLM2-135M-Instruct (Q5_K_M)",2, "smollm2-135m-instruct-q5_k_m.gguf",1024, 256,  100, 12, "anchor",  ( 42,  52), "2B"),
    ModelSpec("pythia-160m-q4",   "Pythia-160M (Q4_K_M)",          2, "pythia-160m-q4_k_m.gguf",        1024, 128,   95, 10, "anchor",  ( 55,  70), "2B"),
    ModelSpec("danube2-200m",     "H2O-Danube2-0.2B",              1, "danube2-0.2b-q4_k_m.gguf",        512, 128,  130, 16, "router",  ( 38,  45), "2B"),
    ModelSpec("openelm-270m",     "Apple OpenELM-270M-Instruct",   3, "openelm-270m-instruct-q4_k_m.gguf",1024,256,  145, 20, "parser",  ( 30,  36), "2B"),
    ModelSpec("openelm-270m-q5",  "Apple OpenELM-270M (Q5_K_M)",   3, "openelm-270m-instruct-q5_k_m.gguf",1024,256,  175, 20, "parser",  ( 32,  38), "2B"),
    ModelSpec("microllama-300m",  "MicroLlama-300M",               3, "microllama-300m-q4_k_m.gguf",    1024, 256,  165, 24, "parser",  ( 30,  36), "2B"),
    ModelSpec("gemma3-270m",      "Gemma-3-270M-IT",               3, "gemma-3-270m-it-q4_k_m.gguf",     512, 256,  165, 28, "parser",  ( 32,  38), "2B"),
    ModelSpec("gemma3-270m-fn",   "Gemma-3-270M-IT (Functional)",  4, "gemma-3-270m-it-fn-q4_k_m.gguf",  512, 256,  165, 28, "reasoner",( 32,  38), "2B"),
    ModelSpec("opt-350m",         "Facebook OPT-350M",             3, "opt-350m-q4_k_m.gguf",           1024, 256,  180, 24, "parser",  ( 28,  34), "2B"),
    ModelSpec("mobilellm-350m-q3","MobileLLM-350M (Q3_K_S)",       3, "mobilellm-350m-q3_k_s.gguf",     1024, 256,  190, 24, "parser",  ( 30,  36), "2B"),
    ModelSpec("sutra-350m",       "Sutra-Instruct-350M",           3, "sutra-instruct-350m-q4_k_m.gguf",1024, 256,  195, 24, "parser",  ( 28,  34), "2B"),
    ModelSpec("pythia-410m-q3",   "Pythia-410M-Deduped (Q3_K_M)",  3, "pythia-410m-deduped-q3_k_m.gguf",1024, 256,  195, 24, "parser",  ( 28,  34), "2B"),
    ModelSpec("vaayu-base",       "Vaayu-Base",                    4, "vaayu-base-q4_k_m.gguf",         4096, 256,  220,  0, "reasoner",( 25,  30), "2B"),
    ModelSpec("falcon-h1-500m",   "Falcon-H1-0.5B-Instruct",       2, "falcon-h1-0.5b-iq3_m.gguf",       512, 256,  210, 12, "anchor",  ( 26,  32), "2B"),
    ModelSpec("lfm2-350m",        "Liquid AI LFM2.5-350M",         2, "lfm2.5-350m-q4_k_m.gguf",         512, 256,  220,  4, "anchor",  ( 28,  34), "2B"),
    ModelSpec("granite4-350m",    "Granite-4.0-350M",              3, "granite-4.0-350m-q4_k_m.gguf",    512, 256,  210, 24, "parser",  ( 26,  32), "2B"),
    ModelSpec("mobilellm-350m",   "MobileLLM-350M",                4, "mobilellm-350m-q4_k_m.gguf",      512, 256,  210, 24, "reasoner",( 26,  30), "2B"),
    ModelSpec("pythia-410m",      "Pythia-410M-Deduped-Chat",      4, "pythia-410m-deduped-chat-q4_k_m.gguf",1024,256,210,24,"reasoner",( 26,  32), "2B"),
    ModelSpec("qwen25-coder",     "Qwen2.5-Coder-0.5B-Instruct",   4, "qwen2.5-coder-0.5b-iq3_m.gguf",   512, 256,  195, 40, "reasoner",( 22,  26), "2B"),
    ModelSpec("smollm2-360m",     "SmolLM2-360M-Instruct",         3, "smollm2-360m-instruct-q4_k_m.gguf",512,256,  210, 26, "parser",  ( 28,  34), "2B"),
    ModelSpec("qwen25-05b",       "Qwen2.5-0.5B-Instruct",         4, "qwen2.5-0.5b-instruct-iq3_m.gguf", 512, 256,  210, 30, "reasoner",( 22,  26), "2B"),
    ModelSpec("qwen25-math",      "Qwen2.5-Math-0.5B-Instruct",    4, "qwen2.5-math-0.5b-iq3_m.gguf",    512, 256,  210, 30, "reasoner",( 22,  26), "2B"),
    ModelSpec("danube3-500m",     "H2O-Danube3-500M-Chat",         4, "danube3-500m-iq3_m.gguf",         512, 256,  210, 34, "reasoner",( 22,  26), "2B"),
    ModelSpec("qwen25-05b-q3",    "Qwen2.5-0.5B-Instruct (Q3_K_S)",3, "qwen2.5-0.5b-instruct-q3_k_s.gguf",1024,256,  220, 30, "parser",  ( 28,  34), "2B"),
    ModelSpec("rwkv7-430m",       "RWKV-7-World-430M",             2, "rwkv7-world-430m-q4_k_m.gguf",    512, 256,  260,  2, "anchor",  ( 25,  30), "2B"),
    ModelSpec("mobillama-05b",    "MobiLlama-0.5B-Instruct",       4, "mobillama-0.5b-q4_k_m.gguf",      512, 256,  230, 32, "reasoner",( 22,  27), "2B"),
    ModelSpec("instructlm-500m",  "InstructLM-500M",               4, "instructlm-500m-iq3_m.gguf",      512, 256,  230, 36, "reasoner",( 21,  25), "2B"),
    ModelSpec("minicpm4-05b",     "MiniCPM4-0.5B",                 4, "minicpm4-0.5b-q4_k_m.gguf",       512, 256,  240, 36, "reasoner",( 20,  25), "2B"),
    ModelSpec("atlas-coder-05b",  "Atlas-Coder-2-0.5B",            4, "atlas-coder-2-0.5b-q4_k_m.gguf", 1024, 256,  260, 40, "reasoner",( 22,  26), "2B"),
    ModelSpec("hunyuan-05b",      "Tencent Hunyuan-0.5B-Instruct", 4, "hunyuan-0.5b-instruct-q4_k_m.gguf",1024,256, 300, 40, "reasoner",( 22,  26), "2B"),
    ModelSpec("nenque-mot-0.6b",  "Nenque-MoT-0.6B",               4, "nenque-mot-0.6b-q4_k_m.gguf",    4096, 256,  397,  0, "reasoner",( 20,  25), "2B"),
    ModelSpec("vaayu-large",      "Vaayu-Large",                   4, "vaayu-large-q4_k_m.gguf",        4096, 256,  400,  0, "reasoner",( 20,  25), "2B"),

    # ── Larger legacy companion candidates ──
    ModelSpec("tinylm-11b",       "TinyLlama-1.1B-Chat",           4, "tinyllama-1.1b-chat-q4_k_m.gguf", 2048, 512,  670, 40, "reasoner",( 18,  24), "3B"),
    ModelSpec("qwen25-15b",       "Qwen2.5-1.5B-Instruct",         4, "qwen2.5-1.5b-instruct-q4_k_m.gguf",2048, 512, 1050, 64, "reasoner",( 16,  22), "3B"),
    ModelSpec("stablelm-16b",     "StableLM-2-1.6B",               4, "stablelm-2-1.6b-q4_k_m.gguf",    2048, 512, 1150, 64, "reasoner",( 16,  21), "3B"),
    ModelSpec("smollm2-17b",      "SmolLM2-1.7B-Instruct",         4, "smollm2-1.7b-instruct-q4_k_m.gguf",2048, 512, 1200, 64, "reasoner",( 15,  20), "3B"),

    # ── Solo legacy companion candidates ──
    ModelSpec("litevit5",         "LiteViT5",                      5, "litevit5-q4_k_m.gguf",           4096, 512,  250,  0, "cap",     ( 15,  20), "4B", requires_solo=True),
    ModelSpec("rwkv6-1b",         "RWKV-v6-World-1B",              5, "rwkv6-world-1b-iq2_xxs.gguf",    512, 128,  258, 40, "cap",     ( 16,  20), "4B", requires_solo=True),
    ModelSpec("danube3-1b",       "H2O-Danube3-1B-Chat",           5, "danube3-1b-iq2_xs.gguf",         512, 128,  290, 40, "cap",     ( 14,  18), "4B", requires_solo=True),
    ModelSpec("qwen25-math-full", "Qwen2.5-Math-0.5B (full Q4)",   4, "qwen2.5-math-0.5b-full-q4_k_m.gguf",512,256, 330, 40, "reasoner",( 20,  25), "4B", requires_solo=True),
    ModelSpec("llama32-1b-q2k",   "Llama-3.2-1B-Instruct (Q2_K)",  5, "llama-3.2-1b-instruct-q2_k.gguf", 256,  64,  330, 25, "cap",     ( 13,  17), "4B", requires_solo=True),
    ModelSpec("amd-olmo-1b",      "AMD-OLMo-1B-Instruct (IQ2_M)",  5, "amd-olmo-1b-instruct-iq2_m.gguf", 256,  64,  335, 35, "cap",     ( 12,  16), "4B", requires_solo=True),
    ModelSpec("llama32-1b-cap",   "Llama-3.2-1B-Instruct (IQ2)",   5, "llama-3.2-1b-instruct-iq2_xxs.gguf",256, 64,  340, 25, "cap",     ( 14,  18), "4B", requires_solo=True),
    ModelSpec("bilibili-19b",     "Bilibili-Index-1.9B",           5, "bilibili-index-1.9b-iq1_s.gguf",  256,  64,  340, 40, "cap",     ( 10,  14), "4B", requires_solo=True),
    ModelSpec("nanohat-600m",     "NanoHat-600M",                  5, "nanohat-600m-q4_k_m.gguf",       4096, 512,  600,  0, "cap",     ( 10,  15), "4B", requires_solo=True),
    ModelSpec("llama-3.2-1b-mini-agent", "Llama-3.2-1B-Mini-Agent",5, "llama-3.2-1b-mini-agent-q3_k_m.gguf",4096,512,651, 0, "cap",     ( 10,  15), "4B", requires_solo=True),
    ModelSpec("minicpm5-1b",      "MiniCPM5-1B",                   5, "minicpm5-1b-q4_k_m.gguf",        4096, 512,  700,  0, "cap",     ( 10,  15), "4B", requires_solo=True),
    ModelSpec("schemaforge-1b-json","SchemaForge-1B-JSON",         5, "schemaforge-1b-json-q4_k_m.gguf",4096, 512,  800,  0, "cap",     ( 10,  15), "4B", requires_solo=True),
    ModelSpec("qwen25-3b",        "Qwen2.5-3B-Instruct (Q4_K_M)",  5, "qwen2.5-3b-instruct-q4_k_m.gguf", 8192,1024,2100,256, "elite-reasoner",(15,20),"4B", requires_solo=True),
    ModelSpec("phi4-mini",        "Phi-4-mini-Instruct (Q4_K_M)",  5, "phi-4-mini-instruct-q4_k_m.gguf", 8192,1024,2200,256, "elite-reasoner",(14,19),"4B", requires_solo=True),
    ModelSpec("qwen25-7b",        "Qwen2.5-7B-Instruct (Q4_K_M)",  5, "qwen2.5-7b-instruct-q4_k_m.gguf", 8192,1024,4800,512, "elite-reasoner",(11,16),"4B", requires_solo=True),
    ModelSpec("deepseek-r1-distill-8b","DeepSeek-R1-Distill-8B (Q4_K_M)",5,"deepseek-r1-distill-8b-q4_k_m.gguf",8192,1024,5200,512,"elite-reasoner",(10,15),"4B", requires_solo=True),

    # ── Rejected (kept for audit; never loaded) ────────────────────────
    ModelSpec("neo-3-1b-a90m",    "neo-3-1B-A90M (REJECTED)",     5, "neo-3-1b-a90m-iq4_xs.gguf",       256,  64,    0,  0, "cap", (0, 0), "apex", rejected=True),
    ModelSpec("phi35-moe",        "Phi-3.5-MoE (REJECTED)",        5, "phi-3.5-moe-iq1_m.gguf",          256,  64,    0,  0, "cap", (0, 0), "apex", rejected=True),
)

ROSTER_BY_ID: dict[str, ModelSpec] = {m.id: m for m in MODEL_ROSTER}


# ── Invariant gate — refuse to import a broken roster ────────────────
def _resolve_category(m: ModelSpec) -> Category:
    return class_for_pack_mb(m.download_mb or m.weights_mb)


_VIOLATIONS: list[str] = []
_ids = [m.id for m in MODEL_ROSTER]
_files = [m.file for m in MODEL_ROSTER if not m.rejected]
for _dup in sorted({x for x in _ids if _ids.count(x) > 1}):
    _VIOLATIONS.append("duplicate model id: " + _dup)
for _dup in sorted({x for x in _files if _files.count(x) > 1}):
    _VIOLATIONS.append("duplicate model file: " + _dup)
for m in MODEL_ROSTER:
    if m.rejected:
        continue
    expected = _resolve_category(m)
    if m.category != expected:
        _VIOLATIONS.append(f"{m.id}: declared={m.category} expected={expected}")
    _ceil = TWIN_CLASSES_MB[expected]
    if m.download_mb > _ceil:
        _VIOLATIONS.append(f"{m.id}: {expected} pack {m.download_mb}MB exceeds {_ceil}MB")
if _VIOLATIONS:
    raise RuntimeError(f"Roster invariant violated: {_VIOLATIONS}")

# ── Class sets ──────────────────────────────────────────────────────
CLASS_MODELS: dict[str, frozenset[str]] = {code: frozenset(m.id for m in MODEL_ROSTER if m.category == code and not m.rejected) for code in CLASS_ORDER}
SOLO_MODELS:  frozenset[str] = frozenset(m.id for m in MODEL_ROSTER if m.requires_solo and not m.rejected)


def can_serve_concurrent(model_id: str) -> bool:
    return model_id not in SOLO_MODELS


def category_for_concurrency(concurrency: int) -> tuple[Category, ...]:
    """Twin classes eligible at a given concurrency, highest first."""
    if concurrency <= 1:
        return tuple(reversed(CLASS_ORDER))  # type: ignore[return-value]
    if concurrency == 2:
        return ("3B","3A","2B","2A","1C","1B","1A")
    return ("2B","2A","1C","1B","1A")


# ═══════════════════════════════════════════════════════════════════════
# Routing — deterministic, tier-aware, concurrency-aware
# ═══════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class _Route:
    keywords: tuple[str, ...]
    model_id: str


_TASK_ROUTES: tuple[_Route, ...] = (
    _Route(("classify", "intent", "route", "detect"), "minimind-100m"),
    _Route(("sanitize", "safety", "threat", "moderate"), "danube2-200m"),
    _Route(("autocomplete", "inline", "snippet"), "mobilellm-125m"),
    _Route(("fix", "debug", "refactor", "code", "csv"), "qwen25-coder"),
    _Route(("atlas", "heavy-logic", "multi-tier"), "atlas-coder-05b"),
    _Route(("math", "calculate", "logic", "prove"), "qwen25-math"),
    _Route(("extract", "parse", "schema", "json"), "granite4-350m"),
    _Route(("tabular", "clean", "regex"), "openelm-270m"),
    _Route(("zero-shot", "json-clean"), "flan-t5-small"),
    _Route(("summarize", "tldr", "shorten"), "minicpm4-05b"),
    _Route(("json", "tool", "function-call"), "gemma3-270m-fn"),
    _Route(("multi-turn", "fallback", "retry"), "danube3-500m"),
    _Route(("reason", "plan", "analyze", "chain"), "llama32-1b-cap"),
    _Route(("mamba", "state-space", "ssm"), "mamba-130m"),
    _Route(("research", "deep-dive", "synthesis"), "qwen25-coder"),
    _Route(("long-form", "explain-thoroughly", "tutorial"), "litevit5"),
)

_WORKSPACE_DEFAULTS: dict[str, str] = {
    "data":   "granite4-350m",
    "design": "qwen25-coder",
    "core":   "smollm2-360m",
}
_TASK_TYPE_DEFAULTS: dict[str, str] = {
    "extraction":  "granite4-350m",
    "frontend":    "qwen25-coder",
    "structuring": "smollm2-360m",
    "touch_fix":   "qwen25-coder",
}
_CATEGORY_DEFAULTS: dict[Category, str] = {
    "1A": "smollm2-135m", "1B": "smollm2-360m", "1C": "qwen25-05b",
    "2A": "tinylm-11b", "2B": "qwen25-15b", "3A": "smollm2-17b",
    "3B": "qwen25-3b", "4A": "phi4-mini", "4B": "qwen25-7b",
    "5A": "deepseek-r1-distill-8b", "5B": "deepseek-r1-distill-8b", "5C": "deepseek-r1-distill-8b",
}


def pick_local_model(
    workspace: str,
    task_type: str,
    prompt: str,
    *,
    concurrency: int = 1,
    tier: str = "free",
    available_ram_mb: Optional[int] = None,
    installed_ids: Optional[Iterable[str]] = None,
) -> ModelSpec | None:
    """Deterministic routing. Never raises; STT always returns None.

    installed_ids, when given, is a hard filter: Twin must never route
    to a model that is not already verified on the device. Downloading
    is a separate explicit/background decision, never a side effect of
    routing. available_ram_mb applies the <=70% resident rule.
    """
    try:
        if (task_type or "").strip().lower() in ("stt_audio", "stt", "asr", "speech_to_text"):
            return None
        concurrency = max(1, int(concurrency or 1))
        installed = None if installed_ids is None else set(installed_ids)
        ram_cap = None
        if available_ram_mb:
            ram_cap = int(int(available_ram_mb) * 0.70)
            if MAX_RESIDENT_MB:
                ram_cap = min(ram_cap, MAX_RESIDENT_MB)
        elif MAX_RESIDENT_MB:
            ram_cap = MAX_RESIDENT_MB

        def eligible(spec: Optional[ModelSpec]) -> bool:
            return bool(
                spec is not None and not spec.rejected
                and spec.category in eligible_cats
                and not (concurrency > 1 and spec.requires_solo)
                and (installed is None or spec.id in installed)
                and (ram_cap is None or spec.total_mb <= ram_cap)
            )

        eligible_cats = tuple(
            c for c in category_for_concurrency(concurrency)
            if tier_allows(tier, c)
        )
        if not eligible_cats:
            return None

        # 1. Optional expertise pin. Absence is normal, never fatal.
        try:
            from .model_expertise import route as _expertise_route
            _pinned = _expertise_route(task_type)
        except Exception:
            _pinned = None
        if _pinned and eligible(ROSTER_BY_ID.get(_pinned)):
            return ROSTER_BY_ID[_pinned]

        low = (prompt or "").lower().strip()

        # 2. Keyword-scored routes, whole-token-ish matching.
        best: _Route | None = None
        best_score = 0
        for route in _TASK_ROUTES:
            spec = ROSTER_BY_ID.get(route.model_id)
            if not eligible(spec):
                continue
            score = 0
            for k in route.keywords:
                if "-" in k or " " in k:
                    score += 1 if k in low else 0
                elif re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", low):
                    score += 1
            if score == 0:
                continue
            if best is None or score > best_score or (score == best_score and route.model_id < best.model_id):
                best, best_score = route, score
        if best is not None:
            return ROSTER_BY_ID[best.model_id]

        # 3. Workspace / task-type default in the highest eligible class.
        for candidate in (_WORKSPACE_DEFAULTS.get(workspace), _TASK_TYPE_DEFAULTS.get(task_type)):
            spec = ROSTER_BY_ID.get(candidate or "")
            if eligible(spec) and spec.category == eligible_cats[0]:
                return spec

        # 4. Highest eligible class: curated default, else largest
        #    eligible resident model in that class.
        for cat in eligible_cats:
            spec = ROSTER_BY_ID.get(_CATEGORY_DEFAULTS.get(cat, ""))
            if eligible(spec) and spec.category == cat:
                return spec
            in_class = [m for m in MODEL_ROSTER if m.category == cat and eligible(m)]
            if in_class:
                return max(in_class, key=lambda m: (m.total_mb, m.id))
        return None
    except Exception:
        return None


# ── Download-first preferences (consumed by twin_engine) ──────────────
_FAST_CLASS_PREFERENCE: tuple[str, ...] = (
    "smollm2-360m", "gemma3-270m", "granite4-350m", "qwen25-05b",
    "smollm2-135m", "mobilellm-125m", "minimind-100m", "danube2-200m",
    "hunyuan-05b",
)
_MID_CLASS_PREFERENCE: tuple[str, ...] = (
    "tinylm-11b", "schemaforge-1b-json", "minicpm5-1b",
    "llama-3.2-1b-mini-agent", "nanohat-600m",
)
_HIGH_CLASS_PREFERENCE: tuple[str, ...] = (
    "phi4-mini", "qwen25-3b", "smollm2-17b", "stablelm-16b", "qwen25-15b",
)
_TOP_CLASS_PREFERENCE: tuple[str, ...] = (
    "qwen25-7b", "deepseek-r1-distill-8b",
)
# Elite slot preference spans prime..master; the engine RAM/plan gate
# decides which of these may actually load on a given device.
_ELITE_ALL_PREFERENCE: tuple[str, ...] = tuple(dict.fromkeys(_TOP_CLASS_PREFERENCE + _HIGH_CLASS_PREFERENCE + _MID_CLASS_PREFERENCE))

_FAST_PREFERENCE = _FAST_CLASS_PREFERENCE
_ELITE_PREFERENCE = _ELITE_ALL_PREFERENCE

# Additional aliases for core/__init__.py compatibility
FAST_MODELS = frozenset().union(*(CLASS_MODELS[c] for c in ("1A","1B","1C","2A","2B")))
ELITE_MODELS = frozenset().union(*(CLASS_MODELS[c] for c in ("3A","3B","4A","4B","5A","5B","5C")))
BLITZ_MODELS = FAST_MODELS
MAX_BLITZ_MB = TWIN_CLASSES_MB["2B"]
MAX_SOLO_MB = TWIN_CLASSES_MB["4B"]



# ═══════════════════════════════════════════════════════════════════
# TWIN LANES + PRODUCTION GATE (v2.2) — Twin only.
# GGUF is a format, not a runtime. Aether STT models never enter here.
# ═══════════════════════════════════════════════════════════════════
TWIN_LANES = {
    "gguf_llama_wllama_or_companion": "legacy alias: llama-arch GGUF via wllama or llama.cpp companion",
    "webllm_mlc_browser": "MLC artifacts in browser via WebLLM/WebGPU",
    "wllama_gguf_browser": "llama-arch GGUF in browser via wllama; direct HF",
    "companion_llama_cpp_gguf": "llama-arch GGUF via signed llama.cpp companion",
    "companion_llama_cpp_fork": "fork llama.cpp runtime; conditional pack",
    "companion_onnx_or_diffusers": "ONNX/diffusers companion pack",
    "companion_custom_runtime": "custom runtime; conditional pack",
    "wllama_browser": "llama-arch GGUF in browser via wllama; no executable",
    "companion_llama_cpp": "llama-arch GGUF via signed llama.cpp companion",
    "companion_llama_cpp_mmproj": "vision GGUF + mmproj via signed llama.cpp companion",
    "gguf_diffusion_sd_cpp_companion": "diffusion GGUF: stable-diffusion.cpp companion, never wllama",
    "companion_sd_cpp": "diffusion image/video via stable-diffusion.cpp companion, never wllama",
    "safetensors_diffusion_companion": "safetensors diffusion: diffusers companion, never wllama",
    "onnx_web_or_companion": "ONNX export: onnxruntime-web/transformers.js or companion",
    "browser_onnx_or_companion": "ONNX in browser where proven, else companion",
    "aether_owned_not_twin": "STT: purged from Twin, Aether owns it, Twin calls Aether only",
    "aether": "STT owned by Aether, never a Twin lane",
    "gated_no_lane": "no verified runtime lane: cannot ship",
}
_TWIN_RUNNABLE_LANES = frozenset(TWIN_LANES) - {
    "aether_owned_not_twin", "aether", "gated_no_lane",
}
_STT_NICHES = frozenset({"stt_audio", "stt", "asr", "speech_to_text"})


def twin_production_reasons(m: dict) -> list:
    """Empty list = production. Anything else is gated, with reasons.

    Accepts both registry shapes (id/niche/url/total_bytes) and the
    pinned shape (model_id/niches/repo/revision/files). A mutable
    revision such as main/master is never a pin.
    """
    if not isinstance(m, dict):
        return ["not_a_model_record"]
    reasons = []
    if m.get("owner") != "twin":
        reasons.append("not_twin_owned")
    niches = m.get("niches") or ([m.get("niche")] if m.get("niche") else [])
    if _STT_NICHES.intersection(str(n).lower() for n in niches):
        reasons.append("stt_in_twin")
    lane = m.get("lane")
    if lane not in _TWIN_RUNNABLE_LANES:
        reasons.append("no_twin_lane:" + str(lane))
    if m.get("conditional") and not m.get("conditional_pack_approved"):
        reasons.append("conditional_pack_not_approved")
    if not (m.get("repo") or m.get("url")):
        reasons.append("repo_unpinned")
    revision = str(m.get("revision") or "").strip()
    if not revision or revision.lower() in ("main", "master", "latest", "head"):
        reasons.append("revision_unpinned")
    files = m.get("files") or []
    if not files:
        # Single-file shorthand still needs exact bytes + hash.
        if m.get("filename") or m.get("file"):
            files = [{
                "path": m.get("filename") or m.get("file"),
                "bytes": m.get("total_bytes") or m.get("bytes"),
                "sha256": m.get("sha256"),
            }]
        else:
            reasons.append("files_unpinned")
    for f in files:
        if not isinstance(f, dict) or not f.get("path") or not f.get("bytes"):
            reasons.append("file_missing_path_or_bytes")
            continue
        sha = str(f.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            reasons.append("file_sha256_unpinned")
        path = str(f.get("path"))
        if path.startswith("/") or ".." in path.split("/"):
            reasons.append("file_path_unsafe")
    if not m.get("license"):
        reasons.append("license_unpinned")
    if not (m.get("resident_peak_mb") or m.get("resident_mb_est")):
        reasons.append("resident_peak_unmeasured")
    if m.get("bench_gate") != "pass":
        reasons.append("bench_not_passed")
    if m.get("production_enabled") is not True and m.get("enabled") is not True:
        reasons.append("not_enabled")
    # De-duplicate, keep order.
    return list(dict.fromkeys(reasons))


def twin_is_production(m: dict) -> bool:
    return not twin_production_reasons(m)

__all__ = [
    "BLITZ_MODELS", "Category", "CLASS_MODELS",
    "CLASS_ORDER", "ELITE_MODELS", "FAST_MODELS", "GRADE_MAX_CLASS",
    "MAX_BLITZ_MB", "MAX_RESIDENT_MB", "MAX_SOLO_MB",
    "ModelSpec", "MODEL_ROSTER", "PLAN_CATEGORIES", "PLAN_MAX_CLASS",
    "ROSTER_BY_ID", "SOLO_MODELS",
    "TIER_CATEGORIES", "Tier",
    "TWIN_CLASSES_MB", "TWIN_LANES", "can_serve_concurrent",
    "category_for_concurrency", "class_for_mb", "class_for_pack_mb",
    "class_index", "classes_up_to", "pick_local_model", "tier_allows",
    "twin_production_reasons", "twin_is_production",
]
