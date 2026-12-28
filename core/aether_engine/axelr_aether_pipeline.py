"""
axelr_aether_pipeline.py — Aether dictation pipeline (single owner).

Merged from, and replacing:
  axelr_hex_fusion.py + axelr_silero_vad.py
  + axelr_context_injector.py + axelr_hardware_accel.py

Why merged: these four were only ever used together, through
HexAetherFusion. The other files in the set were NOT merged into
this one: ring buffer (hot audio path), resource monitor (cold
thread), pack manager (download lifecycle), phonetics (JS-port
source, zero deps) and the JSON data files have different
lifecycles and import costs. One mega-file would be worse.

Honest scope:
  * Silero VAD runs only if a local ONNX file is supplied/found
    (or allow_download=True). No silent network download, no torch.
    Otherwise an RMS energy gate is used and reported as such.
  * ContextInjector does NOT detect the active window, clipboard
    or codebase, and does NOT inject into a decoder by itself.
    It holds bias terms a caller may pass to a decoder that
    supports them, and applies an output text pipeline.
  * Hardware detection uses onnxruntime providers when present.
    No torch, no invented Vulkan provider, no fake VRAM numbers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Deque, Dict, List, Optional, Set, Tuple

try:  # package use
    from .axelr_utils import get_logger, normalize_text  # type: ignore
except Exception:  # standalone use / utils absent: still works
    def get_logger(name: str) -> logging.Logger:  # type: ignore
        return logging.getLogger(name)

    def normalize_text(text: str) -> str:  # type: ignore
        return " ".join(str(text).strip().split())


logger = get_logger(__name__)

__all__ = [
    "SileroVADConfig", "SileroVADResult", "SileroVADGate",
    "AppContext", "InjectionContext", "PipelineTemplate", "ContextInjector",
    "HardwareBackend", "ModelCandidate", "HardwareProfile", "HardwareAccelerator",
    "FusionConfig", "FusionMetrics", "HexAetherFusion",
]

# ═══════════════════════════════════════════════════════════════════
# 1. VAD gate (was axelr_silero_vad.py)
# ═══════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class SileroVADConfig:
    model_name: str = "silero_vad"
    model_path: Optional[str] = None       # local .onnx; preferred
    allow_download: bool = False           # never download silently
    threshold: float = 0.5
    # Was 250 ms: that clips word onsets when used as a gate.
    # 64 ms = 2 windows at 16 kHz. Pre-roll belongs in the ring buffer.
    min_speech_duration_ms: int = 64
    max_speech_duration_s: float = float("inf")
    min_silence_duration_ms: int = 100     # hangover before closing
    window_size_samples: int = 512         # Silero @16 kHz; 256 @8 kHz
    speech_pad_ms: int = 30
    sample_rate: int = 16000
    energy_threshold: float = 0.015        # RMS, fallback only

    def __post_init__(self) -> None:
        if not 0.0 < self.threshold < 1.0:
            raise ValueError("threshold must be in (0, 1)")
        if self.sample_rate not in (8000, 16000):
            raise ValueError("Silero supports 8000 or 16000 Hz")
        expected = 512 if self.sample_rate == 16000 else 256
        if self.window_size_samples != expected:
            raise ValueError(f"window_size_samples must be {expected} at {self.sample_rate} Hz")


@dataclass
class SileroVADResult:
    is_speech: bool = False
    confidence: float = 0.0
    speech_duration_ms: float = 0.0
    silence_duration_ms: float = 0.0
    backend: str = "energy"                # "silero" | "energy"


class SileroVADGate:
    """Stateful VAD gate. Feed any chunk size; framing is internal."""

    __slots__ = ("config", "_model", "_state", "_h", "_c", "_input_names",
                 "_buffer", "_in_speech", "_speech_run_ms", "_silence_run_ms",
                 "_last_speech_t", "_initialized", "_lock")

    def __init__(self, config: Optional[SileroVADConfig] = None) -> None:
        self.config = config or SileroVADConfig()
        self._model = None
        self._state = None
        self._h = None
        self._c = None
        self._input_names: Tuple[str, ...] = ()
        self._buffer = None
        self._in_speech = False
        self._speech_run_ms = 0.0
        self._silence_run_ms = 0.0
        self._last_speech_t = 0.0
        self._initialized = False
        self._lock = threading.Lock()

    # -- lifecycle --------------------------------------------------
    def _resolve_model_path(self) -> Optional[Path]:
        candidates = []
        if self.config.model_path:
            candidates.append(Path(self.config.model_path))
        env = os.environ.get("AXELR_SILERO_VAD_PATH")
        if env:
            candidates.append(Path(env))
        here = Path(__file__).parent
        candidates += [here / "silero_vad.onnx", here / "models" / "silero_vad.onnx"]
        for p in candidates:
            if p.is_file():
                return p
        if self.config.allow_download:
            try:
                from huggingface_hub import hf_hub_download
                return Path(hf_hub_download(
                    repo_id="snakers4/silero-vad",
                    filename="src/silero_vad/data/silero_vad.onnx"))
            except Exception as e:
                logger.warning("silero download failed: %s", e)
        return None

    def initialize(self) -> bool:
        """True if real Silero loaded; False means energy fallback."""
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            logger.warning("onnxruntime absent; VAD = energy fallback")
            return False
        path = self._resolve_model_path()
        if path is None:
            logger.warning("no local silero_vad.onnx; VAD = energy fallback "
                           "(set model_path / AXELR_SILERO_VAD_PATH)")
            return False
        try:
            import numpy as np
            import onnxruntime
            opts = onnxruntime.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._model = onnxruntime.InferenceSession(
                str(path), sess_options=opts, providers=["CPUExecutionProvider"])
            self._input_names = tuple(i.name for i in self._model.get_inputs())
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)
            self._initialized = True
            logger.info("Silero VAD loaded: %s inputs=%s", path, self._input_names)
            return True
        except Exception as e:
            logger.warning("Silero init failed (%s); energy fallback", e)
            self._model = None
            self._initialized = False
            return False

    @property
    def backend(self) -> str:
        return "silero" if self._initialized and self._model is not None else "energy"

    # -- inference --------------------------------------------------
    def _silero_prob(self, window) -> float:
        import numpy as np
        inputs: Dict[str, object] = {}
        for name in self._input_names:
            if name == "input":
                inputs[name] = window.reshape(1, -1).astype(np.float32)
            elif name == "sr":
                inputs[name] = np.array(self.config.sample_rate, dtype=np.int64)
            elif name == "state":
                inputs[name] = self._state
            elif name == "h":
                inputs[name] = self._h
            elif name == "c":
                inputs[name] = self._c
        outputs = self._model.run(None, inputs)
        # v5: (prob, stateN)   v4: (prob, hn, cn)
        if "state" in self._input_names and len(outputs) > 1:
            self._state = outputs[1]
        elif "h" in self._input_names and len(outputs) > 2:
            self._h, self._c = outputs[1], outputs[2]
        return float(np.asarray(outputs[0]).reshape(-1)[0])

    def _energy_prob(self, window) -> float:
        import numpy as np
        rms = float(np.sqrt(np.mean(np.square(window, dtype=np.float64)))) if window.size else 0.0
        # Map RMS to a 0..1 confidence; threshold crossing at energy_threshold.
        return min(1.0, rms / max(1e-9, self.config.energy_threshold * 2.0))

    def process_frame(self, frame, sample_rate: int = 16000) -> SileroVADResult:
        import numpy as np
        if sample_rate != self.config.sample_rate:
            raise ValueError(f"expected {self.config.sample_rate} Hz, got {sample_rate}")
        frame = np.asarray(frame, dtype=np.float32).reshape(-1)
        with self._lock:
            self._buffer = frame if self._buffer is None or self._buffer.size == 0 \
                else np.concatenate([self._buffer, frame])
            win = self.config.window_size_samples
            win_ms = win / self.config.sample_rate * 1000.0
            hangover = max(self.config.min_silence_duration_ms, self.config.speech_pad_ms)
            # Hysteresis: enter at threshold, leave below threshold-0.15
            # (energy fallback: enter at 0.5 confidence == energy_threshold).
            enter = self.config.threshold if self.backend == "silero" else 0.5
            leave = max(0.05, enter - 0.15)
            confidence = 0.0
            while self._buffer.size >= win:
                window, self._buffer = self._buffer[:win], self._buffer[win:]
                confidence = self._silero_prob(window) if self.backend == "silero" \
                    else self._energy_prob(window)
                if not self._in_speech:
                    if confidence >= enter:
                        self._speech_run_ms += win_ms
                        self._silence_run_ms = 0.0
                        if self._speech_run_ms >= self.config.min_speech_duration_ms:
                            self._in_speech = True
                            self._last_speech_t = time.monotonic()
                    else:
                        self._speech_run_ms = 0.0
                        self._silence_run_ms += win_ms
                else:
                    if confidence >= leave:
                        self._speech_run_ms += win_ms
                        self._silence_run_ms = 0.0
                        self._last_speech_t = time.monotonic()
                    else:
                        self._silence_run_ms += win_ms
                        if self._silence_run_ms >= hangover:
                            self._in_speech = False
                            self._speech_run_ms = 0.0
            return SileroVADResult(
                is_speech=self._in_speech, confidence=confidence,
                speech_duration_ms=self._speech_run_ms,
                silence_duration_ms=self._silence_run_ms, backend=self.backend)

    def _fallback_energy_vad(self, frame) -> SileroVADResult:  # compat shim
        return self.process_frame(frame, self.config.sample_rate)

    def _get_current_time(self) -> float:
        return time.monotonic()

    def reset(self) -> None:
        import numpy as np
        with self._lock:
            self._buffer = None
            self._in_speech = False
            self._speech_run_ms = self._silence_run_ms = 0.0
            self._last_speech_t = 0.0
            if self._state is not None:
                self._state = np.zeros((2, 1, 128), dtype=np.float32)
            if self._h is not None:
                self._h = np.zeros((2, 1, 64), dtype=np.float32)
                self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def dispose(self) -> None:
        with self._lock:
            self._model = None
            self._initialized = False
            self._buffer = None


# ═══════════════════════════════════════════════════════════════════
# 2. Context / output pipeline (was axelr_context_injector.py)
# ═══════════════════════════════════════════════════════════════════

# Only unambiguous fillers. "like / so / well / just" carry meaning
# and were destroying sentences ("I like it so well" -> "I it").
_FILLERS = {"um", "uh", "er", "ah", "erm", "hmm"}
_MAX_TERMS = 500
_MAX_TERM_LEN = 64


@dataclass(frozen=True)
class AppContext:
    app_name: str
    app_type: str
    url: Optional[str] = None
    ide_language: Optional[str] = None
    window_title: Optional[str] = None


@dataclass(frozen=True)
class InjectionContext:
    custom_terms: Set[str] = field(default_factory=set)
    domain_hints: Set[str] = field(default_factory=set)
    recent_clipboard: str = ""
    code_symbols: Set[str] = field(default_factory=set)
    app_context: Optional[AppContext] = None


@dataclass(frozen=True)
class PipelineTemplate:
    name: str
    filler_words: Set[str]
    correction_patterns: List[Tuple[str, str]]
    formatting_rules: List[str]
    output_mode: str


class ContextInjector:
    """Holds bias terms + applies per-app output cleanup.

    The caller supplies app/clipboard context; nothing here reads
    the OS. Bias terms only help if the ASR decoder accepts them.
    """

    __slots__ = ("_custom_vocab", "_domain_hints", "_recent_context",
                 "_app_templates", "_active_context", "_code_symbols")

    def __init__(self) -> None:
        self._custom_vocab: Set[str] = set()
        self._domain_hints: Set[str] = set()
        self._recent_context: List[str] = []
        self._code_symbols: Set[str] = set()
        self._app_templates = self._build_app_templates()
        self._active_context = InjectionContext()

    def add_custom_term(self, term: str) -> None:
        # Preserve case: "Axelr" / "VS Code" bias differently to lowercase.
        cleaned = normalize_text(term)[:_MAX_TERM_LEN]
        if not cleaned or len(self._custom_vocab) >= _MAX_TERMS:
            return
        if cleaned.lower() not in {t.lower() for t in self._custom_vocab}:
            self._custom_vocab.add(cleaned)

    def add_domain_hint(self, domain: str) -> None:
        if domain.strip():
            self._domain_hints.add(domain.strip().lower())

    def add_code_symbols(self, symbols) -> None:
        for s in symbols:
            s = str(s).strip()
            if s and len(s) <= _MAX_TERM_LEN and len(self._code_symbols) < _MAX_TERMS:
                self._code_symbols.add(s)

    def update_active_window_context(self, app_context: AppContext) -> None:
        self._active_context = InjectionContext(
            custom_terms=set(self._custom_vocab),
            domain_hints=self._domain_hints | self._get_domain_hints_for_app(app_context),
            recent_clipboard=self._active_context.recent_clipboard,
            code_symbols=set(self._code_symbols),
            app_context=app_context)

    def update_clipboard_context(self, clipboard_text: str) -> None:
        if clipboard_text and len(clipboard_text) < 10000:
            self._recent_context.append(clipboard_text)
            del self._recent_context[:-10]
            self._active_context = replace(
                self._active_context, recent_clipboard=clipboard_text)

    def _clipboard_terms(self) -> Set[str]:
        # Capitalised / identifier-like tokens only, capped. Clipboard
        # is sensitive: terms stay in memory, never logged.
        terms: Set[str] = set()
        for text in self._recent_context[-3:]:
            for tok in re.findall(r"[A-Za-z][A-Za-z0-9_+\-.]{2,31}", text):
                if tok[0].isupper() or "_" in tok or any(c.isdigit() for c in tok):
                    terms.add(tok)
                if len(terms) >= 50:
                    return terms
        return terms

    def get_decoder_biasing_terms(self) -> Tuple[Set[str], Set[str], List[str]]:
        keywords = (set(self._custom_vocab) | set(self._active_context.custom_terms)
                    | set(self._code_symbols) | self._clipboard_terms())
        domain = self._domain_hints | self._active_context.domain_hints
        return keywords, domain, self._get_decoder_hints(domain)

    def apply_pipeline_template(self, raw_transcript: str) -> str:
        ctx = self._active_context.app_context
        if ctx is None:
            return self._default_cleanup(raw_transcript)
        template = self._app_templates.get(ctx.app_type, self._app_templates["default"])
        cleaned = self._apply_correction_patterns(raw_transcript, template.correction_patterns)
        cleaned = self._remove_filler_words(cleaned, template.filler_words)
        return self._apply_formatting_rules(cleaned, template.formatting_rules)

    def _build_app_templates(self) -> Dict[str, PipelineTemplate]:
        corrections = [(r"\bactually\s+make\s+it\b", ""), (r"\bno\s+wait\b", "")]
        def tpl(name, rules, mode, extra=()):
            return PipelineTemplate(name, set(_FILLERS),
                                    corrections + list(extra), rules, mode)
        return {
            "default": tpl("default", ["capitalize_first", "add_period"], "text"),
            "slack": tpl("slack", ["capitalize_first", "no_period"], "chat"),
            "email": tpl("email", ["capitalize_sentences", "add_period"], "email"),
            "ide": tpl("ide", ["preserve_symbols"], "code",
                       [(r"\bnew line\b", "\n"), (r"\bindent\b", "    ")]),
            "terminal": tpl("terminal", ["no_punctuation"], "command"),
        }

    def _get_domain_hints_for_app(self, app_context: AppContext) -> Set[str]:
        hints: Set[str] = set()
        if app_context.ide_language:
            hints.add(app_context.ide_language.lower())
        hints |= {"ide": {"code", "programming"}, "slack": {"chat"},
                  "email": {"correspondence"}}.get(app_context.app_type, set())
        return hints

    def _get_decoder_hints(self, domain: Optional[Set[str]] = None) -> List[str]:
        domain = domain if domain is not None else self._active_context.domain_hints
        hints: List[str] = []
        if "python" in domain:
            hints += ["def ", "class ", "import ", "return "]
        if domain & {"javascript", "typescript"}:
            hints += ["const ", "let ", "function ", "await "]
        if "markdown" in domain:
            hints += ["# ", "## ", "- "]
        return hints

    def _remove_filler_words(self, transcript: str, filler_words: Set[str]) -> str:
        cleaned = transcript
        for filler in sorted(filler_words, key=len, reverse=True):
            cleaned = re.sub(r"(?i)(?<![\w])" + re.escape(filler) + r"(?![\w])[, ]?",
                             " ", cleaned)
        return re.sub(r"[ \t]+", " ", cleaned).strip(" ,")

    def _apply_correction_patterns(self, transcript: str,
                                   patterns: List[Tuple[str, str]]) -> str:
        # "scratch that" must delete the clause before it, not just itself.
        cleaned = re.sub(r"(?i)[^.!?\n]*\bscratch that\b[,. ]*", "", transcript)
        for pattern, replacement in patterns:
            cleaned = re.sub(pattern, replacement, cleaned, flags=re.IGNORECASE)
        return re.sub(r"[ \t]+", " ", cleaned).strip()

    def _apply_formatting_rules(self, transcript: str, rules: List[str]) -> str:
        cleaned = transcript.strip()
        if not cleaned:
            return ""
        if "no_punctuation" in rules:
            cleaned = cleaned.rstrip(".!?")
        if "capitalize_sentences" in rules:
            cleaned = re.sub(r"(^|[.!?]\s+)([a-z])",
                             lambda m: m.group(1) + m.group(2).upper(), cleaned)
        elif "capitalize_first" in rules and "preserve_symbols" not in rules:
            cleaned = cleaned[0].upper() + cleaned[1:]
        if "no_period" in rules:
            cleaned = cleaned.rstrip(".")
        elif "add_period" in rules and not cleaned.endswith((".", "!", "?", ":", "\n")):
            cleaned += "."
        return cleaned

    def _default_cleanup(self, transcript: str) -> str:
        cleaned = self._apply_correction_patterns(transcript, [])
        cleaned = self._remove_filler_words(cleaned, set(_FILLERS))
        return self._apply_formatting_rules(cleaned, ["capitalize_first", "add_period"])

    def reset(self, clear_vocab: bool = False) -> None:
        """Clear session context. Custom vocab survives unless asked."""
        self._recent_context.clear()
        self._active_context = InjectionContext()
        if clear_vocab:
            self._custom_vocab.clear()
            self._domain_hints.clear()
            self._code_symbols.clear()


# ═══════════════════════════════════════════════════════════════════
# 3. Hardware / model selection (was axelr_hardware_accel.py)
# ═══════════════════════════════════════════════════════════════════

_PROVIDER_BY_BACKEND = {
    "cuda": "CUDAExecutionProvider",
    "directml": "DmlExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "metal": "CoreMLExecutionProvider",   # legacy alias
    "rocm": "ROCMExecutionProvider",
    "cpu": "CPUExecutionProvider",
}
# Rough tier resident-memory estimates, used ONLY when the registry
# has no measured resident_mb. Flagged via memory_estimated=True.
_TIER_MEMORY_EST_MB = {"Master": 5000, "Apex": 2500, "Prime": 1000,
                       "Spark": 450, "Feather": 170, "Nano": 60}
_TIER_QUALITY = {"Master": 10, "Apex": 9, "Prime": 8, "Spark": 7,
                 "Feather": 6, "Nano": 5}


@dataclass(frozen=True)
class HardwareBackend:
    name: str
    available: bool
    compute_type: str
    memory_budget_mb: int
    priority: int
    device_id: int = 0
    memory_known: bool = True


@dataclass(frozen=True)
class ModelCandidate:
    name: str
    repo_id: str
    filename: str
    required_memory_mb: int
    supported_backends: List[str]
    quality_rank: int
    speed_rank: int
    model_id: str = ""
    tier: str = ""
    languages: Tuple[str, ...] = ()
    adapter: str = ""
    url: str = ""
    sha256: str = ""
    enabled: bool = False
    memory_estimated: bool = True
    role: str = ""
    lane: str = ""
    primary_languages: Tuple[str, ...] = ()
    download_mb: Optional[float] = None
    resident_peak_mb: Optional[int] = None
    license: Optional[str] = None
    bench_gate: Optional[str] = None
    production_enabled: bool = False
    gate_reasons: Tuple[str, ...] = ()
    revision: Optional[str] = None
    files: Tuple[Dict[str, Any], ...] = ()
    status: str = ""

    @property
    def is_emergency(self) -> bool:
        return "emergency" in self.role.lower()

    @property
    def is_optional_master(self) -> bool:
        return self.tier == "Master" or "optional" in self.role.lower()


AETHER_LANES = {
    "os_native_verified_offline_only",
    "onnx_web_sherpa_or_transformers",
    "ggml_whisper_cpp_wasm_or_companion",
    "native_aether_companion_or_onnx_export",
}
TIER_ORDER = {"Layer0": 0, "Nano": 1, "Feather": 2, "Spark": 3,
              "Prime": 4, "Apex": 5, "Master": 6}
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def production_gate_reasons(m: Dict[str, Any]) -> Tuple[str, ...]:
    """The lock is not production enablement. A model runs only after exact
    publisher pin + every file hash/bytes + measured resident peak + license
    + bench pass. OS-native instead needs offline bench pass."""
    reasons: List[str] = []
    if m.get("owner") != "aether":
        reasons.append("not_aether_owned")
    if m.get("lane") not in AETHER_LANES:
        reasons.append("no_aether_lane")
    if m.get("model_id") == "os-native":
        if m.get("bench_gate") != "pass":
            reasons.append("offline_unverified")
        if not m.get("production_enabled"):
            reasons.append("production_disabled")
        return tuple(reasons)
    if not m.get("repo"):
        reasons.append("repo_unpinned")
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
    if not m.get("resident_peak_mb"):
        reasons.append("resident_peak_unmeasured")
    if not m.get("license"):
        reasons.append("license_unverified")
    if m.get("bench_gate") != "pass":
        reasons.append("bench_not_passed")
    if not m.get("production_enabled"):
        reasons.append("production_disabled")
    return tuple(dict.fromkeys(reasons))


@dataclass
class HardwareProfile:
    backends: List[HardwareBackend] = field(default_factory=list)
    selected_backend: Optional[HardwareBackend] = None
    available_memory_mb: int = 0
    cpu_cores: int = 0
    is_mobile: bool = False
    total_memory_mb: int = 0
    platform: str = ""


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def load_registry(path: Path) -> List[ModelCandidate]:
    """Parse the locked aether_registry.json. Never invents a URL, hash,
    resident number, license or bench result."""
    if not path.is_file():
        logger.error("aether registry not found: %s", path)
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if "aether" not in str(data.get("owner") or "").lower():
        raise ValueError("registry owner must be aether")
    out: List[ModelCandidate] = []
    seen = set()
    for m in data.get("models", []):
        model_id = str(m.get("model_id") or "")
        if not model_id or model_id in seen:
            raise ValueError("duplicate/missing model_id in aether registry: %r" % model_id)
        seen.add(model_id)
        tier = str(m.get("tier") or "")
        files = tuple(dict(f) for f in (m.get("files") or []) if isinstance(f, dict))
        first = files[0] if files else {}
        resident = m.get("resident_peak_mb")
        reasons = production_gate_reasons(m)
        out.append(ModelCandidate(
            name=str(m.get("name") or model_id), repo_id=str(m.get("repo") or ""),
            filename=str(first.get("path") or m.get("filename") or ""),
            required_memory_mb=int(resident or _TIER_MEMORY_EST_MB.get(tier, 512)),
            supported_backends=list(m.get("supported_backends") or ["cpu", "cuda", "directml", "coreml"]),
            quality_rank=int(m.get("quality_rank") or _TIER_QUALITY.get(tier, 5)),
            speed_rank=int(m.get("speed_rank") or 5), model_id=model_id, tier=tier,
            languages=tuple(m.get("languages") or ()), adapter=str(m.get("lane") or ""),
            url=str(first.get("url") or ""), sha256=str(first.get("sha256") or ""),
            enabled=not reasons, memory_estimated=resident is None,
            role=str(m.get("role") or ""), lane=str(m.get("lane") or ""),
            primary_languages=tuple(m.get("primary_languages") or ()),
            download_mb=m.get("download_mb"), resident_peak_mb=resident,
            license=m.get("license"), bench_gate=m.get("bench_gate"),
            production_enabled=bool(m.get("production_enabled")), gate_reasons=reasons,
            revision=m.get("revision"), files=files, status=str(m.get("status") or "")))
    return out


class HardwareAccelerator:
    __slots__ = ("_profile", "_cache_dir", "_model_registry", "_registry_path")

    def __init__(self, registry_path: Optional[str] = None,
                 cache_dir: Optional[str] = None) -> None:
        self._profile = HardwareProfile()
        self._cache_dir = Path(cache_dir) if cache_dir else \
            Path.home() / ".cache" / "huggingface" / "hub"
        self._registry_path = Path(registry_path) if registry_path else \
            Path(__file__).parent / "aether_registry.json"
        self._model_registry = load_registry(self._registry_path)

    # -- detection --------------------------------------------------
    def _memory_mb(self) -> Tuple[int, int]:
        try:
            import psutil
            vm = psutil.virtual_memory()
            return int(vm.available / 1048576), int(vm.total / 1048576)
        except Exception:
            pass
        try:
            page = os.sysconf("SC_PAGE_SIZE")
            return int(os.sysconf("SC_AVPHYS_PAGES") * page / 1048576), \
                int(os.sysconf("SC_PHYS_PAGES") * page / 1048576)
        except Exception:
            return 4096, 4096

    def detect(self) -> HardwareProfile:
        available_mb, total_mb = self._memory_mb()
        # Locked rule: resident_peak_mb <= 70% of available free RAM.
        budget = int(max(0, available_mb) * 0.70)
        providers: Set[str] = set()
        try:
            import onnxruntime
            providers = set(onnxruntime.get_available_providers())
        except Exception:
            pass
        backends: List[HardwareBackend] = []
        if "CUDAExecutionProvider" in providers:
            # VRAM unknown without a GPU query: budget is an upper
            # bound, flagged memory_known=False. Never fake a number.
            backends.append(HardwareBackend("cuda", True, "float16", budget, 100,
                                            memory_known=False))
        if "DmlExecutionProvider" in providers:
            backends.append(HardwareBackend("directml", True, "float16", budget, 90))
        if "CoreMLExecutionProvider" in providers:
            backends.append(HardwareBackend("coreml", True, "float16", budget, 90))
        if "ROCMExecutionProvider" in providers:
            backends.append(HardwareBackend("rocm", True, "float16", budget, 85,
                                            memory_known=False))
        backends.append(HardwareBackend("cpu", True, "int8", budget, 10))
        backends.sort(key=lambda b: b.priority, reverse=True)
        self._profile = HardwareProfile(
            backends=backends, selected_backend=backends[0],
            available_memory_mb=available_mb, total_memory_mb=total_mb,
            cpu_cores=os.cpu_count() or 2, platform=platform.system())
        logger.info("hardware: backend=%s providers=%s avail_mb=%d budget_mb=%d",
                    backends[0].name, sorted(providers), available_mb, budget)
        return self._profile

    # legacy detectors kept as honest provider checks
    def _detect_metal(self) -> HardwareBackend:
        return self._backend_or_unavailable("coreml")

    def _detect_cuda(self) -> HardwareBackend:
        return self._backend_or_unavailable("cuda")

    def _detect_vulkan(self) -> HardwareBackend:
        # Stock onnxruntime has no Vulkan provider. Report unavailable.
        return HardwareBackend("vulkan", False, "", 0, 0)

    def _detect_cpu(self) -> HardwareBackend:
        return self._backend_or_unavailable("cpu")

    def _backend_or_unavailable(self, name: str) -> HardwareBackend:
        if not self._profile.backends:
            self.detect()
        for b in self._profile.backends:
            if b.name == name:
                return b
        return HardwareBackend(name, False, "", 0, 0)

    def _get_total_available_memory(self) -> int:
        return self._memory_mb()[0]

    def _load_model_registry(self) -> List[ModelCandidate]:
        return load_registry(self._registry_path)

    # -- selection --------------------------------------------------
    def find_cached_models(self) -> List[ModelCandidate]:
        if not self._cache_dir.is_dir():
            return []
        cached = []
        for model in self._model_registry:
            if not model.repo_id:
                continue
            repo_path = self._cache_dir / ("models--" + model.repo_id.replace("/", "--"))
            if repo_path.is_dir():
                cached.append(model)
        return cached

    def candidates(self) -> List[ModelCandidate]:
        return list(self._model_registry)

    def select_optimal_model(self, quality_mode: str = "balanced",
                             language: Optional[str] = None,
                             tier_cap: Optional[str] = None,
                             allow_master: bool = False,
                             allow_emergency: bool = False) -> ModelCandidate:
        """Best production-gated locked model for this device. Primary-language
        specialist first; resident peak within 70% free RAM; Master never
        default; emergency Whisper only when explicitly allowed. Raises when
        the gate is closed instead of picking an unpinned lock."""
        if not self._profile.selected_backend:
            self.detect()
        backend = self._profile.selected_backend
        budget = backend.memory_budget_mb if backend else 0
        cap = TIER_ORDER.get(tier_cap, 6) if tier_cap else 6
        lang = (language or "en").lower()
        pool = []
        for m in self._model_registry:
            if not m.enabled or TIER_ORDER.get(m.tier, 99) > cap:
                continue
            if m.is_optional_master and not allow_master:
                continue
            if m.is_emergency and not allow_emergency:
                continue
            if m.resident_peak_mb is not None and m.resident_peak_mb > budget:
                continue
            if m.model_id != "os-native" and m.memory_estimated:
                continue
            pool.append(m)
        if not pool:
            raise RuntimeError(
                "no production-gated Aether model fits resident budget %dMB "
                "(pin repo/revision/files+sha256+bytes, measure resident_peak_mb, "
                "verify license, pass bench, then production_enabled=true)" % budget)
        def lang_rank(m: ModelCandidate) -> int:
            if lang in [x.lower() for x in m.primary_languages]:
                return 0
            langs = [x.lower() for x in m.languages]
            if lang in langs or "*" in langs:
                return 1
            if any(x.startswith("broad") or x in ("multilingual", "multi") for x in langs):
                return 2
            return 3
        pool = [m for m in pool if lang_rank(m) < 3] or pool
        cached_ids = {m.model_id for m in self.find_cached_models()}
        def key(m: ModelCandidate):
            quality = -m.quality_rank if quality_mode != "max_speed" else -m.speed_rank
            return (lang_rank(m), 1 if m.is_emergency else 0, quality,
                    0 if m.model_id in cached_ids else 1,
                    m.resident_peak_mb or m.required_memory_mb, m.model_id)
        pool.sort(key=key)
        return pool[0]

    def get_inference_config(self) -> Dict:
        backend = self._profile.selected_backend
        if not backend:
            return {}
        return {
            "device": backend.name,
            "provider": _PROVIDER_BY_BACKEND.get(backend.name, "CPUExecutionProvider"),
            "compute_type": backend.compute_type,
            "cpu_threads": max(1, (self._profile.cpu_cores or 2) // 2),
            "num_workers": 1,
            "batch_size": 1,
            "memory_budget_mb": backend.memory_budget_mb,
        }


# ═══════════════════════════════════════════════════════════════════
# 4. Fusion glue (was axelr_hex_fusion.py)
# ═══════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class FusionConfig:
    enable_silero_vad: bool = True
    enable_hardware_acceleration: bool = True
    enable_context_injection: bool = True
    quality_mode: str = "balanced"
    idle_cpu_threshold_pct: float = 1.0
    vad: SileroVADConfig = field(default_factory=SileroVADConfig)
    registry_path: Optional[str] = None


@dataclass
class FusionMetrics:
    silero_vad_hits: int = 0
    silent_chunks_dropped: int = 0
    inference_latency_p50_ms: float = 0.0
    context_injection_count: int = 0
    active_backend: str = "unknown"
    selected_model: Optional[str] = None
    vad_backend: str = "energy"


class HexAetherFusion:
    __slots__ = ("config", "_vad_gate", "_hw_accel", "_context_injector",
                 "_hardware_profile", "_metrics", "_initialized",
                 "_fallback_active", "_vad_latency_ms")

    def __init__(self, config: Optional[FusionConfig] = None) -> None:
        self.config = config or FusionConfig()
        self._vad_gate = SileroVADGate(self.config.vad)
        self._hw_accel = HardwareAccelerator(self.config.registry_path)
        self._context_injector = ContextInjector()
        self._hardware_profile: Optional[HardwareProfile] = None
        self._metrics = FusionMetrics()
        self._initialized = False
        self._fallback_active = False
        self._vad_latency_ms: Deque[float] = deque(maxlen=128)

    def initialize_sync(self) -> bool:
        start = time.monotonic()
        if self.config.enable_hardware_acceleration:
            self._hardware_profile = self._hw_accel.detect()
            sel = self._hardware_profile.selected_backend
            self._metrics.active_backend = sel.name if sel else "none"
        if self.config.enable_silero_vad:
            ok = self._vad_gate.initialize()
            self._fallback_active = not ok
            self._metrics.vad_backend = self._vad_gate.backend
        # ContextInjector is NOT recreated: vocab added before
        # initialize() must survive it.
        self._initialized = True
        logger.info("fusion ready in %.1f ms vad=%s backend=%s",
                    (time.monotonic() - start) * 1000,
                    self._metrics.vad_backend, self._metrics.active_backend)
        return True

    async def initialize(self) -> bool:
        return await asyncio.to_thread(self.initialize_sync)

    def process_audio_chunk(self, audio_chunk: bytes) -> Tuple[bool, float]:
        """int16 LE mono bytes -> (forward_to_asr, confidence)."""
        if not self.config.enable_silero_vad or not self._initialized:
            return True, 1.0
        if len(audio_chunk) % 2:
            raise ValueError("int16 audio chunk has odd byte length")
        import numpy as np
        start = time.perf_counter()
        samples = np.frombuffer(audio_chunk, dtype=np.int16).astype(np.float32) / 32768.0
        result = self._vad_gate.process_frame(samples, self.config.vad.sample_rate)
        self._vad_latency_ms.append((time.perf_counter() - start) * 1000.0)
        if result.is_speech:
            self._metrics.silero_vad_hits += 1
        else:
            self._metrics.silent_chunks_dropped += 1
        return result.is_speech, result.confidence

    def get_decoder_biasing_context(self) -> Tuple[Dict, List[str], List[str]]:
        if not self.config.enable_context_injection or not self._initialized:
            return {}, [], []
        keywords, domain_hints, hints = self._context_injector.get_decoder_biasing_terms()
        self._metrics.context_injection_count += len(keywords)
        # Weight is decoder-specific; 10.0 is a placeholder the ASR
        # adapter must map to its own scale, not a universal value.
        return {k: 1.0 for k in keywords}, sorted(domain_hints), hints

    def apply_output_pipeline(self, raw_transcript: str) -> str:
        if not self.config.enable_context_injection or not self._initialized:
            return raw_transcript
        return self._context_injector.apply_pipeline_template(raw_transcript)

    def update_active_app_context(self, app_name: str, app_type: str, **kwargs) -> None:
        if not self.config.enable_context_injection or not self._initialized:
            return
        self._context_injector.update_active_window_context(AppContext(
            app_name=app_name, app_type=app_type, url=kwargs.get("url"),
            ide_language=kwargs.get("ide_language"),
            window_title=kwargs.get("window_title")))

    def get_inference_config(self) -> Dict:
        if not self.config.enable_hardware_acceleration or not self._hardware_profile:
            return {}
        return self._hw_accel.get_inference_config()

    def select_optimal_model(self, language: Optional[str] = None,
                             tier_cap: Optional[str] = None,
                             allow_master: bool = False,
                             allow_emergency: bool = False) -> Optional[str]:
        """Selected locked model_id, or None when gate/budget blocks all."""
        if not self.config.enable_hardware_acceleration:
            return None
        try:
            model = self._hw_accel.select_optimal_model(
                self.config.quality_mode, language, tier_cap=tier_cap,
                allow_master=allow_master, allow_emergency=allow_emergency)
        except RuntimeError as e:
            logger.warning("model selection: %s", e)
            self._metrics.selected_model = None
            return None
        self._metrics.selected_model = model.model_id
        if self._hardware_profile and self._hardware_profile.selected_backend:
            self._metrics.active_backend = self._hardware_profile.selected_backend.name
        return model.model_id

    def model_candidates(self) -> List[ModelCandidate]:
        return self._hw_accel.candidates()

    def add_custom_vocabulary_term(self, term: str) -> None:
        self._context_injector.add_custom_term(term)

    def add_domain_hint(self, domain: str) -> None:
        self._context_injector.add_domain_hint(domain)

    def get_metrics(self) -> FusionMetrics:
        metrics = replace(self._metrics)
        if self._vad_latency_ms:
            ordered = sorted(self._vad_latency_ms)
            metrics.inference_latency_p50_ms = ordered[len(ordered) // 2]
        return metrics

    def reset(self) -> None:
        self._vad_gate.reset()
        self._context_injector.reset()

    def dispose(self) -> None:
        self._vad_gate.dispose()
        self._initialized = False
