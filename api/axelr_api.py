# api/axelr_api.py
"""
AXELR API Master — core + Local Library + BYOK (one file, three routers)
=========================================================================
Merged from: axelr_api.py + local_library.py + byok_proxy.py
             (twin_bridge.py was byte-identical to local_library.py — delete it;
              if a real twin bridge existed, it was overwritten before this merge)

Mount:
    from api.axelr_api import router, library_router, byok_router
    app.include_router(router)          # /api/axelr/*
    app.include_router(library_router)  # /api/local-library/*
    app.include_router(byok_router)     # /api/byok/*

Auth contract (now actually enforced everywhere it was claimed):
auth middleware sets request.state.user_id and request.state.plan.
Client-supplied tier is ignored. Single-user companion installs set
AXELR_SINGLE_USER=1 (owner='local') and may set AXELR_LOCAL_LIBRARY_PLAN.
Without either, protected routes are 401, never guessed.
Public by design: GET /api/axelr/health, /templates,
GET /api/local-library/catalog[/{id}]. Everything else needs an owner.

BYOK was rewritten, not just moved. Old version: one global vault shared by
every user, no auth, SHA-256 as KDF, and /proxy faked success. New version:
per-user vault file, PBKDF2-HMAC-SHA256 (600k) + random salt, session expiry,
real proxy to an allowlist of OpenAI-compatible providers only (no custom
base_url = no SSRF). Old data/byok_vault/vault.enc is incompatible and
unattributable to a user: delete it, users re-add keys. Non-streaming only.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

try:
    from core.axelr_core import (  # type: ignore
        TEMPLATES, MemoryStore, ahe_elite_checks, ahe_health,
        ahe_verify_extract, classify_task, execute_task,
    )
except ImportError:  # flat layout fallback
    from axelr_core import (  # type: ignore
        TEMPLATES, MemoryStore, ahe_elite_checks, ahe_health,
        ahe_verify_extract, classify_task, execute_task,
    )

# Library deps are guarded: if twin_roster/local_library core is missing,
# library routes 503 but core/memory/AHE routes stay up.
try:
    from core.local_library import (  # type: ignore
        CATALOG, CATALOG_BY_ID, LlamaCppManager, audit, companion_mode,
        direct_download_instruction, download_model, entry_to_dict,
        get_download, installed_ids, is_installed, uninstall_model,
    )
    from core.twin_roster import tier_allows  # type: ignore
    _LIBRARY_ERROR: Optional[str] = None
except Exception as _exc:  # noqa: BLE001 - reported via /health, not swallowed
    try:
        from local_library import (  # type: ignore
            CATALOG, CATALOG_BY_ID, LlamaCppManager, download_model, entry_to_dict,
            get_download, installed_ids, is_installed, uninstall_model,
        )
        from twin_roster import tier_allows  # type: ignore
        _LIBRARY_ERROR = None
    except Exception:
        CATALOG = CATALOG_BY_ID = LlamaCppManager = None  # type: ignore
        _LIBRARY_ERROR = f"{type(_exc).__name__}: {_exc}"[:200]

logger = logging.getLogger("Axelr.api")
router = APIRouter(prefix="/api/axelr", tags=["axelr"])
library_router = APIRouter(prefix="/api/local-library", tags=["local-library"])
byok_router = APIRouter(prefix="/api/byok", tags=["byok"])
axelr_router = router  # convenience alias

_store: Optional[MemoryStore] = None
_CHAT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_hits: dict[str, deque] = defaultdict(deque)


# --------------------------------------------------------------------- auth
def _owner(request: Request) -> str:
    user = getattr(request.state, "user_id", None)
    if user:
        return str(user)
    if os.environ.get("AXELR_SINGLE_USER") == "1":
        return "local"
    raise HTTPException(401, "authentication_required")


def _plan(request: Request) -> str:
    # Authenticated plan wins. Env plan is single-user companion only and
    # must never upgrade an authenticated guest on a hosted deployment.
    plan = getattr(request.state, "plan", None)
    if plan:
        return str(plan).strip().lower()
    if os.environ.get("AXELR_SINGLE_USER") == "1":
        return (os.environ.get("AXELR_LOCAL_LIBRARY_PLAN") or "free").strip().lower()
    return "guest"


def _chat(chat_id: str) -> str:
    if not _CHAT_RE.match(chat_id or ""):
        raise HTTPException(422, "bad_chat_id")
    return chat_id


def _rate_limit_key(key: str, limit: int, window: float = 60.0) -> None:
    """In-memory, single-worker only. Multi-worker needs Redis; stated, not hidden."""
    now = time.time()
    if len(_hits) > 4096:  # bound memory: drop expired buckets
        for stale in [k for k, b in _hits.items() if not b or b[-1] < now - window]:
            del _hits[stale]
    bucket = _hits[key]
    while bucket and bucket[0] < now - window:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(429, "rate_limited")
    bucket.append(now)


def _rate_limit(owner: str) -> None:
    try:
        limit = max(1, int(os.environ.get("AXELR_EXECUTE_PER_MINUTE", "30")))
    except ValueError:
        limit = 30
    _rate_limit_key(owner, limit)


def store() -> MemoryStore:
    global _store
    if _store is None:
        _store = MemoryStore()
    return _store


def _guard(fn):
    try:
        return fn()
    except PermissionError:
        raise HTTPException(403, "chat_not_owned")
    except ValueError as exc:
        raise HTTPException(422, str(exc))


async def _guard_async(coro_fn):
    try:
        return await coro_fn()
    except PermissionError:
        raise HTTPException(403, "chat_not_owned")
    except ValueError as exc:
        raise HTTPException(422, str(exc))


# ============================================================ core / Twin API
class ExecuteRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    chat_id: str = "default"
    workspace: str = Field(default="core", max_length=40)
    task_type: Optional[str] = Field(default=None, max_length=40)
    template_id: Optional[str] = Field(default=None, max_length=60)
    turns: list[dict] = Field(default_factory=list, max_length=40)
    use_memory: bool = True


class MemoryRequest(BaseModel):
    chat_id: str = "default"
    summary: str = Field(min_length=1, max_length=2000)
    ttl_hours: float = Field(default=720, gt=0, le=24 * 365)


class InstructionRequest(BaseModel):
    chat_id: str = "default"
    key: str = Field(min_length=1, max_length=80)
    value: str = Field(max_length=4000)


class FileRequest(BaseModel):
    chat_id: str = "default"
    file_name: str = Field(min_length=1, max_length=200)
    file_type: str = Field(default="", max_length=60)
    text: str = Field(min_length=1, max_length=2 * 1024 * 1024)


class QuoteRequest(BaseModel):
    chat_id: str = "default"
    quote: str = Field(min_length=8, max_length=2000)


class VerifyExtractRequest(BaseModel):
    document_id: str = Field(min_length=1, max_length=128)
    document_type: str = Field(default="text", max_length=20)
    query: str = Field(min_length=1, max_length=4000)
    target_fields: list[str] = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2 * 1024 * 1024)
    workspace: str = Field(default="data", max_length=40)
    value_shapes: dict = Field(default_factory=dict)


class EliteCheckRequest(BaseModel):
    claim_text: str = Field(min_length=1, max_length=8000)
    source_text: str = Field(min_length=1, max_length=200000)


@router.get("/health")
async def health():
    try:
        from core.twin_engine import twin_health_payload  # type: ignore
        payload = twin_health_payload()
        twin = {k: payload.get(k) for k in ("status","success","score","available","fast_model","elite_model","models_dir","installed_models","next_steps")}
    except Exception as exc:  # noqa: BLE001
        twin = {"status": "unavailable", "error": str(exc)[:200]}
    library = {"status": "ok", **audit()} if _LIBRARY_ERROR is None else \
        {"status": "unavailable", "error": _LIBRARY_ERROR}
    return {"ok": True, "core": "axelr_core", "templates": len(TEMPLATES),
            "twin": twin, "library": library}


@router.get("/templates")
async def templates():
    return {"templates": [{"id": tid, "name": t["name"], "category": t["category"],
                           "schema": t["schema"]} for tid, t in TEMPLATES.items()]}


@router.post("/execute")
async def execute(req: ExecuteRequest, request: Request):
    owner, plan, chat = _owner(request), _plan(request), _chat(req.chat_id)
    _rate_limit(owner)
    if sum(len(str(t)) for t in req.turns) > 32000:
        raise HTTPException(422, "turns_too_large")
    if req.template_id and req.template_id not in TEMPLATES:
        raise HTTPException(422, "unknown_template")
    try:
        from core.twin_engine import execute_local_inference, twin_health_payload  # type: ignore
        if twin_health_payload().get("status") not in ("ok", "ready_to_start"):
            raise HTTPException(503, "twin_engine_unavailable")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("axelr_execute twin import failed: %s", exc)
        raise HTTPException(503, "twin_engine_unavailable")
    return await _guard_async(lambda: execute_task(
        execute_local_inference, req.prompt, owner_id=owner, chat_id=chat, plan=plan,
        workspace=req.workspace, task_type=req.task_type, template_id=req.template_id,
        turns=req.turns, store=store(), use_memory=req.use_memory))


@router.post("/memory")
async def add_memory(req: MemoryRequest, request: Request):
    owner = _owner(request)
    mid = _guard(lambda: store().add_memory(owner, _chat(req.chat_id), req.summary,
                                            ttl_hours=req.ttl_hours))
    return {"ok": True, "id": mid}


@router.get("/memory/search")
async def search_memory(request: Request, q: str, chat_id: str = "default", limit: int = 3):
    limit = max(1, min(limit, 50))
    owner = _owner(request)
    return {"results": _guard(lambda: store().search_memory(owner, _chat(chat_id), q[:500], limit))}


@router.delete("/memory/expired")
async def purge_expired(request: Request):
    return {"ok": True, "purged": store().purge_expired(_owner(request))}


@router.put("/instructions")
async def set_instruction(req: InstructionRequest, request: Request):
    owner = _owner(request)
    return {"ok": True, **_guard(lambda: store().set_instruction(
        owner, _chat(req.chat_id), req.key, req.value))}


@router.get("/instructions")
async def get_instructions(request: Request, chat_id: str = "default"):
    owner = _owner(request)
    return {"instructions": _guard(lambda: store().get_instructions(owner, _chat(chat_id)))}


@router.post("/files")
async def index_file(req: FileRequest, request: Request):
    """Text in, indexed sections out. PDF/XLSX extraction happens before this."""
    owner = _owner(request)
    return {"ok": True, **_guard(lambda: store().index_file(
        owner, _chat(req.chat_id), req.file_name, req.text, req.file_type))}


@router.get("/files/search")
async def search_files(request: Request, q: str, chat_id: str = "default", limit: int = 5):
    limit = max(1, min(limit, 50))
    owner = _owner(request)
    return {"results": _guard(lambda: store().search_files(owner, _chat(chat_id), q[:500], limit))}


@router.get("/files/{file_id}/sections/{section_id}")
async def get_section(file_id: str, section_id: int, request: Request):
    section = store().get_section(_owner(request), file_id, section_id)
    if not section:
        raise HTTPException(404, "section_not_found")
    return section


@router.post("/verify-quote")
async def verify_quote(req: QuoteRequest, request: Request):
    owner = _owner(request)
    matches = _guard(lambda: store().verify_quote(owner, _chat(req.chat_id), req.quote))
    return {"grounded": bool(matches), "matches": matches}


@router.get("/classify")
async def classify(request: Request, q: str):
    _owner(request)
    return classify_task(q[:2000])


@router.get("/stats")
async def stats(request: Request, days: int = 7):
    return store().stats(_owner(request), days=max(1, min(days, 90)))


@router.get("/ahe/health")
async def ahe_health_route(request: Request):
    _owner(request)
    return ahe_health()


def _registry_data(owner: str) -> dict:
    filename = "aether_model_registry.json" if owner == "aether" else "axelr_model_registry.json"
    env = os.environ.get("AXELR_AETHER_REGISTRY" if owner == "aether" else "AXELR_TWIN_REGISTRY", "")
    candidates = []
    if env:
        candidates.append(Path(env).expanduser())
    here = Path(__file__).resolve()
    candidates += [here.parent / filename, here.parent.parent / filename,
                   here.parent.parent / "core" / filename, Path.cwd() / filename,
                   Path.cwd() / "core" / filename]
    for path in candidates:
        if path.is_file() and path.name == filename:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                raise HTTPException(503, "registry_unreadable")
    raise HTTPException(503, "registry_missing:" + filename)


@router.get("/registry")
async def registry_manifest(request: Request, owner: str = "twin"):
    _owner(request)
    _rate_limit_key("registry:" + _owner(request), 30)
    if owner not in ("twin", "aether"):
        raise HTTPException(400, "owner_must_be_twin_or_aether")
    return _registry_data(owner)


@router.get("/registry/twin")
async def twin_registry_manifest(request: Request):
    _owner(request)
    return _registry_data("twin")


@router.get("/registry/aether")
async def aether_registry_manifest(request: Request):
    _owner(request)
    return _registry_data("aether")


class TwinGenerateRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=32000)
    workspace: str = Field(default="core", max_length=40)
    task_type: str = Field(default="chat", max_length=40)


@router.get("/twin/health")
async def twin_health(request: Request):
    _owner(request)
    try:
        from core.twin_engine import twin_health_payload  # type: ignore
    except ImportError:
        from twin_engine import twin_health_payload  # type: ignore
    return twin_health_payload()


@router.post("/twin/generate")
async def twin_generate(req: TwinGenerateRequest, request: Request):
    owner, plan = _owner(request), _plan(request)
    _rate_limit(owner)
    try:
        from core.twin_engine import execute_local_inference, twin_health_payload  # type: ignore
    except ImportError:
        from twin_engine import execute_local_inference, twin_health_payload  # type: ignore
    payload = twin_health_payload()
    if payload.get("status") not in ("ok", "ready_to_start"):
        raise HTTPException(503, {"error": "twin_engine_unavailable", "health": payload})
    text = await execute_local_inference(req.workspace, req.task_type, req.prompt, tier=plan)
    if not text:
        raise HTTPException(503, {"error": "twin_no_response", "health": twin_health_payload()})
    return {"success": True, "text": text, "response": text, "health": twin_health_payload()}


@router.post("/verify-extract")
async def verify_extract(req: VerifyExtractRequest, request: Request):
    """AHE extraction. Plan comes from auth, never the client.
    Inside AHE: deterministic first, cloud providers primary, local fallback."""
    owner, plan = _owner(request), _plan(request)
    _rate_limit(owner)
    return await _guard_async(lambda: ahe_verify_extract(
        document_id=req.document_id, document_type=req.document_type,
        query=req.query, target_fields=req.target_fields, text=req.text,
        plan=plan, workspace=req.workspace, value_shapes=req.value_shapes))


@router.post("/ahe/elite-checks")
async def elite_checks(req: EliteCheckRequest, request: Request):
    _rate_limit(_owner(request))
    return _guard(lambda: ahe_elite_checks(req.claim_text, req.source_text))


# ======================================================== Local Library API
def _library_owner(request: Request) -> str:
    # A plan env var alone is not authentication. Single-user mode is
    # handled inside _owner via AXELR_SINGLE_USER=1.
    return _owner(request)


def _require_library() -> None:
    if _LIBRARY_ERROR is not None:
        raise HTTPException(503, "local_library_unavailable")


@library_router.get("/catalog")
async def list_catalog(category: Optional[str] = None, q: Optional[str] = None,
                       owner: Optional[str] = None, class_code: Optional[str] = None,
                       aether_tier: Optional[str] = None, lane: Optional[str] = None,
                       niche: Optional[str] = None, downloadable: Optional[bool] = None,
                       runnable: Optional[bool] = None, conditional: Optional[bool] = None):
    _require_library()
    entries = CATALOG
    if owner:
        entries = tuple(e for e in entries if e.owner == owner.strip().lower())
    if category:
        cat = category.strip()
        entries = tuple(e for e in entries if e.category.lower() == cat.lower()
                        or e.class_code.lower() == cat.lower() or e.aether_tier.lower() == cat.lower())
    if class_code:
        entries = tuple(e for e in entries if e.class_code.upper() == class_code.strip().upper())
    if aether_tier:
        entries = tuple(e for e in entries if e.aether_tier.lower() == aether_tier.strip().lower())
    if lane:
        entries = tuple(e for e in entries if e.lane == lane.strip())
    if niche:
        entries = tuple(e for e in entries if e.niche == niche.strip())
    if downloadable is not None:
        entries = tuple(e for e in entries if e.downloadable_now is downloadable)
    if runnable is not None:
        entries = tuple(e for e in entries if e.runnable_now is runnable)
    if conditional is not None:
        entries = tuple(e for e in entries if e.conditional is conditional)
    if q:
        low = q[:100].lower()
        entries = tuple(e for e in entries if low in e.name.lower() or low in e.id.lower() or low in e.niche.lower())
    return {
        "count": len(entries),
        "counts": {"total": len(CATALOG),
                   "downloadable_now": sum(1 for e in CATALOG if e.downloadable_now),
                   "runnable_now": sum(1 for e in CATALOG if e.runnable_now),
                   "production_enabled": sum(1 for e in CATALOG if e.production_enabled),
                   "owners": dict(Counter(e.owner for e in CATALOG)),
                   "twin_classes": dict(Counter(e.class_code for e in CATALOG if e.owner == "twin")),
                   "aether_tiers": dict(Counter(e.aether_tier for e in CATALOG if e.owner == "aether")),
                   "lanes": dict(Counter(e.lane for e in CATALOG))},
        "backend_hosts_weights": False,
        "models": [entry_to_dict(e, include_installed=False) for e in entries],
    }


@library_router.get("/catalog/{model_id}")
async def get_model(model_id: str):
    _require_library()
    entry = CATALOG_BY_ID.get(model_id)
    if not entry:
        raise HTTPException(404, "Model not found")
    return entry_to_dict(entry, include_installed=False)


@library_router.get("/installed")
async def list_installed(request: Request):
    _require_library()
    _library_owner(request)  # device state is not public (was unauthenticated)
    ids = installed_ids()
    return {
        "count": len(ids),
        "ids": sorted(ids),
        "models": [entry_to_dict(CATALOG_BY_ID[i]) for i in ids if i in CATALOG_BY_ID],
    }


@library_router.post("/install/{model_id}")
async def install(model_id: str, background: BackgroundTasks, request: Request):
    _require_library()
    _library_owner(request)  # was plan-only: a guest plan could trigger downloads
    entry = CATALOG_BY_ID.get(model_id)
    if not entry:
        raise HTTPException(404, "Model not found")
    if entry.owner == "twin" and not tier_allows(_plan(request), entry.class_code):
        raise HTTPException(403, f"Twin {entry.class_code} models need a higher plan")
    if not entry.downloadable_now:
        raise HTTPException(409, {"error": "exact_hf_artifact_not_pinned_yet",
                                  "model": entry_to_dict(entry, include_installed=False)})
    if entry.lane in ("wllama_gguf_browser", "webllm_mlc_browser", "browser_onnx_or_companion"):
        return {"status": "client_direct_download_required",
                "direct": direct_download_instruction(entry),
                "model": entry_to_dict(entry, include_installed=False)}
    if not companion_mode():
        return {"status": "companion_required",
                "message": "Axelr backend does not host/download weights. Install via signed companion or browser lane.",
                "direct": direct_download_instruction(entry),
                "model": entry_to_dict(entry, include_installed=False)}
    if is_installed(model_id):
        return {"status": "already_installed", "model": entry_to_dict(entry)}
    _rate_limit_key("install:" + _library_owner(request), 10)
    current = get_download(model_id)
    if current and current.status in ("pending", "downloading", "verifying"):
        return {"status": "already_downloading", "download": current.to_dict()}
    background.add_task(download_model, model_id)
    return {"status": "started", "model_id": model_id, "direct": direct_download_instruction(entry)}


@library_router.get("/status/{model_id}")
async def download_status(model_id: str, request: Request):
    _require_library()
    _library_owner(request)
    if model_id not in CATALOG_BY_ID:
        raise HTTPException(404, "Model not found")
    state = get_download(model_id)
    if state is None:
        return {"model_id": model_id,
                "status": "done" if is_installed(model_id) else "not_installed"}
    return state.to_dict()


@library_router.delete("/uninstall/{model_id}")
async def uninstall(model_id: str, request: Request):
    _require_library()
    _library_owner(request)
    if model_id not in CATALOG_BY_ID:
        raise HTTPException(404, "Model not found")
    if _plan(request) == "guest" and os.environ.get("AXELR_SINGLE_USER") != "1":
        raise HTTPException(403, "Sign in to manage installed models")
    try:
        return {"removed": uninstall_model(model_id), "model_id": model_id}
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)[:200])


# ================================================================= llama.cpp Server Management
class ChatCompletionRequest(BaseModel):
    messages: list = Field(min_length=1, max_length=64)
    stream: bool = False
    temperature: float = Field(default=0.7, ge=0, le=2)
    max_tokens: int = Field(default=1024, ge=1, le=4096)


@library_router.get("/llama/status")
async def llama_status(request: Request):
    _require_library()
    _library_owner(request)
    return LlamaCppManager.get_status()


@library_router.post("/llama/start/{model_id}")
async def llama_start(model_id: str, request: Request):
    _require_library()
    _library_owner(request)
    entry = CATALOG_BY_ID.get(model_id)
    if not entry:
        raise HTTPException(404, "Model not found")
    if entry.owner == "twin" and not tier_allows(_plan(request), entry.class_code):
        raise HTTPException(403, f"Twin {entry.class_code} models need a higher plan")
    if not is_installed(model_id):
        raise HTTPException(409, "Model not installed")
    return await LlamaCppManager.start_server(model_id)


@library_router.post("/llama/stop")
async def llama_stop(request: Request):
    _require_library()
    _library_owner(request)
    return await LlamaCppManager.stop_server()


@library_router.post("/proxy/chat/completions")
async def proxy_chat_completion(req: ChatCompletionRequest, request: Request):
    _require_library()
    owner = _library_owner(request)
    _rate_limit(owner)
    if req.stream:
        raise HTTPException(422, "streaming_not_supported")
    try:
        return await LlamaCppManager.proxy_chat_completion(req.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)[:200])
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)[:200])

# ================================================================= BYOK API
VAULT_DIR = Path(os.environ.get("AXELR_BYOK_VAULT_DIR", "data/byok_vault"))
_VAULT_TTL = float(os.environ.get("AXELR_BYOK_TTL_SECONDS", "900"))
_PBKDF2_ITERATIONS = 600_000
_PROVIDER_RE = r"^[A-Za-z0-9_-]{1,40}$"
VAULT_PATH = VAULT_DIR  # backward-compat alias

# Allowlist only. A stored key for any other provider cannot be proxied.
# Verify each endpoint with a real key before advertising that provider.
BYOK_PROVIDERS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "together": "https://api.together.xyz/v1/chat/completions",
    "deepseek": "https://api.deepseek.com/chat/completions",
    "mistral": "https://api.mistral.ai/v1/chat/completions",
    "xai": "https://api.x.ai/v1/chat/completions",
}

_vault_sessions: dict[str, dict] = {}  # owner -> {key, salt, keys, expires_at}
_vault_lock_obj = None


def _vault_lock() -> asyncio.Lock:
    global _vault_lock_obj
    if _vault_lock_obj is None:
        _vault_lock_obj = asyncio.Lock()
    return _vault_lock_obj


class VaultUnlockRequest(BaseModel):
    master_key: str = Field(min_length=8, max_length=256)


class ProviderKeyRequest(BaseModel):
    provider: str = Field(pattern=_PROVIDER_RE)

    @field_validator("provider")
    @classmethod
    def _lower_provider(cls, value: str) -> str:
        return value.lower()
    api_key: str = Field(min_length=8, max_length=512)
    nickname: Optional[str] = Field(default=None, max_length=80)


class ProxyRequest(BaseModel):
    provider: str = Field(pattern=_PROVIDER_RE)

    @field_validator("provider")
    @classmethod
    def _lower_provider(cls, value: str) -> str:
        return value.lower()
    model: str = Field(min_length=1, max_length=200)
    messages: list[dict] = Field(min_length=1, max_length=100)
    temperature: float = Field(default=0.7, ge=0, le=2)
    max_tokens: int = Field(default=1024, ge=1, le=32768)


def _fernet(key: bytes):
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise HTTPException(503, "byok_crypto_unavailable")
    return Fernet(key)


def _derive_key(master_key: str, salt: bytes) -> bytes:
    derived = hashlib.pbkdf2_hmac(
        "sha256", master_key.encode(), salt, _PBKDF2_ITERATIONS, dklen=32)
    return base64.urlsafe_b64encode(derived)


def _encrypt(data: dict, key: bytes) -> str:
    return _fernet(key).encrypt(json.dumps(data).encode()).decode()


def _decrypt(encrypted: str, key: bytes) -> dict:
    return json.loads(_fernet(key).decrypt(encrypted.encode()).decode())


def _vault_file(owner: str) -> Path:
    return VAULT_DIR / (hashlib.sha256(owner.encode()).hexdigest() + ".enc.json")


def _write_vault(owner: str, salt: bytes, keys: dict, key: bytes) -> None:
    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"v": 2, "salt": base64.b64encode(salt).decode(),
               "ciphertext": _encrypt(keys, key)}
    target = _vault_file(owner)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp, target)


def _session(owner: str) -> dict:
    session = _vault_sessions.get(owner)
    if not session or session["expires_at"] < time.time():
        _vault_sessions.pop(owner, None)
        raise HTTPException(403, "Vault locked")
    session["expires_at"] = time.time() + _VAULT_TTL  # sliding expiry
    return session


@byok_router.post("/vault/unlock")
async def unlock_vault(req: VaultUnlockRequest, request: Request):
    owner = _owner(request)
    _rate_limit_key(f"byok-unlock:{owner}", limit=5)
    async with _vault_lock():
        path = _vault_file(owner)
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                salt = base64.b64decode(payload["salt"])
                key = _derive_key(req.master_key, salt)
                keys = _decrypt(payload["ciphertext"], key)
            except HTTPException:
                raise
            except Exception:
                # Wrong master key and corrupt vault look identical here by
                # design; never overwrite the file on failure.
                raise HTTPException(401, "Invalid master key")
            created = False
        else:
            salt, keys, created = secrets.token_bytes(16), {}, True
            key = _derive_key(req.master_key, salt)
            _write_vault(owner, salt, keys, key)  # bind master key immediately
        _vault_sessions[owner] = {"key": key, "salt": salt, "keys": keys,
                                  "expires_at": time.time() + _VAULT_TTL}
    logger.info("[BYOK] vault %s for owner", "created" if created else "unlocked")
    return {"success": True,
            "message": "New vault created" if created else "Vault unlocked",
            "keys_count": len(keys)}


@byok_router.post("/vault/lock")
async def lock_vault(request: Request):
    session = _vault_sessions.pop(_owner(request), None)
    if session:
        session["keys"].clear()
    return {"success": True, "message": "Vault locked"}


@byok_router.post("/keys/add")
async def add_provider_key(req: ProviderKeyRequest, request: Request):
    owner = _owner(request)
    async with _vault_lock():
        session = _session(owner)
        key_id = f"{req.provider}_{int(time.time())}_{secrets.token_hex(4)}"
        session["keys"][key_id] = {
            "provider": req.provider, "api_key": req.api_key,
            "nickname": req.nickname or req.provider, "created_at": time.time(),
        }
        try:
            _write_vault(owner, session["salt"], session["keys"], session["key"])
        except Exception:
            del session["keys"][key_id]  # roll back: memory must match disk
            raise HTTPException(500, "vault_write_failed")
    return {"success": True, "key_id": key_id}


@byok_router.get("/keys/list")
async def list_keys(request: Request):
    owner = _owner(request)
    try:
        session = _session(owner)
    except HTTPException:
        return {"keys": [], "vault_locked": True}
    return {"keys": [{"id": kid, "provider": data["provider"],
                      "nickname": data.get("nickname", data["provider"]),
                      "created_at": data.get("created_at", 0)}
                     for kid, data in session["keys"].items()],
            "vault_locked": False}


@byok_router.delete("/keys/{key_id}")
async def delete_provider_key(key_id: str, request: Request):
    owner = _owner(request)
    async with _vault_lock():
        session = _session(owner)
        removed = session["keys"].pop(key_id, None)
        if removed is None:
            raise HTTPException(404, "key_not_found")
        try:
            _write_vault(owner, session["salt"], session["keys"], session["key"])
        except Exception:
            session["keys"][key_id] = removed
            raise HTTPException(500, "vault_write_failed")
    return {"success": True, "deleted": key_id}


@byok_router.post("/proxy")
async def proxy_request(req: ProxyRequest, request: Request):
    owner = _owner(request)
    _rate_limit(owner)
    session = _session(owner)
    endpoint = BYOK_PROVIDERS.get(req.provider)
    if not endpoint:
        raise HTTPException(422, f"unsupported_provider:{req.provider}")
    candidates = [k for k in session["keys"].values() if k["provider"] == req.provider]
    if not candidates:
        raise HTTPException(404, f"No keys found for provider {req.provider}")
    api_key = max(candidates, key=lambda k: k.get("created_at", 0))["api_key"]
    try:
        import httpx
    except ImportError:
        raise HTTPException(503, "byok_http_unavailable")
    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
            upstream = await client.post(
                endpoint,
                headers={"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json"},
                json={"model": req.model, "messages": req.messages,
                      "temperature": req.temperature, "max_tokens": req.max_tokens})
    except Exception as exc:  # noqa: BLE001 - never log key or messages
        logger.warning("[BYOK] proxy transport failed provider=%s err=%s",
                       req.provider, type(exc).__name__)
        raise HTTPException(502, "provider_unreachable")
    try:
        body = upstream.json()
    except ValueError:
        body = {"raw": upstream.text[:2000]}
    if upstream.status_code >= 400:
        raise HTTPException(upstream.status_code,
                            {"error": "provider_error", "provider": req.provider,
                             "upstream": body})
    logger.info("[BYOK] proxied provider=%s model=%s", req.provider, req.model)
    return {"success": True, "provider": req.provider, "model": req.model,
            "response": body}


__all__ = ["BYOK_PROVIDERS", "axelr_router", "byok_router", "library_router",
           "router", "store"]
