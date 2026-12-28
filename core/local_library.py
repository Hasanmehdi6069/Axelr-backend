# core/local_library.py
"""
AXELR — Local Model Library v2.2
================================
One user-facing catalog, three separate owners/lanes:
  Twin architecture models (classes 1A-5C), Aether STT models
  (tiers Nano/Feather/Spark/Prime/Apex/Master), and legacy direct
  GGUF candidates. They are displayed together here because the
  user asked for one library; ownership and class systems stay
  separate in every record.

Download rule: weights go Hugging Face -> user browser/companion.
Axelr backend never hosts or proxies weights. Browser lanes return
repo/file instructions to the client. Companion lanes download in
this module only when AXELR_LOCAL_COMPANION=1 or AXELR_SINGLE_USER=1.

Honesty rule: downloadable_now means exact HF repo+file(s) are known.
At install, HF metadata resolves immutable revision + exact bytes +
LFS SHA-256 and the pin is stored on device. production_enabled is
stricter: licence + measured resident + bench pass also required.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import quote, urlparse

from .twin_roster import MODEL_ROSTER, ROSTER_BY_ID, ModelSpec, TWIN_CLASSES_MB, class_for_pack_mb

logger = logging.getLogger("Axelr.local_library")

__all__ = [
    "LibraryCategory", "LibraryEntry", "KNOWN_SHA256", "CATALOG", "CATALOG_BY_ID",
    "models_dir", "installed_ids", "is_installed", "verify_installed",
    "DownloadState", "get_download", "download_model", "uninstall_model",
    "entry_to_dict", "audit", "LlamaCppManager", "LOCAL_LANE",
    "companion_mode", "direct_download_instruction", "resolve_hf_pin",
]

LibraryCategory = Literal["1A","1B","1C","2A","2B","3A","3B","4A","4B","5A","5B","5C","Layer0","Nano","Feather","Spark","Prime","Apex","Master"]

# Fill from the actual Hugging Face file hashes you ship. Empty = not downloadable.
KNOWN_SHA256: dict[str, str] = {}


@dataclass(frozen=True)
class LibraryEntry:
    id: str
    name: str
    category: LibraryCategory
    params: str
    quant: str
    size_mb: int
    ctx: int
    role: str
    description: str
    license: str
    download_url: str
    sha256: str
    hf_repo: str
    recommended_for: tuple[str, ...] = ()
    resident_mb: int = 0
    downloadable: bool = False
    revision: str = ""
    exact_bytes: int = 0
    lane: str = "companion_llama_cpp_gguf"
    owner: str = "twin"
    section: str = "legacy_candidate"
    class_code: str = ""
    aether_tier: str = ""
    niche: str = "chat"
    task: str = "chat"
    conditional: bool = False
    artifact_status: str = "pending_exact_hf_artifact"
    hf_file: str = ""
    files: tuple = ()
    downloadable_now: bool = False
    runnable_now: bool = False
    production_enabled: bool = False
    gate_reasons: tuple[str, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        # Twin class is pack class. Aether tier is separate. Resident
        # MB never recomputes either one.
        if self.owner == "twin":
            code = (self.class_code or self.category or "").upper()
            if code not in TWIN_CLASSES_MB:
                code = class_for_pack_mb(self.size_mb or 1)
            object.__setattr__(self, "class_code", code)
            object.__setattr__(self, "category", code)
        elif self.owner == "aether":
            tier = self.aether_tier or self.category
            object.__setattr__(self, "aether_tier", tier)
            object.__setattr__(self, "category", tier)
            object.__setattr__(self, "class_code", "")
        if not self.resident_mb:
            object.__setattr__(self, "resident_mb", int(self.size_mb or 0) + 256)
        sha = (self.sha256 or "").strip().lower()
        object.__setattr__(self, "sha256", sha if re.fullmatch(r"[0-9a-f]{64}", sha) else "")
        files = tuple(dict(f) for f in (self.files or ()) if isinstance(f, dict) and f.get("path"))
        if not files and self.hf_file:
            files = ({"path": self.hf_file, "bytes": self.exact_bytes or None,
                      "sha256": self.sha256 or None, "role": "model"},)
        object.__setattr__(self, "files", files)
        if files and not self.hf_file:
            object.__setattr__(self, "hf_file", str(files[0]["path"]))
        exact_known = bool(self.hf_repo and files)
        object.__setattr__(self, "downloadable_now", bool(self.downloadable_now or exact_known))
        object.__setattr__(self, "downloadable", bool(self.downloadable_now))
        if exact_known and self.artifact_status == "pending_exact_hf_artifact":
            object.__setattr__(self, "artifact_status",
                               "exact_hf_repo_file_known_revision_resolved_at_install")
        # Production is never inferred from downloadability.
        prod = bool(self.production_enabled and self.hf_repo and files
                    and self.revision and self.revision.lower() not in ("main","master","latest","head")
                    and all(f.get("bytes") and re.fullmatch(r"[0-9a-f]{64}", str(f.get("sha256") or "")) for f in files)
                    and self.license and self.license != "See model card")
        object.__setattr__(self, "production_enabled", prod)


def companion_mode() -> bool:
    return (os.environ.get("AXELR_LOCAL_COMPANION") == "1"
            or os.environ.get("AXELR_SINGLE_USER") == "1")


def direct_download_instruction(e: LibraryEntry) -> dict:
    """Client-direct HF instruction. No Axelr backend weight bytes."""
    files = [dict(f) for f in e.files]
    return {
        "mode": "client_direct_from_huggingface",
        "model_id": e.id, "owner": e.owner, "lane": e.lane,
        "class_code": e.class_code or None, "aether_tier": e.aether_tier or None,
        "hf_repo": e.hf_repo or None, "hf_file": e.hf_file or None,
        "files": files,
        "download_urls": [
            "https://huggingface.co/%s/resolve/%s/%s" % (
                e.hf_repo, e.revision or "main", quote(str(f["path"]), safe="/"))
            for f in files] if e.hf_repo else [],
        "downloadable_now": e.downloadable_now,
        "runnable_now": e.runnable_now,
        "production_enabled": e.production_enabled,
        "artifact_status": e.artifact_status,
        "gate_reasons": list(e.gate_reasons),
        "backend_hosts_weights": False,
    }


# ── Curated extras — models available for manual install but not
#    auto-routed by the twin engine. Users can install + select explicitly.
_EXTRA_MODELS: tuple[LibraryEntry, ...] = (
    LibraryEntry(
        id="llama32-3b", name="Llama-3.2-3B-Instruct", category="4B",
        params="3.2B", quant="Q4_K_M", size_mb=2100, ctx=8192, role="cap",
        description="Meta's 3B instruction-tuned model. Excellent general reasoning with a 128K context window.",
        license="Llama-3.2-Community", hf_repo="bartowski/Llama-3.2-3B-Instruct-GGUF",
        download_url="https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        sha256="", hf_file="Llama-3.2-3B-Instruct-Q4_K_M.gguf", lane="wllama_gguf_browser", runnable_now=True, section="direct_gguf_candidate",
        recommended_for=("4B", "reasoning", "coding"),
    ),
    LibraryEntry(
        id="phi3-mini", name="Phi-3-mini-4k-instruct", category="4B",
        params="3.8B", quant="Q4_K_M", size_mb=2400, ctx=4096, role="cap",
        description="Microsoft's Phi-3-mini. Strong reasoning and instruction following for its size.",
        license="MIT", hf_repo="microsoft/Phi-3-mini-4k-instruct-gguf",
        download_url="https://huggingface.co/microsoft/Phi-3-mini-4k-instruct-gguf/resolve/main/Phi-3-mini-4k-instruct-q4.gguf",
        sha256="", hf_file="Phi-3-mini-4k-instruct-q4.gguf", lane="wllama_gguf_browser", runnable_now=True, section="direct_gguf_candidate",
        recommended_for=("4B", "reasoning", "math"),
    ),
    LibraryEntry(
        id="mistral-7b", name="Mistral-7B-Instruct-v0.3", category="4B",
        params="7.2B", quant="Q4_K_M", size_mb=4400, ctx=32768, role="cap",
        description="Mistral's flagship 7B instruct model. Long context, strong coding.",
        license="Apache-2.0", hf_repo="bartowski/Mistral-7B-Instruct-v0.3-GGUF",
        download_url="https://huggingface.co/bartowski/Mistral-7B-Instruct-v0.3-GGUF/resolve/main/Mistral-7B-Instruct-v0.3-Q4_K_M.gguf",
        sha256="", hf_file="Mistral-7B-Instruct-v0.3-Q4_K_M.gguf", lane="companion_llama_cpp_gguf", runnable_now=True, section="direct_gguf_candidate",
        recommended_for=("4B", "coding", "long-context"),
    ),
    LibraryEntry(
        id="gemma2-2b", name="Gemma-2-2B-IT", category="3A",
        params="2.6B", quant="Q4_K_M", size_mb=1600, ctx=8192, role="reasoner",
        description="Google's Gemma-2 2B instruction-tuned. Balanced quality and speed.",
        license="Gemma-Terms-of-Use", hf_repo="bartowski/gemma-2-2b-it-GGUF",
        download_url="https://huggingface.co/bartowski/gemma-2-2b-it-GGUF/resolve/main/gemma-2-2b-it-Q4_K_M.gguf",
        sha256="", hf_file="gemma-2-2b-it-Q4_K_M.gguf", lane="wllama_gguf_browser", runnable_now=True, section="direct_gguf_candidate",
        recommended_for=("3A", "chat", "general"),
    ),
    LibraryEntry(
        id="qwen25-3b-instruct", name="Qwen2.5-3B-Instruct", category="4B",
        params="3.1B", quant="Q4_K_M", size_mb=2100, ctx=32768, role="cap",
        description="Qwen2.5-3B — multilingual, tool-calling, long context.",
        license="Apache-2.0", hf_repo="bartowski/Qwen2.5-3B-Instruct-GGUF",
        download_url="https://huggingface.co/bartowski/Qwen2.5-3B-Instruct-GGUF/resolve/main/Qwen2.5-3B-Instruct-Q4_K_M.gguf",
        sha256="", hf_file="Qwen2.5-3B-Instruct-Q4_K_M.gguf", lane="wllama_gguf_browser", runnable_now=True, section="direct_gguf_candidate",
        recommended_for=("4B", "multilingual", "tools"),
    ),
)


# ── Convert roster models into library entries ────────────────────────
_GFG_BASE = "https://huggingface.co/{repo}/resolve/{revision}/{file}"  # revision must be pinned

_ROSTER_HF_REPOS: dict[str, str] = {
    # populated from known GGUF mirrors; extend as needed
    "smollm2-135m":      "HuggingFaceTB/SmolLM2-135M-Instruct-GGUF",
    "smollm2-360m":      "HuggingFaceTB/SmolLM2-360M-Instruct-GGUF",
    "qwen25-05b":        "Qwen/Qwen2.5-0.5B-Instruct-GGUF",
    "qwen25-15b":        "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
    "qwen25-3b":         "Qwen/Qwen2.5-3B-Instruct-GGUF",
    "qwen25-7b":         "Qwen/Qwen2.5-7B-Instruct-GGUF",
    "gemma3-270m":       "unsloth/gemma-3-270m-it-GGUF",
    "granite4-350m":     "ibm-granite/granite-4.0-350m-GGUF",
    "tinylm-11b":        "TheBloke/TinyLlama-1.1B-Chat-v1.0-GGUF",
    "phi4-mini":         "bartowski/Phi-4-mini-instruct-GGUF",
    "deepseek-r1-distill-8b": "bartowski/DeepSeek-R1-Distill-Llama-8B-GGUF",
    "llama32-1b-cap":    "bartowski/Llama-3.2-1B-Instruct-GGUF",
}



def _roster_to_entry(m: ModelSpec) -> LibraryEntry:
    repo = _ROSTER_HF_REPOS.get(m.id, "")
    # Repo alone is not an artifact. Roster file names are local names,
    # not verified HF paths, so these stay pending until exact HF file
    # is pinned. Direct candidates below are the runnable floor.
    return LibraryEntry(
        id=m.id, name=m.name, category=m.category, class_code=m.category,
        params=_guess_params(m), quant=_guess_quant(m.file),
        size_mb=m.download_mb or m.weights_mb, resident_mb=m.total_mb,
        ctx=m.ctx, role=m.role, niche="chat", task="chat",
        description=f"{m.name} — legacy companion candidate, {m.ctx} token context.",
        license="See model card", hf_repo=repo, download_url="",
        sha256=KNOWN_SHA256.get(m.id, ""), lane="companion_llama_cpp_gguf",
        section="legacy_companion_candidate",
        artifact_status="pending_exact_hf_file" if repo else "pending_exact_hf_artifact",
        gate_reasons=("exact_hf_file_unpinned",) if repo else ("exact_hf_repo_unpinned","exact_hf_files_unpinned"),
        recommended_for=(m.category, m.role),
    )


_PARAM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([bm])\b", re.IGNORECASE)


def _guess_params(m: ModelSpec) -> str:
    match = _PARAM_RE.search(m.name)
    return f"{match.group(1)}{match.group(2).upper()}" if match else "n/a"


def _guess_quant(file: str) -> str:
    low = file.lower()
    for q in ("q8_0", "q6_k", "q5_k_m", "q5_k_s", "q4_k_m", "q4_k_s", "q3_k_m",
              "q3_k_s", "q2_k", "iq4_xs", "iq3_m", "iq2_xxs", "iq2_xs",
              "iq2_m", "iq1_s", "iq1_m", "fp16"):
        if q in low:
            return q.upper()
    return "unknown"


# Exact repo+file direct floor. These are candidate/runnable, not
# production-locked. Browser wllama and companion llama.cpp share them.
_DIRECT_GGUF: tuple[LibraryEntry, ...] = (
    LibraryEntry(id="smollm2-135m-q8-direct", name="SmolLM2-135M-Instruct Q8_0",
        category="1A", class_code="1A", params="135M", quant="Q8_0", size_mb=145,
        ctx=2048, role="floor", niche="chat", task="chat",
        description="Emergency browser floor. Architecture rejects SmolLM2-135M as Twin primary.",
        license="See model card", download_url="", sha256="",
        hf_repo="HuggingFaceTB/SmolLM2-135M-Instruct-GGUF",
        hf_file="smollm2-135m-instruct-q8_0.gguf", lane="wllama_gguf_browser",
        section="direct_gguf_candidate", runnable_now=True),
    LibraryEntry(id="granite-4-0-h-350m-q4-k-m", name="Granite-4.0-H-350M Q4_K_M",
        category="1B", class_code="1B", params="350M", quant="Q4_K_M", size_mb=223,
        ctx=4096, role="primary", niche="chat", task="chat",
        description="Twin 1B clean router/chat primary.",
        license="See model card", download_url="", sha256="",
        hf_repo="ibm-granite/granite-4.0-h-350m-GGUF",
        hf_file="granite-4.0-h-350m-Q4_K_M.gguf", lane="wllama_gguf_browser",
        section="twin_architecture", runnable_now=True),
    LibraryEntry(id="qwen3-0-6b-q8-direct", name="Qwen3-0.6B Q8_0",
        category="2A", class_code="2A", params="0.6B", quant="Q8_0", size_mb=639,
        ctx=8192, role="candidate", niche="chat", task="chat",
        description="Direct Q8 candidate. Architecture 1C lock is Qwen3-0.6B Q4 pack.",
        license="See model card", download_url="", sha256="",
        hf_repo="Qwen/Qwen3-0.6B-GGUF", hf_file="Qwen3-0.6B-Q8_0.gguf",
        lane="wllama_gguf_browser", section="direct_gguf_candidate", runnable_now=True),
    LibraryEntry(id="qwen2-5-coder-0-5b-q8-direct", name="Qwen2.5-Coder-0.5B Q8_0",
        category="2A", class_code="2A", params="0.5B", quant="Q8_0", size_mb=531,
        ctx=8192, role="candidate", niche="code_fim", task="coding",
        description="Direct Q8 candidate. Architecture 1C lock is Q4 FIM pack.",
        license="See model card", download_url="", sha256="",
        hf_repo="gaianet/Qwen2.5-Coder-0.5B-Instruct-GGUF",
        hf_file="Qwen2.5-Coder-0.5B-Instruct-Q8_0.gguf",
        lane="wllama_gguf_browser", section="direct_gguf_candidate", runnable_now=True),
)


def _registry_paths(env_name: str, filename: str) -> list[Path]:
    out = []
    raw = (os.environ.get(env_name) or "").strip()
    if raw:
        out.append(Path(raw).expanduser())
    here = Path(__file__).resolve()
    out += [here.parent / filename, here.parent.parent / filename,
            Path.cwd() / filename, Path.cwd() / "core" / filename]
    return out


def _load_registry(env_name: str, filename: str) -> dict:
    for path in _registry_paths(env_name, filename):
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    return data
        except Exception as exc:
            logger.warning("registry_load_failed path=%s error=%s", path, exc)
    return {"models": []}


def _entry_from_registry(m: dict, owner: str) -> LibraryEntry | None:
    try:
        mid = str(m.get("entry_id") or m.get("id") or m.get("model_id") or "").strip()
        if not mid:
            return None
        size = int(round(float(m.get("download_mb") or m.get("claimed_total_mb") or m.get("size_mb") or 0)))
        files = tuple(dict(f) for f in (m.get("files") or []) if isinstance(f, dict))
        lane = str(m.get("lane") or ("native_aether_companion_or_onnx_export" if owner == "aether" else "companion_llama_cpp_gguf"))
        niche = str(m.get("niche") or ("stt_audio" if owner == "aether" else "chat"))
        return LibraryEntry(
            id=mid, name=str(m.get("name") or mid),
            category=(str(m.get("aether_tier") or m.get("tier") or "Nano") if owner == "aether"
                      else str(m.get("class_code") or m.get("cls") or "2B")),
            class_code="" if owner == "aether" else str(m.get("class_code") or m.get("cls") or ""),
            aether_tier=str(m.get("aether_tier") or m.get("tier") or "") if owner == "aether" else "",
            params="n/a", quant="pack", size_mb=size, ctx=4096,
            role=str(m.get("role") or "specialist"), niche=niche, task=niche,
            description=str(m.get("notes") or f"{m.get('name') or mid} — {niche} {m.get('role') or ''}").strip(),
            license=str(m.get("license") or "See model card"),
            download_url="", sha256="", hf_repo=str(m.get("repo") or ""),
            revision=str(m.get("revision") or ""), files=files,
            hf_file=str(m.get("filename") or (files[0].get("path") if files else "")),
            lane=lane, owner=owner,
            section="aether_architecture" if owner == "aether" else "twin_architecture",
            conditional=bool(m.get("conditional")),
            artifact_status=str(m.get("artifact_status") or "pending_exact_hf_artifact"),
            downloadable_now=bool(m.get("downloadable_now")),
            runnable_now=bool(m.get("runnable_now")),
            production_enabled=bool(m.get("production_enabled")),
            gate_reasons=tuple(str(x) for x in (m.get("gate_reasons") or ())),
            notes=str(m.get("notes") or ""),
            recommended_for=tuple(x for x in [m.get("class_code"), m.get("aether_tier"), niche, m.get("role")] if x),
        )
    except Exception as exc:
        logger.warning("registry_entry_skipped owner=%s error=%s", owner, exc)
        return None


def _build_catalog() -> tuple[LibraryEntry, ...]:
    by_id: dict[str, LibraryEntry] = {}
    def add(e: LibraryEntry | None) -> None:
        if e is not None and e.id not in by_id:
            by_id[e.id] = e
    # Architecture first: it wins ID collisions over legacy candidates.
    for m in _load_registry("AXELR_TWIN_REGISTRY", "axelr_model_registry.json").get("models", []):
        add(_entry_from_registry(m, "twin"))
    for m in _load_registry("AXELR_AETHER_REGISTRY", "aether_model_registry.json").get("models", []):
        add(_entry_from_registry(m, "aether"))
    for e in _DIRECT_GGUF:
        add(e)
    for e in _EXTRA_MODELS:
        add(e)
    for m in MODEL_ROSTER:
        if not m.rejected:
            add(_roster_to_entry(m))
    return tuple(by_id.values())


CATALOG: tuple[LibraryEntry, ...] = _build_catalog()
CATALOG_BY_ID: dict[str, LibraryEntry] = {e.id: e for e in CATALOG}
if len(CATALOG_BY_ID) != len(CATALOG):
    raise RuntimeError("Duplicate library model ids")


def models_dir(*, create: bool = True) -> Path:
    raw = (os.environ.get("AXELR_MODELS_DIR") or "").strip()
    if raw:
        d = Path(raw).expanduser().resolve()
    elif (os.environ.get("WORKSPACE_ROOT") or "").strip():
        d = (Path(os.environ["WORKSPACE_ROOT"]).expanduser() / "models").resolve()
    else:
        d = (Path(__file__).resolve().parent.parent / "models").resolve()
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def _partial_dir() -> Path:
    d = models_dir(create=True) / ".partial"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _entry_files(entry: LibraryEntry) -> list[dict]:
    if entry.files:
        return [dict(f) for f in entry.files]
    m = ROSTER_BY_ID.get(entry.id)
    if m:
        return [{"path": Path(m.file).name, "bytes": None, "sha256": None, "role": "model"}]
    if entry.download_url:
        return [{"path": Path(urlparse(entry.download_url).path).name,
                 "bytes": None, "sha256": None, "role": "model"}]
    return [{"path": f"{entry.id}.gguf", "bytes": None, "sha256": None, "role": "model"}]


def _model_dir(entry: LibraryEntry) -> Path:
    return models_dir(create=False) / entry.id


def _file_for(entry: LibraryEntry) -> Path:
    files = _entry_files(entry)
    return _model_dir(entry) / str(files[0]["path"])


def _legacy_path(entry: LibraryEntry) -> Path:
    files = _entry_files(entry)
    return models_dir(create=False) / Path(str(files[0]["path"])).name


def _path_ok(path: Path, spec: dict) -> bool:
    try:
        size = path.stat().st_size
        if size <= 4:
            return False
        exact = int(spec.get("bytes") or 0)
        if exact and size != exact:
            return False
        if str(spec.get("path") or "").lower().endswith(".gguf"):
            with open(path, "rb") as fh:
                if fh.read(4) != b"GGUF":
                    return False
        return True
    except OSError:
        return False


def _installed_path(entry: LibraryEntry) -> Optional[Path]:
    files = _entry_files(entry)
    paths = [_model_dir(entry) / str(f["path"]) for f in files]
    if all(_path_ok(p, f) for p, f in zip(paths, files)):
        return paths[0]
    # Legacy single-file root layout from earlier installs.
    if len(files) == 1 and _path_ok(_legacy_path(entry), files[0]):
        return _legacy_path(entry)
    return None


def verify_installed(model_id: str, *, full_hash: bool = False) -> dict:
    entry = CATALOG_BY_ID.get(model_id)
    if not entry:
        return {"model_id": model_id, "installed": False, "reason": "unknown_model"}
    path = _installed_path(entry)
    if path is None:
        return {"model_id": model_id, "installed": False, "reason": "missing_or_invalid_pack"}
    out = {"model_id": model_id, "installed": True, "bytes": path.stat().st_size,
           "path": str(path), "sha256_verified": False}
    if full_hash:
        pin = _read_pin(entry)
        specs = (pin or {}).get("files") or _entry_files(entry)
        for spec in specs:
            expected = str(spec.get("sha256") or "").lower()
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                out["reason"] = "no_pinned_sha256"
                return out
            fp = _model_dir(entry) / str(spec["path"])
            if not fp.is_file() and len(specs) == 1:
                fp = path
            h = hashlib.sha256()
            with open(fp, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != expected:
                out.update(installed=False, reason="sha256_mismatch")
                return out
        out["sha256_verified"] = True
    return out


def installed_ids() -> set[str]:
    return {e.id for e in CATALOG if _installed_path(e) is not None}


def is_installed(model_id: str) -> bool:
    e = CATALOG_BY_ID.get(model_id)
    return bool(e and _installed_path(e) is not None)


@dataclass
class DownloadState:
    model_id: str
    status: str = "pending"
    downloaded_bytes: int = 0
    total_bytes: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str | None = None
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_dict(self) -> dict:
        pct = (self.downloaded_bytes / self.total_bytes * 100.0) if self.total_bytes else 0.0
        return {"model_id": self.model_id, "status": self.status,
                "downloaded_bytes": self.downloaded_bytes,
                "total_bytes": self.total_bytes, "percent": round(pct, 1),
                "started_at": self.started_at, "finished_at": self.finished_at,
                "error": self.error, "task_id": self.task_id}


_DOWNLOADS: dict[str, DownloadState] = {}
_DOWNLOAD_LOCKS: dict[str, tuple] = {}


def _download_lock(model_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    current = _DOWNLOAD_LOCKS.get(model_id)
    if current is None or current[0] is not loop:
        lock = asyncio.Lock()
        _DOWNLOAD_LOCKS[model_id] = (loop, lock)
        return lock
    return current[1]


def get_download(model_id: str) -> DownloadState | None:
    return _DOWNLOADS.get(model_id)


def _pin_path(entry: LibraryEntry) -> Path:
    return models_dir(create=False) / ".pins" / f"{entry.id}.json"


def _read_pin(entry: LibraryEntry) -> dict | None:
    try:
        data = json.loads(_pin_path(entry).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def resolve_hf_pin(entry: LibraryEntry) -> dict:
    """Resolve exact repo+file(s) to immutable HF revision/bytes/SHA.

    This is the missing production step that previously made every
    model undownloadable: pinning happens from publisher metadata at
    install time, then is stored on device and reused.
    """
    if not entry.hf_repo or not entry.files:
        raise ValueError(f"{entry.id} has no exact HF repo+file artifact yet")
    cached = _read_pin(entry)
    if cached and cached.get("repo") == entry.hf_repo and cached.get("revision"):
        return cached
    import httpx
    url = "https://huggingface.co/api/models/%s" % quote(entry.hf_repo, safe="/")
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        resp = await client.get(url, params={"blobs": "true"})
        resp.raise_for_status()
        data = resp.json()
    revision = str(data.get("sha") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError("Hugging Face metadata did not return an immutable revision")
    siblings = {str(x.get("rfilename")): x for x in (data.get("siblings") or []) if isinstance(x, dict)}
    files = []
    for spec in entry.files:
        path = str(spec["path"])
        sib = siblings.get(path)
        if not sib:
            raise RuntimeError(f"Exact HF file not found in {entry.hf_repo}: {path}")
        lfs = sib.get("lfs") or {}
        exact = int(lfs.get("size") or sib.get("size") or spec.get("bytes") or 0)
        sha = str(lfs.get("oid") or spec.get("sha256") or "").lower()
        files.append({"path": path, "bytes": exact or None,
                      "sha256": sha if re.fullmatch(r"[0-9a-f]{64}", sha) else None,
                      "role": spec.get("role") or "model"})
    pin = {"model_id": entry.id, "owner": entry.owner, "lane": entry.lane,
           "class_code": entry.class_code or None, "aether_tier": entry.aether_tier or None,
           "repo": entry.hf_repo, "revision": revision, "files": files,
           "resolved_at": int(time.time()), "source": "huggingface_metadata"}
    pin_path = _pin_path(entry)
    pin_path.parent.mkdir(parents=True, exist_ok=True)
    pin_path.write_text(json.dumps(pin, indent=2), encoding="utf-8")
    return pin


def _verify_file(path: Path, spec: dict) -> None:
    exact = int(spec.get("bytes") or 0)
    if exact and path.stat().st_size != exact:
        raise RuntimeError("Downloaded size does not match HF exact_bytes")
    if str(spec.get("path") or "").lower().endswith(".gguf"):
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                raise RuntimeError("Downloaded file is not a GGUF model")
    expected = str(spec.get("sha256") or "").lower()
    if re.fullmatch(r"[0-9a-f]{64}", expected):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        if h.hexdigest() != expected:
            raise RuntimeError("SHA-256 mismatch after download")


async def download_model(model_id: str) -> DownloadState:
    """Companion-only HF direct download. Browser lanes must use
    direct_download_instruction() in the client; hosted backend must
    never download/store weights."""
    entry = CATALOG_BY_ID.get(model_id)
    if not entry:
        raise ValueError(f"Unknown model: {model_id}")
    if not companion_mode():
        raise PermissionError("companion_required: Axelr backend does not host or download weights")
    if not entry.downloadable_now:
        raise ValueError(f"{model_id} is catalog-locked but exact HF repo+file is not pinned yet")
    lock = _download_lock(model_id)
    async with lock:
        installed = _installed_path(entry)
        if installed is not None:
            size = sum((_model_dir(entry) / str(f["path"])).stat().st_size
                       for f in _entry_files(entry)
                       if (_model_dir(entry) / str(f["path"])).is_file()) or installed.stat().st_size
            st = DownloadState(model_id=model_id, status="done",
                               downloaded_bytes=size, total_bytes=size,
                               finished_at=time.time())
            _DOWNLOADS[model_id] = st
            return st
        st = DownloadState(model_id=model_id, status="resolving_hf_pin")
        _DOWNLOADS[model_id] = st
        try:
            pin = await resolve_hf_pin(entry)
            files = pin["files"]
            total = sum(int(f.get("bytes") or 0) for f in files)
            st.total_bytes = total
            if total and shutil.disk_usage(models_dir(create=True)).free < total:
                raise RuntimeError("Not enough free disk space for this model")
            import httpx
            st.status = "downloading"
            timeout = httpx.Timeout(connect=15.0, read=60.0, write=60.0, pool=15.0)
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                for spec in files:
                    rel = str(spec["path"])
                    dest = _model_dir(entry) / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if _path_ok(dest, spec):
                        st.downloaded_bytes += dest.stat().st_size
                        continue
                    partial = _partial_dir() / (entry.id + "__" + rel.replace("/", "__") + ".part")
                    exact = int(spec.get("bytes") or 0)
                    resume_from = partial.stat().st_size if partial.exists() else 0
                    if exact and resume_from > exact:
                        partial.unlink(missing_ok=True)
                        resume_from = 0
                    url = "https://huggingface.co/%s/resolve/%s/%s" % (
                        pin["repo"], pin["revision"], quote(rel, safe="/"))
                    headers = {"Range": "bytes=%d-" % resume_from} if resume_from else {}
                    async with client.stream("GET", url, headers=headers) as resp:
                        if not (resume_from and resp.status_code == 416):
                            resp.raise_for_status()
                            append = bool(resume_from and resp.status_code == 206)
                            if not append:
                                st.downloaded_bytes -= resume_from
                                resume_from = 0
                            st.downloaded_bytes += resume_from
                            with open(partial, "ab" if append else "wb") as f:
                                async for chunk in resp.aiter_bytes(chunk_size=1 << 18):
                                    st.downloaded_bytes += len(chunk)
                                    if total and st.downloaded_bytes > total:
                                        raise RuntimeError("Download exceeds HF exact size")
                                    f.write(chunk)
                                f.flush()
                                os.fsync(f.fileno())
                    st.status = "verifying"
                    await asyncio.to_thread(_verify_file, partial, spec)
                    partial.replace(dest)
                    st.status = "downloading"
            manifest = dict(pin)
            manifest.update(name=entry.name, niche=entry.niche, task=entry.task,
                            conditional=entry.conditional, production_enabled=entry.production_enabled)
            (_model_dir(entry) / "axelr-model.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8")
            st.status = "done"
            st.finished_at = time.time()
            if total:
                st.downloaded_bytes = total
        except asyncio.CancelledError:
            st.status, st.error, st.finished_at = "error", "cancelled_resumable", time.time()
            raise
        except Exception as exc:
            st.status, st.error, st.finished_at = "error", str(exc)[:300], time.time()
        return st


def uninstall_model(model_id: str) -> bool:
    entry = CATALOG_BY_ID.get(model_id)
    if not entry:
        return False
    active = _DOWNLOADS.get(model_id)
    if active and active.status in ("pending", "resolving_hf_pin", "downloading", "verifying"):
        raise RuntimeError(f"{model_id} is downloading; cancel before uninstall")
    if _LLAMA_CURRENT_MODEL == model_id and _LLAMA_PROCESS is not None and _LLAMA_PROCESS.poll() is None:
        raise RuntimeError(f"{model_id} is serving; stop llama-server before uninstall")
    removed = False
    model_dir = _model_dir(entry)
    if model_dir.is_dir():
        shutil.rmtree(model_dir)
        removed = True
    try:
        _legacy_path(entry).unlink()
        removed = True
    except FileNotFoundError:
        pass
    _DOWNLOADS.pop(model_id, None)
    return removed


LOCAL_LANE = "local_library_all_lanes"

def entry_to_dict(e: LibraryEntry, *, include_installed: bool = True,
                  include_source: bool = False) -> dict:
    d = asdict(e)
    d["files"] = [dict(f) for f in e.files]
    d["gate_reasons"] = list(e.gate_reasons)
    d["recommended_for"] = list(e.recommended_for)
    if not include_source:
        d.pop("download_url", None)
        d.pop("sha256", None)
    d["entry_id"] = e.id
    d["cls"] = e.class_code or e.aether_tier or e.category
    d["runtime"] = e.lane
    d["downloadable_now"] = e.downloadable_now
    d["direct"] = direct_download_instruction(e)
    d["installed"] = (_installed_path(e) is not None) if include_installed else None
    dl = get_download(e.id)
    d["download"] = dl.to_dict() if dl else None
    return d


# ── llama.cpp Server Manager ──────────────────────────────────────────
# Companion-only. Loopback bind, per-start API key, no CORS wildcard,
# health-gated start, async-safe stop. TwinEngine owns its own resident
# slots; this manager is the Local Library manual-serve path and must
# never run the same model concurrently with Twin on low RAM.
import secrets
import signal
import subprocess


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


_LLAMA_PROCESS: Optional[subprocess.Popen] = None
_LLAMA_CURRENT_MODEL: Optional[str] = None
_LLAMA_API_KEY: str = ""
_LLAMA_LOCK: Optional[asyncio.Lock] = None
_LLAMA_LOCK_LOOP = None
_LLAMA_PORT = _env_int("AXELR_LLAMA_PORT", 8081, 1, 65535)
_LLAMA_HOST = "127.0.0.1"  # never env-overridable to a public bind


def _llama_lock() -> asyncio.Lock:
    global _LLAMA_LOCK, _LLAMA_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _LLAMA_LOCK is None or _LLAMA_LOCK_LOOP is not loop:
        _LLAMA_LOCK = asyncio.Lock()
        _LLAMA_LOCK_LOOP = loop
    return _LLAMA_LOCK


class LlamaCppManager:
    """Automatic llama.cpp server startup and lifecycle (companion)."""

    @staticmethod
    def _find_llama_server() -> Optional[Path]:
        raw = (os.environ.get("AXELR_LLAMA_PATH") or os.environ.get("LLAMA_SERVER") or "").strip()
        candidates = []
        if raw:
            candidates.append(Path(raw).expanduser())
        found = shutil.which("llama-server.exe" if os.name == "nt" else "llama-server")
        if found:
            candidates.append(Path(found))
        root = Path(__file__).resolve().parent.parent
        candidates += [
            root / "bin" / ("win" if os.name == "nt" else "linux") / ("llama-server.exe" if os.name == "nt" else "llama-server"),
            root / "bin" / ("llama-server.exe" if os.name == "nt" else "llama-server"),
            Path.cwd() / ("llama-server.exe" if os.name == "nt" else "llama-server"),
        ]
        for c in candidates:
            try:
                if c.is_file() and (os.name == "nt" or os.access(c, os.X_OK)):
                    return c.resolve()
            except OSError:
                continue
        return None

    @staticmethod
    async def _wait_health(timeout_s: float = 30.0) -> bool:
        import httpx
        deadline = time.monotonic() + timeout_s
        async with httpx.AsyncClient(timeout=2.0) as client:
            while time.monotonic() < deadline:
                if _LLAMA_PROCESS is None or _LLAMA_PROCESS.poll() is not None:
                    return False
                try:
                    r = await client.get("http://%s:%d/health" % (_LLAMA_HOST, _LLAMA_PORT))
                    if r.status_code == 200:
                        return True
                except Exception:
                    pass
                await asyncio.sleep(0.25)
        return False

    @staticmethod
    async def _terminate_locked() -> None:
        global _LLAMA_PROCESS, _LLAMA_CURRENT_MODEL, _LLAMA_API_KEY
        proc, _LLAMA_PROCESS = _LLAMA_PROCESS, None
        _LLAMA_CURRENT_MODEL = None
        _LLAMA_API_KEY = ""
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.terminate()
        except Exception:
            pass
        try:
            await asyncio.to_thread(proc.wait, 5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.to_thread(proc.wait, 5)
            except Exception:
                pass

    @staticmethod
    async def start_server(model_id: str) -> dict:
        global _LLAMA_PROCESS, _LLAMA_CURRENT_MODEL, _LLAMA_API_KEY
        async with _llama_lock():
            entry = CATALOG_BY_ID.get(model_id)
            if not entry:
                return {"status": "error", "message": "Model %s not found" % model_id}
            if entry.owner != "twin" or entry.lane not in ("wllama_gguf_browser", "companion_llama_cpp_gguf", "companion_llama_cpp_mmproj"):
                return {"status": "error", "message": "Model %s is not a llama.cpp chat model (owner=%s lane=%s)" % (model_id, entry.owner, entry.lane)}
            model_path = _installed_path(entry)
            if not model_path:
                return {"status": "error", "message": "Model %s not installed or not a valid GGUF" % model_id}
            if _LLAMA_PROCESS is not None and _LLAMA_PROCESS.poll() is None:
                if _LLAMA_CURRENT_MODEL == model_id:
                    return {"status": "running", "model_id": model_id, "port": _LLAMA_PORT}
                await LlamaCppManager._terminate_locked()
            elif _LLAMA_PROCESS is not None:
                _LLAMA_PROCESS = None
                _LLAMA_CURRENT_MODEL = None
            llama_bin = LlamaCppManager._find_llama_server()
            if not llama_bin:
                return {"status": "warning",
                        "message": "llama-server not found. Install the signed Axelr companion or llama.cpp and set AXELR_LLAMA_PATH.",
                        "model_id": model_id}
            _LLAMA_API_KEY = secrets.token_urlsafe(32)
            ctx = max(512, min(int(entry.ctx or 4096), _env_int("AXELR_LLAMA_CTX", 8192, 512, 131072)))
            cmd = [
                str(llama_bin), "-m", str(model_path),
                "--host", _LLAMA_HOST, "--port", str(_LLAMA_PORT),
                "--api-key", _LLAMA_API_KEY,
                "--ctx-size", str(ctx),
                "--parallel", "1",
                "--n-gpu-layers", str(_env_int("AXELR_LLAMA_GPU_LAYERS", 0, 0, 999)),
                "--cont-batching",
            ]
            for spec in _entry_files(entry):
                if spec.get("role") == "mmproj" or "mmproj" in str(spec.get("path", "")).lower():
                    cmd += ["--mmproj", str(_model_dir(entry) / str(spec["path"]))]
                    break
            kwargs = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            try:
                _LLAMA_PROCESS = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
                _LLAMA_CURRENT_MODEL = model_id
            except Exception as exc:
                _LLAMA_PROCESS = None
                _LLAMA_CURRENT_MODEL = None
                _LLAMA_API_KEY = ""
                return {"status": "error", "message": str(exc)[:300]}
            if not await LlamaCppManager._wait_health():
                await LlamaCppManager._terminate_locked()
                return {"status": "error", "message": "llama-server did not become healthy", "model_id": model_id}
            logger.info("llama_server_started model=%s port=%d", model_id, _LLAMA_PORT)
            return {"status": "started", "model_id": model_id, "port": _LLAMA_PORT,
                    "pid": _LLAMA_PROCESS.pid if _LLAMA_PROCESS else None}

    @staticmethod
    async def stop_server() -> dict:
        async with _llama_lock():
            stopped = _LLAMA_CURRENT_MODEL
            if _LLAMA_PROCESS is None:
                return {"status": "not_running"}
            await LlamaCppManager._terminate_locked()
            return {"status": "stopped", "model_id": stopped}

    @staticmethod
    def get_status() -> dict:
        running = _LLAMA_PROCESS is not None and _LLAMA_PROCESS.poll() is None
        return {"running": running,
                "current_model": _LLAMA_CURRENT_MODEL if running else None,
                "port": _LLAMA_PORT,
                "pid": _LLAMA_PROCESS.pid if running and _LLAMA_PROCESS else None}

    @staticmethod
    async def proxy_chat_completion(request_body: dict) -> dict:
        if not isinstance(request_body, dict):
            raise ValueError("request body must be an object")
        if request_body.get("stream"):
            raise ValueError("streaming is not supported on this route")
        messages = request_body.get("messages")
        if not isinstance(messages, list) or not messages or len(messages) > 64:
            raise ValueError("messages must be a non-empty list")
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") not in ("system", "user", "assistant", "tool"):
                raise ValueError("bad message role")
            if not isinstance(msg.get("content"), (str, list)):
                raise ValueError("bad message content")
        status = LlamaCppManager.get_status()
        if not status["running"]:
            raise RuntimeError("llama-server is not running")
        body = {
            "model": status["current_model"],
            "messages": messages,
            "stream": False,
            "temperature": max(0.0, min(2.0, float(request_body.get("temperature", 0.7)))),
            "max_tokens": max(1, min(4096, int(request_body.get("max_tokens", 1024)))),
        }
        import httpx
        url = "http://%s:%d/v1/chat/completions" % (_LLAMA_HOST, _LLAMA_PORT)
        headers = {"Authorization": "Bearer " + _LLAMA_API_KEY} if _LLAMA_API_KEY else {}
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(url, json=body, headers=headers)
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            raise RuntimeError("llama.cpp server error: %s" % str(exc)[:300]) from exc

def audit() -> dict:
    from collections import Counter
    return {"catalog_size": len(CATALOG),
            "downloadable_now": sum(1 for e in CATALOG if e.downloadable_now),
            "runnable_now": sum(1 for e in CATALOG if e.runnable_now),
            "production_enabled": sum(1 for e in CATALOG if e.production_enabled),
            "installed": sorted(installed_ids()),
            "owners": dict(Counter(e.owner for e in CATALOG)),
            "lanes": dict(Counter(e.lane for e in CATALOG)),
            "twin_classes": dict(Counter(e.class_code for e in CATALOG if e.owner == "twin")),
            "aether_tiers": dict(Counter(e.aether_tier for e in CATALOG if e.owner == "aether")),
            "companion_mode": companion_mode(),
            "backend_hosts_weights": False,
            "llama_server": LlamaCppManager.get_status()}
