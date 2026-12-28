# core/axelr_aether_bridge.py
"""
AXELR v2.2 — Twin-Engine -> Aether bridge (single STT owner: Aether)
=====================================================================
Twin-Engine owns NO speech-to-text models. `stt_audio` is forwarded to
core/axelr_aether.engine (serve-ipc) over a local IPC socket. There is
no Twin STT fallback and no silent cloud fallback: if Aether is absent,
the caller gets an honest AetherUnavailable error.

Selection policy (locked):
  language first, category second, mode third.
  One ASR resident at a time. Resident peak <= 0.70 x available free RAM.
  Cleanup LLM runs sequentially after ASR unloads on low-RAM devices and
  reuses a compatible Qwen3/Qwen3.5 GGUF already in the Twin cache.
  Below Prime the UI must show Lite Mode. Unsupported language returns
  "not supported yet" — never a hallucinated transcript.

Env:
  AXELR_AETHER_IPC_SOCKET   path to Aether serve-ipc Unix socket
  AXELR_REGISTRY            path to axelr_registry.json (v2.2)
  AXELR_MODELS_DIR          Twin local model cache dir (cleanup reuse)
"""
from __future__ import annotations

import asyncio
import difflib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

TIER_CAPS_MB = {"nano": 60, "feather": 170, "spark": 450,
                "prime": 1001, "apex": 2501, "master": 5001}
TIER_ORDER = ["layer0", "nano", "feather", "spark", "prime", "apex", "master"]
PLAN_TIER_CAP = {"guest": "spark", "free": "spark", "pro": "prime",
                 "business": "apex", "enterprise": "master"}

# Purged from Twin forever. Presence in a Twin registry is a build error.
TWIN_STT_PURGE = (
    "whisper-large-v3-turbo", "parakeet-tdt", "nemotron-3.5-streaming",
    "canary-qwen-2.5b", "oriserve", "superwhisper-s1-mini",
    "whisper-large", "parakeet", "nemotron-30b", "voxtral", "kyutai",
    "ishiki", "granite-stt", "canary", "ark",
)

# Language -> preferred Aether model ids, best first, per tier ceiling.
# Language first: a Hindi request never resolves to an English specialist.
LANGUAGE_PREFERENCE: dict[str, tuple[str, ...]] = {
    "hi":    ("maya-transcribe-q4", "qwen3-asr-1-7b-q5", "qwen3-asr-0-6b-q5",
              "indicconformer-120m-int8", "shruti-hindi-stt", "vosk-small"),
    "en-hi": ("maya-transcribe-q4", "qwen3-asr-1-7b-q5", "qwen3-asr-0-6b-q5"),
    "en":    ("cohere-transcribe-2-q5", "cohere-transcribe-2-nano-q4",
              "phonon-2-5-english", "moonshine-v2-medium-streaming",
              "moonshine-v2-tiny-streaming"),
    "ru":    ("qwen3-asr-1-7b-q5", "qwen3-asr-0-6b-q5", "gigaam-v4-rnn-t-int8",
              "vosk-small"),
    "zh":    ("fireredasr2-aed-fp16", "sensevoice-small-q4", "qwen3-asr-1-7b-q5"),
    "ja":    ("sensevoice-small-q4", "moonshine-v2-tiny-streaming",
              "qwen3-asr-0-6b-q5"),
    "ko":    ("sensevoice-small-q4", "qwen3-asr-0-6b-q5"),
    "es":    ("moonshine-v2-tiny-streaming", "phonon-2-5-25-european",
              "cohere-transcribe-2-nano-q4"),
    "tr":    ("qwen3-asr-0-6b-q5", "qwen3-asr-1-7b-q5"),
    "id":    ("qwen3-asr-0-6b-q5", "qwen3-asr-1-7b-q5"),
}
INDIC = {"bn", "mr", "te", "ta", "ur", "gu", "kn", "ml", "pa", "or"}
EUROPEAN = {"de", "fr", "it", "pt", "nl", "pl", "sv", "da", "no", "fi",
            "cs", "sk", "hu", "ro", "bg", "hr", "sl", "lt", "lv", "et",
            "el", "uk", "ca", "eu", "gl"}


class AetherUnavailable(RuntimeError):
    """Aether engine absent/unreachable. Twin must not fall back to own STT."""


class UnsupportedLanguage(RuntimeError):
    pass


@dataclass(frozen=True)
class AetherSelection:
    model_id: str
    tier: str
    lite_mode: bool                 # True below Prime -> UI shows Lite Mode
    resident_mb_est: int
    download_mb: float
    already_downloaded: bool
    reason: str


@dataclass
class AetherResult:
    text: str
    language: str
    model_id: str
    lite_mode: bool
    uncertain: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


def normalize_language(language: str) -> str:
    lang = (language or "").strip().lower().replace("_", "-")
    if lang in ("hinglish", "hi-en", "en-hi", "hi-latn"):
        return "en-hi"
    if lang.startswith("en"):
        return "en"
    if lang.startswith("hi"):
        return "hi"
    return lang.split("-")[0]


def _normalize_registry(data: dict[str, Any]) -> dict[str, Any]:
    """Accept v2.2-final, v2.2, Twin-lane, and legacy STT-only schemas.

    One contract out: aether_stt_models + twin_models. Legacy files must
    never silently produce an empty Aether catalog (false unsupported)."""
    if "aether_stt_models" in data or "twin_models" in data:
        data.setdefault("aether_stt_models", [])
        data.setdefault("twin_models", [])
        return data
    models = data.get("models") or []
    aether, twin = [], []
    for m in models:
        niches = m.get("niches") or []
        if m.get("owner") == "aether" or m.get("niche") == "stt_audio" \
                or "STT_AUDIO" in niches or m.get("adapter"):
            aether.append({
                "id": m.get("id") or m.get("entry_id"),
                "tier": str(m.get("tier") or "spark").lower(),
                "download_mb": m.get("download_mb") or m.get("claimed_total_mb") or 0,
                "resident_mb_est": m.get("resident_mb") or m.get("resident_peak_mb") or 0,
                "languages": m.get("languages") or [],
                "role": m.get("role") or "candidate",
                "enabled": False,  # legacy entries are never auto-enabled
            })
        else:
            twin.append({"id": m.get("id") or m.get("entry_id"),
                         "niche": (niches[0].lower() if niches else "chat"),
                         "owner": "twin"})
    return {**data, "aether_stt_models": aether, "twin_models": twin,
            "_normalized_from_legacy_schema": True}


def load_registry(path: Optional[str] = None) -> dict[str, Any]:
    candidates = [path] if path else [
        os.environ.get("AXELR_REGISTRY", ""),
        "axelr_registry.json", "axelr_registry_v2_2.json",
        "core/axelr_registry.json",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            data = _normalize_registry(
                json.loads(Path(cand).read_text(encoding="utf-8")))
            assert_no_twin_stt(data)
            return data
    raise FileNotFoundError(
        "axelr_registry.json not found; set AXELR_REGISTRY. "
        "Server serves this manifest only, never weights.")


def assert_no_twin_stt(registry: dict[str, Any]) -> None:
    """Build-time guard: Twin registry must contain zero STT models."""
    def purged(model_id: str) -> bool:
        mid = model_id.lower()
        return any(mid == p or mid.startswith(p + "-") or ("-" + p + "-") in mid
                   for p in TWIN_STT_PURGE)
    bad = [m.get("id") for m in registry.get("twin_models", [])
           if m.get("niche") == "stt_audio" or purged(str(m.get("id", "")))]
    if bad:
        raise ValueError(f"Twin STT fluff present, purge required: {bad}")


def _candidates(language: str) -> tuple[str, ...]:
    if language in LANGUAGE_PREFERENCE:
        return LANGUAGE_PREFERENCE[language]
    if language in INDIC:
        return ("indicconformer-120m-int8", "qwen3-asr-0-6b-q5")
    if language in EUROPEAN:
        return ("cohere-transcribe-2-q5", "fluid-speech-pro",
                "phonon-2-5-25-european", "cohere-transcribe-2-nano-q4")
    return ()


def select_aether_model(
    registry: dict[str, Any],
    *,
    language: str,
    available_ram_mb: int,
    plan: str = "free",
    mode: str = "final",                    # "live" | "final"
    downloaded_ids: frozenset[str] = frozenset(),
    thermal_throttled: bool = False,
    battery_saver: bool = False,
) -> AetherSelection:
    """Language first, category second, mode third. Never exceeds RAM gate."""
    lang = normalize_language(language)
    prefs = _candidates(lang)
    if not prefs:
        raise UnsupportedLanguage(f"not supported yet: {language}")
    by_id = {m["id"]: m for m in registry.get("aether_stt_models", [])}
    cap_tier = PLAN_TIER_CAP.get((plan or "free").lower(), "spark")
    if thermal_throttled or battery_saver:
        # Degrade live partials / tier before final quality.
        idx = max(TIER_ORDER.index("nano"), TIER_ORDER.index(cap_tier) - 1)
        cap_tier = TIER_ORDER[idx]
    cap_idx = TIER_ORDER.index(cap_tier)
    ram_budget = int(0.70 * max(0, available_ram_mb))

    # Live partials: Moonshine streaming where language matches, Prime+ final
    # re-decode is handled by Aether; never co-resident on Spark or below.
    ordered = list(prefs)
    if mode == "live" and lang == "en":
        ordered.sort(key=lambda i: 0 if "moonshine" in i else 1)

    for model_id in ordered:
        m = by_id.get(model_id)
        if not m:
            continue
        tier = m["tier"]
        if TIER_ORDER.index(tier) > cap_idx:
            continue
        if m["download_mb"] > TIER_CAPS_MB.get(tier, 0):
            continue                      # ceiling violation: never select
        if int(m.get("resident_mb_est") or 0) > ram_budget:
            continue                      # resident peak gate
        return AetherSelection(
            model_id=model_id, tier=tier,
            lite_mode=TIER_ORDER.index(tier) < TIER_ORDER.index("prime"),
            resident_mb_est=int(m.get("resident_mb_est") or 0),
            download_mb=float(m["download_mb"]),
            already_downloaded=model_id in downloaded_ids,
            reason=f"language={lang} plan_cap={cap_tier} ram_budget={ram_budget}MB",
        )
    raise UnsupportedLanguage(
        f"not supported yet: {language} within {cap_tier} / {ram_budget}MB RAM gate")


def cleanup_spec(tier: str, models_dir: Optional[str] = None) -> dict[str, Any]:
    """Sequential cleanup LLM. Reuse Twin-cache Qwen3 GGUF before downloading."""
    spec = {"spark": ("qwen3-0.6b-q4", 397), "prime": ("qwen3-0.6b-q4", 397),
            "feather": (None, 0), "nano": (None, 0),
            "apex": ("qwen3-1.7b-q4", 1110), "master": ("qwen3-4b-q4", None)}
    model, mb = spec.get(tier, (None, 0))
    if model is None:
        return {"model": None, "mode": "rules_only_punctuation"}
    cache = Path(models_dir or os.environ.get("AXELR_MODELS_DIR", "models"))
    reuse = None
    if cache.is_dir():
        for f in sorted(cache.glob("*.gguf")):
            n = f.name.lower()
            if ("qwen3" in n or "qwen3.5" in n) and "asr" not in n:
                reuse = str(f)
                break
    return {"model": model, "download_mb": mb, "reuse_twin_cache": reuse,
            "run_after_asr_unload": True,
            "never_alter": ["meaning", "names", "numbers", "language"]}


def apply_dictionary(text: str, hotwords: tuple[str, ...] = ()) -> str:
    """Deterministic fuzzy post-ASR correction for names/terms/identifiers."""
    if not hotwords or not text:
        return text
    out = []
    for token in text.split(" "):
        core = token.strip(".,!?;:")
        match = difflib.get_close_matches(core, hotwords, n=1, cutoff=0.86)
        out.append(token.replace(core, match[0]) if match and core else token)
    return " ".join(out)


async def _ipc_call(payload: dict[str, Any], timeout_s: float = 120.0) -> dict[str, Any]:
    """JSON-lines IPC to core/axelr_aether.engine serve-ipc. No fallback."""
    sock_path = os.environ.get("AXELR_AETHER_IPC_SOCKET", "")
    if not sock_path:
        raise AetherUnavailable(
            "Aether IPC not configured (AXELR_AETHER_IPC_SOCKET). "
            "Twin has no STT fallback by design.")
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(sock_path), timeout=5.0)
    except (OSError, asyncio.TimeoutError) as exc:
        raise AetherUnavailable(f"Aether engine unreachable: {exc}") from exc
    try:
        writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout_s)
    finally:
        writer.close()
    if not line:
        raise AetherUnavailable("Aether engine closed IPC without a result")
    result = json.loads(line.decode("utf-8"))
    if result.get("error") == "unsupported_language":
        raise UnsupportedLanguage("not supported yet")
    if result.get("error"):
        raise AetherUnavailable(str(result["error"]))
    return result


async def twin_stt_audio(
    audio_path_or_prompt: str,
    *,
    language: str = "en",
    script: str = "mixed",                  # hinglish: devanagari|latin|mixed
    plan: str = "free",
    available_ram_mb: int = 4096,
    mode: str = "final",
    hotwords: tuple[str, ...] = (),
    downloaded_ids: frozenset[str] = frozenset(),
    registry: Optional[dict[str, Any]] = None,
) -> AetherResult:
    """The ONLY Twin STT entry point. Delegates everything to Aether."""
    reg = registry if registry is not None else load_registry()
    sel = select_aether_model(
        reg, language=language, available_ram_mb=available_ram_mb,
        plan=plan, mode=mode, downloaded_ids=downloaded_ids)
    result = await _ipc_call({
        "method": "transcribe",
        "audio": audio_path_or_prompt,
        "language": normalize_language(language),
        "script": script,
        "model_id": sel.model_id,
        "tier": sel.tier,
        "mode": mode,
        "hotwords": list(hotwords),
        "pipeline": {"capture_hz": 16000, "pre_roll_ms": 300,
                     "vad": "silero-v5", "vad_window_ms": 32,
                     "min_speech_ms": 400, "endpoint_silence_ms": [350, 700],
                     "one_asr_resident": True,
                     "cleanup": cleanup_spec(sel.tier)},
        # Low-confidence re-decode only with an already-downloaded backup.
        "allow_backup_redecode": bool(downloaded_ids - {sel.model_id}),
    })
    text = apply_dictionary(str(result.get("text", "")), hotwords)
    return AetherResult(text=text, language=normalize_language(language),
                        model_id=sel.model_id, lite_mode=sel.lite_mode,
                        uncertain=bool(result.get("uncertain")), raw=result)


__all__ = ["AetherResult", "AetherSelection", "AetherUnavailable",
           "UnsupportedLanguage", "TWIN_STT_PURGE", "apply_dictionary",
           "assert_no_twin_stt", "cleanup_spec", "load_registry",
           "normalize_language", "select_aether_model", "twin_stt_audio"]
