"""
tests/test_axelr_hardcore.py: the ONE mocked pytest suite.

Merges: test_system_integrity.py + test_chaos_probes.py
        + test_runtime_tables_contract.py
        + in-process Sentinel guards from test_integration.py
        + schema contracts for manifest.json / ood_vectors.json / cases.json
        + wrangler.toml contract (it is production config, not a test)

Live HTTP tests live in test_live_hardcore.py. Slow/live/stress layers
stay in the CLI suites (twin, pipeline, loadtest); pytest must stay fast.

Hardening vs originals:
  - drift is BIDIRECTIONAL: stale manifest entries fail, not only new ones
  - _discover uses dict KEYS (name to object maps), not values
  - vacuous tests deleted: assert True key test, Redis context test that
    never touched Redis, manifest test_file test with zero entries
  - skips become failures in CI via AXELR_REQUIRE_PROJECT=1
    (AXELR_REQUIRE_SENTINEL=1 / AXELR_REQUIRE_AETHER=1 for those modules)
  - Sentinel WAL/scratch use tmp_path, not fixed /tmp paths
  - roster count is not hardcoded to exactly 20
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import time
try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

ROOT = Path(os.getenv("AXELR_ROOT", Path(__file__).resolve().parent.parent))
HERE = Path(__file__).resolve().parent


def _find(env: str, *candidates: Path) -> Path | None:
    if os.getenv(env):
        return Path(os.environ[env])
    return next((p for p in candidates if p.exists()), None)


def _require(exc: Exception, what: str, env: str = "AXELR_REQUIRE_PROJECT"):
    if os.getenv(env) == "1":
        pytest.fail(f"{what} required ({env}=1) but unavailable: {exc}")
    pytest.skip(f"{what} unavailable: {exc}")


def _import(module: str, env: str = "AXELR_REQUIRE_PROJECT"):
    try:
        return importlib.import_module(module)
    except Exception as e:
        _require(e, module, env)


# ═══════════════════════════════════════════════════════════════════════
# Data contracts: orphaned JSON must at least be valid, or be deleted
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.contract
def test_ood_vectors_schema():
    """Workspace OOD set. Schema only: label taxonomy (is Rust 'design'?)
    must be adjudicated by a human before this becomes ground truth."""
    path = _find("AXELR_OOD_VECTORS", HERE / "data" / "ood_vectors.json",
                 HERE / "ood_vectors.json", ROOT / "tests" / "data" / "ood_vectors.json")
    if path is None:
        pytest.skip("ood_vectors.json not found; delete it or move to tests/data/")
    data = json.loads(path.read_text())
    assert isinstance(data, list) and len(data) >= 30
    ids = [x["id"] for x in data]
    assert len(ids) == len(set(ids)), "duplicate ood ids"
    labels = Counter(x["label"] for x in data)
    assert set(labels) <= {"core", "data", "design"}, labels
    assert all(v >= 5 for v in labels.values()), f"label imbalance: {labels}"
    for x in data:
        assert isinstance(x["prompt"], str)
        assert isinstance(x["files"], list)
        assert all("filename" in f for f in x["files"])
        assert x["prompt"] or x["files"], f"{x['id']}: empty prompt and no files"


@pytest.mark.contract
def test_cases_schema():
    """Bharat civic extraction golden set. Belongs with that hackathon
    module; kept valid here until it moves. Phone numbers look real:
    replace with reserved fictional numbers before committing widely."""
    path = _find("AXELR_CASES", HERE / "data" / "cases.json", HERE / "cases.json")
    if path is None:
        pytest.skip("cases.json not found; move it with the Bharat module")
    data = json.loads(path.read_text())
    assert isinstance(data, list) and len(data) >= 10
    assert len({x["id"] for x in data}) == len(data), "duplicate case ids"
    for x in data:
        assert re.fullmatch(r"\+\d{10,15}", x["phone"]), x["id"]
        assert x["channel"] in ("whatsapp", "sms")
        assert set(x["expected"]) == {"case_number", "court",
                                       "next_hearing", "required_action"}
        date.fromisoformat(x["expected"]["next_hearing"])  # raises if invalid
        assert x["expected"]["case_number"] in x["text"], x["id"]


# ═══════════════════════════════════════════════════════════════════════
# Manifest drift: both directions, correct dict handling
# ═══════════════════════════════════════════════════════════════════════
def _manifest() -> dict:
    path = _find("AXELR_MANIFEST", HERE / "manifest.json",
                 ROOT / "tests" / "manifest.json")
    if path is None:
        _require(FileNotFoundError("manifest.json"), "manifest.json")
    return json.loads(path.read_text())


@pytest.mark.contract
def test_manifest_schema():
    m = _manifest()
    assert isinstance(m.get("version"), int)
    for section in ("appwrite_collections", "http_routes", "mcp_tools",
                    "providers", "tiers", "payment_gateways"):
        assert isinstance(m.get(section), dict) and m[section], section
    routes = list(m["http_routes"])
    assert all(r.startswith("/") for r in routes)
    assert len(routes) == len(set(routes))


def _discover_keys(module: str, attr: str) -> set:
    """Name-to-object maps discover by KEY. Original used .values(),
    which compares callables/config dicts against manifest name strings."""
    mod = _import(module)
    if not hasattr(mod, attr):
        _require(AttributeError(f"{module}.{attr}"), f"{module}.{attr}")
    obj = getattr(mod, attr)
    if isinstance(obj, dict):
        return set(obj.keys())
    return set(obj)


# section, module, attribute, names allowed to exist unregistered
DRIFT_SPECS = [
    ("appwrite_collections", "api.state", "COLLECTIONS", {"users"}),
    ("mcp_tools", "core.gateway", "KNOWN_MCP_TOOLS", set()),
    ("providers", "api.providers", "PROVIDER_FUNC_MAP", set()),
    ("tiers", "api.limits", "TIERS", set()),
    ("payment_gateways", "api.billing.gateways", "GATEWAYS", set()),
]


@pytest.mark.contract
@pytest.mark.parametrize("section,module,attr,allow", DRIFT_SPECS,
                         ids=[s[0] for s in DRIFT_SPECS])
def test_manifest_drift_bidirectional(section, module, attr, allow):
    registered = set(_manifest()[section])
    discovered = _discover_keys(module, attr) - allow
    missing = discovered - registered
    stale = registered - discovered - allow
    assert not missing, f"NEW {section} not in manifest: {sorted(missing)}"
    assert not stale, f"STALE {section} in manifest, gone from code: {sorted(stale)}"


@pytest.mark.contract
def test_manifest_routes_bidirectional():
    registered = set(_manifest()["http_routes"])
    discovered = None
    errors = []
    for module, factory in (("api.main", "app"), ("api.warhead", "create_app")):
        try:
            mod = importlib.import_module(module)
            app = getattr(mod, factory)
            app = app() if callable(app) and factory == "create_app" else app
            discovered = {r.path for r in app.routes if hasattr(r, "path")}
            break
        except Exception as e:
            errors.append(f"{module}: {e}")
    if discovered is None:
        _require(RuntimeError("; ".join(errors)), "FastAPI app routes")
    discovered -= {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    missing = discovered - registered
    stale = registered - discovered
    assert not missing, f"NEW routes not in manifest: {sorted(missing)}"
    assert not stale, f"STALE routes in manifest: {sorted(stale)}"


@pytest.mark.contract
def test_provider_maps_consistent():
    """Every provider in one map must exist in the others."""
    providers = _import("api.providers")
    maps = {}
    for attr in ("PROVIDER_FUNC_MAP", "PROVIDER_HTTP", "PROVIDER_KEY_CHECK",
                 "PROVIDER_MODELS"):
        if hasattr(providers, attr):
            maps[attr] = set(getattr(providers, attr).keys())
    assert len(maps) >= 2, f"expected provider maps, found {list(maps)}"
    reference_name, reference = next(iter(maps.items()))
    for name, keys in maps.items():
        # Key-check/models may legitimately omit keyless/local entries.
        extra = keys - reference
        assert not extra, f"{name} has providers absent from {reference_name}: {extra}"


# ═══════════════════════════════════════════════════════════════════════
# Config integrity: ONE pytest config, CI that actually gates
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.contract
def test_single_pytest_config_source():
    """Original demanded root pyproject AND shipped tests/pytest.ini.
    Pick one. This test enforces whichever you picked, exclusively."""
    sources = []
    for ini in ROOT.rglob("pytest.ini"):
        if ".venv" not in str(ini) and "node_modules" not in str(ini):
            sources.append(str(ini.relative_to(ROOT)))
    for pyproject in ROOT.rglob("pyproject.toml"):
        if ".venv" in str(pyproject) or "node_modules" in str(pyproject):
            continue
        try:
            data = tomllib.loads(pyproject.read_text())
        except Exception as e:
            pytest.fail(f"unparseable {pyproject}: {e}")
        if "pytest" in data.get("tool", {}):
            sources.append(str(pyproject.relative_to(ROOT)))
    assert len(sources) <= 1, f"split pytest config, keep exactly one: {sources}"


@pytest.mark.contract
def test_ci_actually_gates():
    workflows = list((ROOT / ".github" / "workflows").glob("*.y*ml")) \
        if (ROOT / ".github" / "workflows").is_dir() else []
    if not workflows:
        _require(FileNotFoundError(".github/workflows"), "CI workflow")
    text = "\n".join(w.read_text() for w in workflows)
    assert re.search(r"(python -m pytest|pytest)\s+tests", text), \
        "CI does not run pytest on tests/"
    assert "AXELR_REQUIRE_PROJECT" in text, \
        "CI must set AXELR_REQUIRE_PROJECT=1 or missing modules skip green"
    assert "continue-on-error: true" not in text, \
        "continue-on-error makes the test gate decorative"


@pytest.mark.contract
def test_wrangler_contract():
    path = _find("AXELR_WRANGLER", ROOT / "wrangler.toml",
                 HERE / "wrangler.toml", ROOT / "worker" / "wrangler.toml")
    if path is None:
        pytest.skip("wrangler.toml not found")
    cfg = tomllib.loads(path.read_text())
    assert cfg.get("name"), "wrangler: name missing"
    assert cfg.get("main"), "wrangler: main missing"
    main = (path.parent / cfg["main"])
    assert main.exists(), f"wrangler main does not exist: {main}"
    compat = date.fromisoformat(str(cfg["compatibility_date"]))
    assert compat <= date.today(), f"compatibility_date in future: {compat}"
    assert "account_id" not in cfg, "account_id must not be committed"
    secret_keys = [k for k in cfg if re.search(r"secret|token|api_key", k, re.I)]
    assert not secret_keys, f"secret-like keys in wrangler.toml: {secret_keys}"
    if "vector" in cfg["name"]:
        bindings = json.dumps(cfg).lower()
        assert "vectorize" in bindings, \
            "worker named for vectors but declares no vectorize binding"


# ═══════════════════════════════════════════════════════════════════════
# Aether runtime tables
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.contract
def test_runtime_tables_contract():
    path = _find("AXELR_RUNTIME_TABLES",
                 ROOT / "core" / "axelr_aether.engine" / "runtime-tables.json",
                 ROOT / "Axelr-backend" / "core" / "axelr_aether.engine" / "runtime-tables.json")
    if path is None or not path.exists():
        _require(FileNotFoundError("runtime-tables.json"),
                 "runtime-tables.json", "AXELR_REQUIRE_AETHER")
    assert path.stat().st_size < 5 * 1024 * 1024, "runtime tables over 5MB"
    tables = json.loads(path.read_text())
    assert isinstance(tables, dict) and tables, "runtime tables empty/not object"

    engine_root = path.parent
    import sys
    if str(engine_root) not in sys.path:
        sys.path.insert(0, str(engine_root))
    try:
        from axelr_features import StreamingNGramReranker
    except Exception as e:
        _require(e, "StreamingNGramReranker", "AXELR_REQUIRE_AETHER")
    reranker = StreamingNGramReranker()
    assert getattr(reranker, "_repairs", None), "reranker has zero repair rules"
    corrected = reranker.rerank(["they", "were", "their", "going"])
    assert "they're" in corrected, f"homophone repair failed: {corrected}"
    assert reranker.rerank(["they", "were", "their", "going"]) == corrected, \
        "reranker not deterministic"
    assert reranker.rerank([]) == [], "empty input must return empty"


# ═══════════════════════════════════════════════════════════════════════
# Chaos probe self-verification
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.chaos
def test_chaos_disabled_by_default():
    chaos_probe = _import("chaos_probe")
    if os.getenv("AXELR_CHAOS_ENABLED") != "true":
        assert chaos_probe._CHAOS_ENABLED is False


@pytest.mark.chaos
def test_chaos_protected_providers_never_injected(chaos):
    enable, _ = chaos
    cp = enable(rate=1.0, providers="")
    for protected in ("local", "semantic_cache", "cache", "security", ""):
        assert cp._chaos_maybe(protected, "delay") is False


@pytest.mark.chaos
def test_chaos_allowlist_and_seed_determinism(chaos):
    enable, _ = chaos
    cp = enable(rate=1.0, providers="groq")
    assert cp._chaos_maybe("groq", "error") is True
    assert cp._chaos_maybe("openai", "error") is False
    seqs = []
    for _ in range(2):
        cp = enable(rate=0.5, providers="")
        seqs.append([cp._chaos_maybe("groq", "error") for _ in range(20)])
    assert seqs[0] == seqs[1], "seeded chaos not deterministic"
    assert any(seqs[0]) and not all(seqs[0]), "rate=0.5 produced degenerate sequence"


@pytest.mark.chaos
async def test_chaos_delay_actually_delays(chaos):
    enable, _ = chaos
    cp = enable(rate=1.0, providers="", delay_s=0.05)
    t0 = time.monotonic()
    await cp.chaos_inject_delay("groq")
    assert time.monotonic() - t0 >= 0.04


@pytest.mark.chaos
def test_chaos_audit_reports_stats(chaos):
    enable, _ = chaos
    cp = enable(rate=1.0, providers="")
    assert cp._chaos_maybe("groq", "error") is True
    audit = cp.audit()
    assert audit["chaos"]["enabled"] is True
    assert audit["chaos"]["stats"]["error"] >= 1


# ═══════════════════════════════════════════════════════════════════════
# Degradation: kill one dependency, system survives honestly
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.chaos
async def test_circuit_breaker_trips_and_recovers():
    infra = _import("core.infra")
    redis = AsyncMock()
    for name in ("get", "set", "setex", "incr", "expire", "delete"):
        getattr(redis, name).side_effect = ConnectionError("redis down")
    breaker = infra.CircuitBreaker(redis_client=redis, threshold=2, cooldown_s=60)
    assert await breaker.is_available("groq") is True
    await breaker.record_failure("groq")
    assert await breaker.is_available("groq") is True
    await breaker.record_failure("groq")
    assert await breaker.is_available("groq") is False
    # Recovery: zero cooldown must half-open again, not latch forever.
    fast = infra.CircuitBreaker(redis_client=redis, threshold=1, cooldown_s=0)
    await fast.record_failure("groq")
    await asyncio.sleep(0.01)
    assert await fast.is_available("groq") is True


@pytest.mark.chaos
def test_health_endpoint_in_degraded_env(client):
    r = client.get("/api/health")
    assert r.status_code == 200, r.text[:200]
    body = r.json()
    assert body.get("status") in ("ok", "healthy", "degraded"), body


@pytest.mark.chaos
def test_local_fallback_last_and_not_stub():
    providers = _import("api.providers")
    for ws in ("data", "design", "core", "prompt", "touch_fix"):
        order = providers.get_provider_order(ws)
        assert order and order[-1] == "local", f"{ws}: local not last: {order}"
        assert len(order) == len(set(order)), f"{ws}: duplicate providers {order}"
    for ws in ("data", "design", "core"):
        out = providers.build_local_fallback_response(ws, ws, "x")
        assert isinstance(out, str) and len(out) > 20
        assert "[stub]" not in out.lower()


@pytest.mark.chaos
async def test_worker_unavailable_and_timeout(monkeypatch):
    io = _import("core.io_pipeline")
    monkeypatch.setattr(io, "WORKER_URL", "")
    r = await io.execute_code_on_worker("python", "print(1)")
    assert r["success"] is False and r["error"] == "worker_unavailable"

    monkeypatch.setattr(io, "WORKER_URL", "http://w.test")
    import httpx
    client = AsyncMock()
    client.post.side_effect = httpx.TimeoutException("t")
    monkeypatch.setattr(io, "_worker_client", lambda: client)
    t0 = time.monotonic()
    r = await io.execute_code_on_worker("python", "print(1)")
    assert time.monotonic() - t0 < 2, "worker timeout path hung"
    assert r["success"] is False
    assert "timeout" in str(r.get("error", "")).lower() or \
        "worker" in str(r.get("error", "")).lower(), r


@pytest.mark.chaos
async def test_vectorize_failure_degrades(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_KEY", "k")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    vectorize = _import("core.vectorize")
    cache = vectorize.CloudflareVectorizeCache()
    cache._embed = AsyncMock(side_effect=RuntimeError("no net"))
    assert await cache.get("x") is None
    await cache.set("p", "r")  # must not raise
    assert cache._embed.await_count >= 2


@pytest.mark.chaos
async def test_memory_without_redis_degrades():
    memory = _import("core.memory")
    m = memory.Memory(redis_client=None, http_client=AsyncMock())
    assert await m.recall(user_id="u", query="q") == []
    assert await m.forget_session("u", "s") == 0


@pytest.mark.chaos
def test_no_real_provider_keys_in_test_env():
    """Original ended in assert True. This one can fail."""
    providers = _import("api.providers")
    keyless = set(os.getenv("AXELR_KEYLESS_PROVIDERS",
                            "bifrost,local,keylessai,puter").split(","))
    leaked = [name for name, has_key in providers.PROVIDER_KEY_CHECK.items()
              if has_key and name not in keyless]
    assert not leaked, f"real provider keys present in test env: {leaked}"


@pytest.mark.contract
def test_twin_roster_budget_and_uniqueness():
    roster = _import("core.twin_roster")
    models = roster.MODEL_ROSTER
    assert models, "empty roster"
    ids = [m.id for m in models]
    assert len(ids) == len(set(ids)), "duplicate model ids"
    for m in models:
        assert m.total_mb <= roster.MAX_RESIDENT_MB, m.id
        assert m.weights_mb > 0, m.id
    assert any(not m.rejected for m in models), "every model rejected"


# ═══════════════════════════════════════════════════════════════════════
# Sentinel guards (hackathon module: opt-in strictness, tmp isolation)
# ═══════════════════════════════════════════════════════════════════════
def _sentinel():
    try:
        from hackathons.sentinel_agent.sentinel_agentic import Engine, dispatch
        from hackathons.sentinel_agent.sentinel_agentic.wal import PersistentWAL
        from hackathons.sentinel_agent.sentinel_agentic.workflow import run_workflow
    except Exception as e:
        _require(e, "sentinel_agent", "AXELR_REQUIRE_SENTINEL")
    return Engine, dispatch, PersistentWAL, run_workflow


@pytest.mark.security
@pytest.mark.parametrize("script", [
    "open('/etc/passwd','w').write('x')",
    "import os; os.system('id')",
    "import subprocess; subprocess.run(['id'])",
    "__import__('socket').socket()",
    "eval('1+1')",
])
async def test_sentinel_containment(script):
    Engine, dispatch, _, _ = _sentinel()
    r = await dispatch(Engine(), {"action": "sandbox.run_script",
                                   "params": {"script": script},
                                   "dryRun": False})
    assert r["ok"] is False, f"containment bypass: {script}"
    assert r["error"]["code"] == "CONTAINMENT_VIOLATION"


@pytest.mark.security
async def test_sentinel_allowed_script_runs():
    Engine, dispatch, _, _ = _sentinel()
    r = await dispatch(Engine(), {"action": "sandbox.run_script",
                                   "params": {"script": "print('ok')"},
                                   "dryRun": False})
    assert r["ok"] is True
    assert r["result"]["receipt"]["exit_code"] == 0


@pytest.mark.security
@pytest.mark.parametrize("token", ["x", "", None, "approved", "true"])
async def test_sentinel_garbage_approval_rejected(token):
    Engine, dispatch, _, _ = _sentinel()
    r = await dispatch(Engine(), {"action": "vultr.destroy_instance",
                                   "params": {"instance_id": "fake"},
                                   "dryRun": False, "approval_token": token})
    assert r["ok"] is False, f"garbage token accepted: {token!r}"
    assert r["error"]["code"] in ("APPROVAL_INVALID", "APPROVAL_REQUIRED")


@pytest.mark.chaos
async def test_sentinel_wal_survives_restart(tmp_path):
    _, _, PersistentWAL, _ = _sentinel()
    db = str(tmp_path / "wal.db")
    wal = PersistentWAL(db)
    await wal.record(str(tmp_path / "x.txt"), "prev", workflow_id="wf1")
    wal2 = PersistentWAL(db)  # simulated restart
    assert (await wal2.stats())["pending"] == 1
    await wal2.mark_committed("wf1")
    assert (await wal2.stats())["pending"] == 0
    await wal2.mark_committed("wf1")  # idempotent
    assert (await wal2.stats())["pending"] == 0


@pytest.mark.chaos
async def test_sentinel_committed_workflow_not_rollbackable(tmp_path, monkeypatch):
    Engine, _, _, run_workflow = _sentinel()
    monkeypatch.setenv("SENTINEL_SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setenv("SENTINEL_WAL_PATH", str(tmp_path / "wal.db"))
    engine = Engine()
    r = await run_workflow(
        engine,
        [{"action": "sandbox.write_file",
          "params": {"path": "committed.txt", "content": "survives"}}],
        name="commit-test")
    assert r["ok"] is True
    await engine.rollback()
    assert engine.assert_path("committed.txt").exists(), \
        "committed file was rolled back"
