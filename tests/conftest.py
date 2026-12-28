"""
tests/conftest.py: slim core fixtures only.

Replaces the 557-line conftest. Hackathon fixtures (Sentinel, Vultr, Apex,
Insights, Ops Room, Bharat, Buildx, Inbox, PayPal), NOTICE and make_config
do NOT belong here; move them to hackathons/conftest.py with those modules.

Fixes vs original:
  - env is FORCED, not setdefault: a CI box with real MONGO_URI/REDIS_URL
    or provider keys no longer leaks into "zero network" tests
  - provider API keys are stripped before any project import
  - outbound sockets blocked except localhost (live tests exempt)
  - one marker set, one live gate (PYTEST_LIVE=1 or --live)
  - clear_caches always yields (original could end without yielding)
  - client fixture is honest: TestClient context manager RUNS lifespan,
    in degraded env; client_no_lifespan is the no-lifespan variant
  - authed_headers no longer invents "Bearer test-token"
"""
from __future__ import annotations

import importlib
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(os.getenv("AXELR_ROOT", Path(__file__).resolve().parent.parent))
for _p in (ROOT, ROOT / "core" / "axelr-sovereign.engine"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# Force degraded, keyless env BEFORE any project import.
if os.getenv("AXELR_TEST_PRESERVE_ENV") != "1":
    for _k in list(os.environ):
        if _k.endswith(("_API_KEY", "_API_SECRET", "_ACCESS_TOKEN")):
            del os.environ[_k]
    os.environ.update({
        "ENV": "test",
        "JWT_SECRET": "test-secret-key-xxxxxxxxxxxxxxxxxxxxxxxxxx",
        "ENABLE_INTENT_CLASSIFIER": "false",
        "ENABLE_CONTEXT_REGISTRY": "false",
        "ENABLE_CRITIC": "false",
        "ENABLE_SELF_HEAL": "false",
        "ENABLE_BLAST_RADIUS": "false",
        "ENABLE_PR_DEFENSE": "false",
        "MONGO_URI": "", "REDIS_URL": "", "WORKER_URL": "",
        "DATA_WORKER_URL": "", "AXELR_CHAOS_ENABLED": "false",
        "AXELR_LOCAL_ROUTER": "on", "AXELR_LOCAL_VERIFY": "on",
        "WEBHOOK_INBOUND_TOKEN": "test-token",
        "WEBHOOK_INBOUND_SECRET": "test-secret",
        "WEBHOOK_CALLBACK_SECRET": "test-callback-secret",
    })

MARKERS = {
    "unit": "fast unit tests, always run",
    "contract": "api/schema contract validation",
    "security": "security boundary and fuzz tests",
    "chaos": "fault injection and chaos engineering",
    "quality": "code quality and invariant checks",
    "e2e": "end-to-end integration tests",
    "slow": "over 2s wall clock, opt in with -m slow",
    "live": "real server or providers, opt in with PYTEST_LIVE=1",
    "perf": "wall clock performance, opt in with -m perf",
    "stress": "sustained load, opt in with -m stress",
    "load": "production load, opt in with -m load",
    "core_coverage": "core module coverage verification",
    "test_coverage": "test suite coverage verification",
    "api_contract": "API contract and interface verification",
    "production_ready": "production readiness gate checks",
    "import_stress": "parallel import stress tests",
    "memory_stress": "memory footprint and allocation tests",
    "concurrency_stress": "concurrency and parallelism tests",
    "hackathon_verify": "hackathon module functional verification",
    "system_integrity": "system integrity and checksum tests",
    "throughput_benchmark": "system throughput benchmark tests",
}
OPT_IN = ("slow", "perf", "stress", "load")


def pytest_configure(config):
    for name, desc in MARKERS.items():
        config.addinivalue_line("markers", f"{name}: {desc}")


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", default=False,
                     help="run live tests (same gate as PYTEST_LIVE=1)")


def pytest_collection_modifyitems(config, items):
    live_ok = config.getoption("--live") or os.getenv("PYTEST_LIVE") == "1"
    markexpr = config.option.markexpr or ""
    for item in items:
        if "live" in item.keywords and not live_ok:
            item.add_marker(pytest.mark.skip(reason="live: pass --live or PYTEST_LIVE=1"))
        for marker in OPT_IN:
            if marker in item.keywords and marker not in markexpr:
                item.add_marker(pytest.mark.skip(reason=f"{marker}: run with -m {marker}"))


def require_or_skip(exc: Exception, what: str, env: str = "AXELR_REQUIRE_PROJECT"):
    """Skip locally, FAIL in CI when the strict env flag is set.
    A missing core module must never be a silent green in CI."""
    if os.getenv(env) == "1":
        pytest.fail(f"{what} required ({env}=1) but unavailable: {exc}")
    pytest.skip(f"{what} unavailable: {exc}")


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """Zero network means zero network. Localhost only; live tests exempt."""
    if "live" in request.node.keywords or os.getenv("AXELR_ALLOW_NETWORK") == "1":
        yield
        return
    real_connect = socket.socket.connect

    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else ""
        if host in ("127.0.0.1", "localhost", "::1", ""):
            return real_connect(self, address)
        raise RuntimeError(f"network blocked in tests: connect to {address!r} "
                           f"(mark live or set AXELR_ALLOW_NETWORK=1)")

    monkeypatch.setattr(socket.socket, "connect", guarded)
    yield


@pytest.fixture(scope="session")
def app():
    try:
        from app import app as _app
    except Exception as e:
        require_or_skip(e, "app.py app")
    return _app


@pytest.fixture(scope="session")
def client(app):
    """Lifespan RUNS, against the forced degraded env above."""
    from fastapi.testclient import TestClient
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture()
def client_no_lifespan(app):
    from fastapi.testclient import TestClient
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def authed_headers():
    token = os.getenv("AXELR_TEST_JWT")
    if not token:
        pytest.skip("AXELR_TEST_JWT not set; refusing to invent a fake token")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self._t = start
    def now(self) -> float:
        return self._t
    def advance(self, seconds: float) -> None:
        self._t += seconds


@pytest.fixture()
def fake_clock(monkeypatch):
    """Patches time.time only. Prefer injecting a clock into the code
    under test; global patching is a last resort."""
    clk = _FakeClock()
    monkeypatch.setattr(time, "time", clk.now)
    return clk


@pytest.fixture()
def fake_route_fn():
    calls: list[dict] = []

    async def _route(workspace="core", task_type="structuring", prompt="",
                     history=None, files=None, max_tokens=2048, temp=0.4,
                     tier="free", user=None, context="", request=None, **kw):
        calls.append({"workspace": workspace, "prompt": prompt,
                      "task_type": task_type})
        for marker, reply in _route.responses.items():
            if marker in prompt:
                text = reply
                break
        else:
            text = _route.default
        return {"success": True, "text": text, "provider": "stub",
                "model_used": "stub", "tokens_used": len(text.split()),
                "latency_ms": 1.0}

    _route.responses: dict[str, str] = {}
    _route.default = "DEFAULT_STUB_REPLY"
    _route.calls = calls
    _route.set_response = lambda m, r: _route.responses.__setitem__(m, r)
    _route.reset = lambda: (calls.clear(), _route.responses.clear())
    return _route


@pytest.fixture()
def stub_user():
    return {"_id": "u_test_0001", "email": "test@example.com", "tier": "free",
            "enhancerQuota": {"date": "1970-01-01", "count": 0, "limit": 3}}


@pytest.fixture()
def clear_caches():
    """Always yields, even when the cache modules are absent."""
    clearers = []
    try:
        import api.state as state_mod
        obj = getattr(state_mod.state, "ai_cache", None)
        if obj is not None and hasattr(obj, "clear"):
            clearers.append(obj.clear)
    except Exception:
        pass
    try:
        from core import cache
        for name in ("SemanticCache", "BM25Cache"):
            cls = getattr(cache, name, None)
            if cls and hasattr(cls, "_reset_for_tests"):
                clearers.append(cls._reset_for_tests)
    except Exception:
        pass
    for clear in clearers:
        try:
            clear()
        except Exception:
            pass
    yield
    for clear in clearers:
        try:
            clear()
        except Exception:
            pass


@pytest.fixture()
def fake_redis():
    fakeredis = pytest.importorskip("fakeredis")
    return fakeredis.aioredis.FakeRedis()


@pytest.fixture()
def http_mock():
    respx = pytest.importorskip("respx")
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture()
def chaos():
    """Chaos probe control with full env + module state restoration."""
    keys = ("AXELR_CHAOS_ENABLED", "AXELR_CHAOS_RATE", "AXELR_CHAOS_DELAY_S",
            "AXELR_CHAOS_PROVIDERS", "AXELR_CHAOS_SEED")
    saved = {k: os.environ.get(k) for k in keys}

    def _load():
        try:
            import chaos_probe
        except Exception as e:
            require_or_skip(e, "chaos_probe")
        return importlib.reload(chaos_probe)

    def _enable(rate: float = 1.0, providers: str = "", delay_s: float = 0.05):
        os.environ.update({
            "AXELR_CHAOS_ENABLED": "true", "AXELR_CHAOS_RATE": str(rate),
            "AXELR_CHAOS_DELAY_S": str(delay_s),
            "AXELR_CHAOS_PROVIDERS": providers, "AXELR_CHAOS_SEED": "42",
        })
        return _load()

    def _disable():
        os.environ["AXELR_CHAOS_ENABLED"] = "false"
        return _load()

    yield _enable, _disable
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        import chaos_probe
        importlib.reload(chaos_probe)
    except Exception:
        pass


@pytest.fixture()
def sse_parse():
    def _parse(frame: str) -> tuple[str, dict]:
        import json
        event, data_lines = "message", []
        for line in frame.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        raw = "\n".join(data_lines)
        try:
            return event, json.loads(raw) if raw else {}
        except Exception:
            return event, {"_raw": raw}
    return _parse


@pytest.fixture()
def tmp_consent_dir(tmp_path):
    return tmp_path / "consent"
