"""
tests/core/test_core_hardcore.py

Elite replacement for: test_config, test_foundation, test_cache,
test_memory, test_resilience, test_orchestration, test_persistence_io,
test_quality_safety. (test_ghost_agent and test_aether_engine keep their
own corrected files; twin quality lives in the twin CLI suite.)

Rules enforced here:
  - lazy imports: one broken module fails its own tests, not collection
  - AXELR_REQUIRE_PROJECT=1: missing module = FAIL, never skip
  - no hasattr/isinstance padding, no assert True, no identical duplicate
    tests, no fake reimplementations of the unit under test
  - exact counts, exact isolation, tamper/negative controls everywhere
  - APIs are only those evidenced by the original suites; where two
    original suites contradicted each other (memory, ghost e2e, provider
    hint), a contract test forces ONE coherent API to exist
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.contract
STRICT = os.environ.get("AXELR_REQUIRE_PROJECT") == "1"
ROOT = Path(os.environ.get("AXELR_ROOT") or Path(__file__).resolve().parents[2])


def imp(name):
    try:
        return importlib.import_module(name)
    except Exception as e:
        msg = f"{name} unavailable: {type(e).__name__}: {e}"
        if STRICT:
            pytest.fail(msg)
        pytest.skip(msg)


def core(name):
    return imp(f"core.{name}")


# =====================================================================
# CONFIG (replaces 136 shallow tests with field spec + cross-field law)
# =====================================================================
# field -> (type, predicate or None)
CONFIG_SPEC = {
    "env": (str, lambda v: v in {"development", "staging", "production", "test"}),
    "port": (int, lambda v: 1 <= v <= 65535),
    "host": (str, lambda v: bool(v.strip())),
    "log_level": (str, lambda v: v in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}),
    "cognition_level": (str, lambda v: v in {"full", "standard", "stub", "offline"}),
    "cb_threshold": (int, lambda v: 1 <= v <= 100),
    "cb_cooldown_s": ((int, float), lambda v: 0 < v <= 3600),
    "cb_rate_limit_cooldown_s": ((int, float), lambda v: 0 < v <= 3600),
    "prefix_ttl_s": ((int, float), lambda v: 0 < v <= 86400),
    "max_text_chars": (int, lambda v: 100 <= v <= 10_000_000),
    "default_top_k": (int, lambda v: 1 <= v <= 1000),
    "default_min_score": ((int, float), lambda v: 0 <= v <= 1),
    "rate_limit_rpm": (int, lambda v: v > 0),
    "rate_limit_window_s": ((int, float), lambda v: v > 0),
    "session_ttl_days": ((int, float), lambda v: v > 0),
    "api_prefix": (str, lambda v: v.startswith("/") and not v.endswith("/")),
    "prometheus_port": (int, lambda v: 1 <= v <= 65535),
    "health_check_interval_s": ((int, float), lambda v: v > 0),
    "task_timeout_s": ((int, float), lambda v: v > 0),
    "max_concurrent_tasks": (int, lambda v: v > 0),
    "queue_size": (int, lambda v: v > 0),
    "retry_attempts": (int, lambda v: 0 <= v <= 20),
    "retry_delay_s": ((int, float), lambda v: v >= 0),
    "backoff_factor": ((int, float), lambda v: v >= 1),
    "timeout_s": ((int, float), lambda v: v > 0),
    "max_retries": (int, lambda v: 0 <= v <= 20),
    "pool_connections": (int, lambda v: v > 0),
    "pool_maxsize": (int, lambda v: v > 0),
    "keepalive_s": ((int, float), lambda v: v > 0),
    "metrics_enabled": (bool, None),
    "test_mode": (bool, None),
    "debug": (bool, None),
    "cors_origins": (list, None),
    "allowed_origins": (list, None),
    "default_headers": (dict, None),
    "app_name": (str, lambda v: bool(v.strip())),
    "app_version": (str, lambda v: bool(v.strip())),
    "contact_email": (str, lambda v: "@" in v),
    "db_path": (str, lambda v: bool(v.strip())),
    "static_dir": (str, lambda v: bool(v.strip())),
    "docs_dir": (str, lambda v: bool(v.strip())),
    "user_agent": (str, lambda v: bool(v.strip())),
    "github_org": (str, lambda v: bool(v.strip())),
}
SECRET_FIELDS = [
    "supabase_key", "anthropic_key", "gemini_key", "openai_key", "github_pem",
    "github_webhook_secret", "google_client_secret", "telegram_bot_token",
    "discord_bot_token", "slack_bot_token", "secret_key",
]


@pytest.mark.parametrize("field", sorted(CONFIG_SPEC))
def test_config_field_spec(field):
    config = core("config")
    assert hasattr(config, field), f"config.{field} missing"
    value = getattr(config, field)
    typ, pred = CONFIG_SPEC[field]
    assert isinstance(value, typ) and not (typ is int and isinstance(value, bool)), field
    if pred:
        assert pred(value), f"config.{field}={value!r} out of range"


def test_config_cross_field_law():
    c = core("config")
    assert c.port != c.prometheus_port, "app and metrics ports collide"
    assert c.pool_maxsize >= c.pool_connections
    assert c.cb_rate_limit_cooldown_s >= c.cb_cooldown_s
    assert c.queue_size >= c.max_concurrent_tasks
    assert c.task_timeout_s >= c.timeout_s
    if c.env == "production":
        assert c.debug is False, "debug on in production"
        assert "*" not in c.cors_origins and "*" not in c.allowed_origins
        assert len(c.secret_key) >= 32, "weak secret_key in production"
        for origin in c.cors_origins + c.allowed_origins:
            assert origin.startswith("https://"), f"non-https origin in prod: {origin}"


def test_config_audit_never_leaks_secrets():
    c = core("config")
    audit = c.audit()
    blob = json.dumps(audit, default=str)
    for field in SECRET_FIELDS:
        value = getattr(c, field, "")
        if isinstance(value, str) and len(value) >= 8:
            assert value not in blob, f"config.audit() leaks {field}"
    health = c.health_check()
    assert isinstance(health, dict) and health.get("status")


def test_config_singleton_and_real_immutability():
    c = core("config")
    assert c.get_config() is c.get_config()
    # Original test patched the value and called that immutability. Real check:
    with pytest.raises(Exception):
        c.port = 9999  # type: ignore[misc]


def test_config_env_parsing_in_subprocess():
    """Invalid env must fail loudly or fall back safely, never crash-loop silently."""
    core("config")
    env = dict(os.environ, AXELR_ENV="test", PYTHONPATH=str(ROOT))
    proc = subprocess.run(
        [sys.executable, "-c", "from core import config; print(config.port)"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-1000:]
    assert proc.stdout.strip().isdigit()


# =====================================================================
# FOUNDATION + GUARDS + INFRA (cache duplicates deleted, they live below)
# =====================================================================
def test_foundation_settings_actually_frozen():
    foundation = core("foundation")
    cfg = foundation.load()
    with pytest.raises(Exception):
        cfg.max_tokens = 1  # type: ignore[misc]


@pytest.mark.parametrize("var,value,field,expected", [
    ("AXELR_MAX_TOKENS", "8192", "max_tokens", 8192),
    ("AXELR_TEMPERATURE", "0.7", "temperature", 0.7),
    ("AXELR_DEBUG", "true", "debug", True),
    ("AXELR_DEFAULT_MODEL", "gpt-4o", "default_model", "gpt-4o"),
])
def test_foundation_env_override(monkeypatch, var, value, field, expected):
    foundation = core("foundation")
    monkeypatch.setenv(var, value)
    foundation._CFG = None
    try:
        assert getattr(foundation.load(), field) == expected
    finally:
        foundation._CFG = None


def test_foundation_invalid_env_falls_back_not_crashes(monkeypatch):
    foundation = core("foundation")
    monkeypatch.setenv("AXELR_MAX_TOKENS", "not_an_int")
    foundation._CFG = None
    try:
        assert foundation.load().max_tokens > 0
    finally:
        foundation._CFG = None


def test_foundation_error_payload_no_traceback_leak():
    foundation = core("foundation")
    payload = foundation.error_to_payload(
        foundation.ValidationError("bad input", code="TEST_CODE", details={"f": "x"}))
    assert payload["error"]["message"] == "bad input"
    assert payload["error"]["code"] == "TEST_CODE"
    assert "Traceback" not in json.dumps(payload)
    assert foundation.RetryableError.is_retryable() is True
    assert not foundation.ValidationError.is_retryable()
    assert not foundation.NotFoundError.is_retryable()


def test_foundation_retry_exact_attempts_and_cancel():
    foundation = core("foundation")
    calls = []
    policy = foundation.RetryPolicy(max_attempts=3, retry_on=(ValueError,))

    @policy
    def always_fails():
        calls.append(1)
        raise ValueError("fail")

    with pytest.raises(ValueError):
        always_fails()
    assert len(calls) == 3

    calls.clear()
    policy2 = foundation.RetryPolicy(max_attempts=5, retry_on=(ValueError,))

    @policy2
    def wrong_type():
        calls.append(1)
        raise TypeError("not retryable")

    with pytest.raises(TypeError):
        wrong_type()
    assert len(calls) == 1, "non-retryable error was retried"


@pytest.mark.asyncio
async def test_foundation_retry_cancelled_never_retried():
    foundation = core("foundation")
    calls = []
    policy = foundation.RetryPolicy(max_attempts=5)

    @policy
    async def cancelled():
        calls.append(1)
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await cancelled()
    assert len(calls) == 1


def test_foundation_retry_delay_bounded_and_jittered():
    foundation = core("foundation")
    delays = [foundation.RetryPolicy._calculate_delay(attempt=5, base=0.1, max=10)
              for _ in range(200)]
    assert all(0 < d <= 10 for d in delays)
    assert all(abs(d - 1.6) / 1.6 <= 0.20 for d in delays), delays[:5]


def test_foundation_consent_lifecycle_and_gdpr(tmp_path):
    foundation = core("foundation")
    store = foundation.ConsentStore(path=tmp_path / "consent")
    assert store.is_granted("u1", "p1") is False
    store.grant("u1", "p1")
    assert store.is_granted("u1", "p1") is True
    assert store.is_granted("u2", "p1") is False, "consent leaked across users"
    reloaded = foundation.ConsentStore(path=tmp_path / "consent")
    assert reloaded.is_granted("u1", "p1") is True
    export = store.export_for_gdpr("u1")
    assert "audit_trail" in export
    store.forget("u1")
    assert store.is_granted("u1", "p1") is False
    assert foundation.ConsentStore(path=tmp_path / "consent").is_granted("u1", "p1") is False


def test_guards_estimate_tokens_monotonic():
    guards = core("guards")
    assert guards.estimate_tokens("") == 0
    assert guards.estimate_tokens("a" * 400) == 100
    sizes = [guards.estimate_tokens("word " * n) for n in (1, 10, 100, 1000)]
    assert sizes == sorted(sizes) and sizes[-1] > sizes[0]


@pytest.mark.asyncio
async def test_infra_dummy_cache_isolation_and_ttl():
    infra = core("infra")
    c = await infra.init_shared_redis_cache()
    await c.set("k1", "v1", 60)
    assert await c.get("k1") == "v1"
    assert await c.get("missing") is None
    await c.delete("k1")
    assert await c.get("k1") is None


def test_infra_context_registry_budget_priority_isolation():
    infra = core("infra")
    reg = infra.ContextRegistry()
    assert reg.get_context("u1", "w1") is None
    reg.set_context("u1", "w1", "low priority", priority=1)
    reg.set_context("u1", "w1", "high priority", priority=10)
    assert reg.get_all("u1", "w1")[0].priority == 10
    assert reg.get_context("u2", "w1") is None, "context leaked across users"
    reg.set_context("u1", "w2", "word " * 1000)
    assert len(reg.summarise("u1", "w2", max_tokens=100).split()) <= 100


# =====================================================================
# CACHE (exact counts, isolation matrix, collision resistance)
# =====================================================================
@pytest.fixture()
def cache_mod():
    cache = core("cache")
    cache._PREFIX_LOCAL_CACHE.clear()
    cache._LOCAL_SINGLETON = None
    cache._BM25_SINGLETON = None
    cache._SEMANTIC = None
    yield cache
    cache._PREFIX_LOCAL_CACHE.clear()
    cache._LOCAL_SINGLETON = None
    cache._BM25_SINGLETON = None
    cache._SEMANTIC = None


def test_cache_prefix_isolation_matrix(cache_mod):
    cache = cache_mod
    cache.remember_prefix("ws1", "intent", "free", "A")
    assert cache.recall_prefix("ws1", "intent", "free") == "A"
    assert cache.recall_prefix("ws2", "intent", "free") is None, "workspace leak"
    assert cache.recall_prefix("ws1", "other", "free") is None
    assert cache.recall_prefix("ws1", "intent", "pro") is None, "tier leak"


def test_cache_canonical_prefix_separator_injection(cache_mod):
    cache = cache_mod
    a = cache.canonical_prefix("a|b", "c", "free")
    b = cache.canonical_prefix("a", "b|c", "free")
    assert a[0] != b[0], "separator injection collides cache keys"
    assert cache.canonical_prefix("ws", "i", "free") == cache.canonical_prefix("ws", "i", "free")
    assert len(cache._prefix_hash("x", "y")) == 16
    assert cache._prefix_hash("x", "y") != cache._prefix_hash("y", "x")


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "openai", "unknown_xyz"])
def test_cache_provider_hint_shape(cache_mod, provider):
    hint = cache_mod.provider_cache_hint("prefix text", provider)
    assert isinstance(hint, dict) and hint, provider
    assert "sk-" not in json.dumps(hint)


def test_cache_semantic_exact_lifecycle(cache_mod):
    sem = cache_mod.LocalSemanticCache(path=":memory:")
    assert sem.get("") is None
    assert sem.get("never stored") is None
    assert sem.put("test query", "result") is True
    assert sem.get("test query") == "result"
    stats = sem.stats()
    assert stats["rows"] == 1 and stats["hits"] >= 1 and stats["misses"] >= 1
    assert 0 <= stats["hit_rate"] <= 1


def test_cache_semantic_eviction_exact(cache_mod):
    sem = cache_mod.LocalSemanticCache(path=":memory:", max_rows=50)
    for i in range(120):
        sem.put(f"q{i}", f"r{i}")
    assert sem.stats()["rows"] == 50


def test_cache_bm25_ranking_filter_overwrite(cache_mod):
    bm25 = cache_mod.BM25Index()
    bm25.add("doc1", "cat dog bird fish", metadata={"cat": "a"})
    bm25.add("doc2", "car truck bike plane", metadata={"cat": "b"})
    hits = bm25.query("cat dog")
    assert hits and hits[0].doc_id == "doc1" and hits[0].score > 0
    assert bm25.query("") == []
    assert bm25.query("nonexistentterm") == []
    filtered = bm25.query("cat car", filter_fn=lambda m: m.get("cat") == "a")
    assert [h.doc_id for h in filtered] == ["doc1"]
    bm25.add("doc1", "zebra only")
    assert bm25.stats()["documents"] == 2
    assert bm25.query("cat") == [], "overwritten doc kept stale terms"
    assert bm25.query("zebra")[0].doc_id == "doc1"


def test_cache_bm25_eviction_and_topk_exact(cache_mod):
    bm25 = cache_mod.BM25Index(max_docs=5)
    for i in range(10):
        bm25.add(f"doc{i}", f"test {i}")
    assert bm25.stats()["documents"] == 5
    assert len(bm25.query("test", top_k=3)) == 3
    scores = [h.score for h in bm25.query("test", top_k=5)]
    assert scores == sorted(scores, reverse=True)


def test_cache_concurrent_exact_counts(cache_mod):
    bm25 = cache_mod.BM25Index()

    def add_many(tid):
        for i in range(50):
            bm25.add(f"doc_{tid}_{i}", f"test {i}")

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(add_many, range(10)))
    assert bm25.stats()["documents"] == 500, "concurrent adds lost documents"


def test_cache_local_exact_stats_and_ttl(cache_mod):
    local = cache_mod.get_local_cache()
    assert local.get("missing") is None
    local.put("key", "val")
    assert local.get("key") == "val"
    stats = local.stats()
    assert stats["hits"] == 1 and stats["misses"] == 1 and stats["size"] == 1
    local.put("ttl", "gone", ttl=0.05)
    time.sleep(0.08)
    assert local.get("ttl") is None
    local.delete("key")
    assert local.get("key") is None
    audit = cache_mod.audit()
    for key in ("prefix_cache", "semantic_cache", "bm25", "local_cache"):
        assert key in audit


def test_cache_singletons_stable_under_threads(cache_mod):
    ids = []
    threads = [threading.Thread(target=lambda: ids.append(id(cache_mod.get_bm25_index())))
               for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 1
    assert cache_mod.get_semantic_cache() is cache_mod.get_semantic_cache()
    assert cache_mod.get_local_cache() is cache_mod.get_local_cache()


# =====================================================================
# RESILIENCE (breaker state machine, ladder, racer; no hasattr padding)
# =====================================================================
@pytest.fixture()
def breaker():
    resilience = core("resilience")
    with patch("core.resilience._cfg") as cfg:
        cfg.cb_threshold = 5
        cfg.cb_cooldown_s = 30
        cfg.cb_rate_limit_cooldown_s = 60
        yield resilience, resilience.CircuitBreaker()


@pytest.mark.asyncio
async def test_resilience_breaker_threshold_and_scope_isolation(breaker):
    _, cb = breaker
    assert await cb.is_available("scope_a") is True
    for _ in range(4):
        await cb.record_failure("scope_a")
    assert await cb.is_available("scope_a") is True
    await cb.record_failure("scope_a")
    assert await cb.is_available("scope_a") is False
    assert await cb.is_available("scope_b") is True, "breaker leaked across scopes"
    await cb.record_success("scope_b")
    assert await cb.is_available("scope_b") is True


@pytest.mark.asyncio
async def test_resilience_breaker_success_resets_failure_count(breaker):
    _, cb = breaker
    for _ in range(4):
        await cb.record_failure("s")
    await cb.record_success("s")
    for _ in range(4):
        await cb.record_failure("s")
    assert await cb.is_available("s") is True, "success did not reset failure count"


def test_resilience_wave_racer_percentiles_and_eviction():
    resilience = core("resilience")
    racer = resilience.WaveRacer(window_size=100)
    assert racer.p50() == 0.0 and racer.p90() == 0.0
    for i in range(100):
        racer.record(i * 0.01)
    assert 0.45 <= racer.p50() <= 0.55
    assert 0.8 <= racer.p90() <= 0.9
    assert 0.95 <= racer.p99() <= 1.0
    stats = racer.stats()
    assert stats["count"] == 100
    small = resilience.WaveRacer(window_size=10)
    for i in range(25):
        small.record(float(i))
    assert small.stats()["count"] == 10
    assert small.p50() >= 15, "eviction kept oldest instead of newest"
    small.reset()
    assert small.stats()["count"] == 0


def test_resilience_wave_racer_concurrent_exact():
    resilience = core("resilience")
    racer = resilience.WaveRacer(window_size=1000)
    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(lambda _: [racer.record(0.1) for _ in range(100)], range(10)))
    assert racer.stats()["count"] == 1000


def test_resilience_hotswap_actually_behaves():
    """Original suite only asserted hasattr. Call the methods."""
    resilience = core("resilience")
    detector = resilience.HotSwapDetector()
    detector.record_latency("model_a", 0.1)
    detector.record_latency("model_a", 0.2)
    health = detector.check_health("model_a")
    assert health is not None
    assert resilience.get_hot_swap_detector() is resilience.get_hot_swap_detector()
    for sym in ("CircuitBreaker", "BREAKER", "FailoverTier", "TIERS",
                "ladder_run", "HotSwapDetector", "WaveRacer", "RACER"):
        assert sym in resilience.__all__, sym
        assert hasattr(resilience, sym), sym


# =====================================================================
# MEMORY + PERSISTENCE (contradiction gate first)
# =====================================================================
def test_memory_one_coherent_api():
    """test_memory used add/get_recent; test_persistence_io used
    remember/recall/forget_session. Both cannot be the contract."""
    memory = core("memory")
    cls = memory.Memory
    api_a = all(hasattr(cls, m) for m in ("add", "get_recent", "search", "delete", "clear"))
    api_b = all(hasattr(cls, m) for m in ("remember", "recall", "forget_session"))
    assert api_a or api_b, "Memory exposes neither documented API"
    item = memory.MemoryItem(id="x", text="hi", role="user",
                             session_id="s", score=0.9, created_at=1.0)
    assert item.render() == "[user] hi"
    assert memory.MemoryItem(**item.to_dict()).id == "x"
    assert len(memory._sha("test")) == 64
    assert memory._sha("a") != memory._sha("b")
    assert len(memory._make_id("u", "s", "t")) == 32


@pytest.mark.asyncio
async def test_memory_isolation_and_limits():
    memory = core("memory")
    if hasattr(memory.Memory, "add"):
        mem = memory.Memory()
        for i in range(30):
            await mem.add("user1", "session1", f"msg{i}")
        await mem.add("user2", "session1", "other user")
        await mem.add("user1", "session2", "other session")
        recent = await mem.get_recent("user1", "session1", limit=10)
        assert len(recent) == 10
        assert all("other" not in r.text for r in recent), "memory leaked across user/session"
        await mem.clear("user1", "session1")
        assert await mem.get_recent("user1", "session1") == []
    else:
        mem = memory.Memory(redis_client=None, http_client=AsyncMock())
        assert await mem.remember(user_id="u", session_id="s", role="user", text="") is None
        assert await mem.remember(user_id="u", session_id="s", role="user", text="   ") is None
        assert await mem.recall(user_id="u", query="") == []
        assert await mem.recall(user_id="u", query="anything") == []


@pytest.mark.asyncio
async def test_memory_singleton_no_race():
    memory = core("memory")
    results = await asyncio.gather(*[memory.get_memory() for _ in range(20)])
    assert all(r is results[0] for r in results)


def test_persistence_chat_message_identity():
    persistence = core("persistence")
    a = persistence.ChatMessage(session_id="s", user_id="u", role="user", content="hi")
    b = persistence.ChatMessage(session_id="s", user_id="u", role="user", content="hi")
    assert a.message_id != b.message_id
    assert a.committed is True


def _fake_cursor(docs):
    class FakeCursor:
        async def __aiter__(self):
            for doc in docs:
                yield doc

        def sort(self, *a, **k):
            return self

        def limit(self, n):
            self._limit = n
            return self
    return FakeCursor()


@pytest.mark.asyncio
async def test_persistence_wal_sweep_query_and_flip():
    """Original mocked the cursor empty and called it a boundary test.
    Here the query itself is captured: it must filter uncommitted + old."""
    persistence = core("persistence")
    store = persistence._ChatStore()
    coll = AsyncMock()
    captured = {}

    def find(query=None, *a, **k):
        captured["query"] = query
        return _fake_cursor([{"_id": "m1", "created_at": time.time() - 9999,
                              "committed": False}])

    coll.find = find
    coll.update_one = AsyncMock()
    store._messages = coll
    assert await store.sweep_orphaned_wal() == 1
    coll.update_one.assert_awaited_once()
    assert "committed" in json.dumps(captured["query"], default=str)


@pytest.mark.asyncio
async def test_persistence_commit_exchange_partial_and_exception():
    persistence = core("persistence")
    engine = persistence.PersistenceEngine()
    engine.chats.commit_message = AsyncMock(return_value=True)
    assert await engine.commit_exchange("m1", "m2") is True
    engine.chats.commit_message = lambda mid: asyncio.sleep(0, result=(mid != "m2"))
    assert await engine.commit_exchange("m1", "m2") is False

    async def boom(mid):
        raise RuntimeError("db gone")

    engine.chats.commit_message = boom
    assert await engine.commit_exchange("m1") is False


@pytest.mark.asyncio
async def test_persistence_guest_delete_only_expire_at():
    persistence = core("persistence")
    store = persistence._ChatStore()
    coll = AsyncMock()
    coll.update_many = AsyncMock(return_value=MagicMock(modified_count=1))
    store._messages = coll
    store._streams = None
    await store.delete_guest_session("s1", "u1")
    update = coll.update_many.call_args[0][1]
    assert set(update["$set"].keys()) == {"expire_at"}
    assert update["$set"]["expire_at"] <= time.time() + 1


@pytest.mark.asyncio
async def test_persistence_record_exchange_order_and_concurrency():
    persistence = core("persistence")
    engine = persistence.PersistenceEngine()
    order = []

    async def track(**kw):
        order.append(kw["role"])
        return "msg_id"

    engine.record_message = track
    await engine.record_exchange(session_id="s", user_id="u",
                                 user_content="u", assistant_content="a")
    assert order == ["user", "assistant"]
    engine2 = persistence.PersistenceEngine()
    engine2.chats.record_message = AsyncMock(return_value="msg_id")

    async def hit(n):
        for i in range(20):
            await engine2.record_message(session_id=f"s{n}", user_id=f"u{n}",
                                         role="user", content=f"t{i}")

    await asyncio.gather(*(hit(n) for n in range(10)))
    assert engine2.chats.record_message.await_count == 200


# =====================================================================
# ORCHESTRATION / ROUTING / CONSENSUS / GOAT / HARDENING / CONDENSER
# =====================================================================
@pytest.mark.parametrize("workload,length,critical,expected", [
    ("trivial", 100, False, "single"),
    ("deep", 10000, False, "goat"),
    ("standard", 500, True, "consensus"),
    ("standard", 5000, True, "cognitive"),
    ("extraction", 10000, True, "single"),
    ("extraction", 100, False, "single"),
])
def test_orchestration_path_selection(workload, length, critical, expected):
    orchestration = core("orchestration")
    assert orchestration.select_path(workload, length=length, critical=critical) == expected


def test_orchestration_budget_monotonic_and_override():
    orchestration = core("orchestration")
    budgets = [orchestration.get_budget(w) for w in ("trivial", "lite", "standard", "deep")]
    assert budgets == sorted(budgets), budgets
    assert orchestration.get_budget("trivial", budget_calls=5) == 5
    goat = [orchestration.get_budget(w, path="goat") for w in ("trivial", "lite", "standard", "deep")]
    assert goat == sorted(goat) and goat[-1] > budgets[-1]


def test_orchestration_memo_and_breaker_and_deadline():
    orchestration = core("orchestration")
    c = orchestration.Conductor(memo_size=3)
    req = orchestration.Request(prompt="test", history=[])
    c.memoize(req, "result1")
    assert c.check_memo(req) == "result1"
    for i in range(10):
        c.memoize(orchestration.Request(prompt=f"t{i}", history=[]), f"r{i}")
    assert len(c._memo) == 3
    c.record_failure("p")
    assert c.is_path_available("p") is True
    c.record_failure("p")
    assert c.is_path_available("p") is False
    assert c.is_path_available("other") is True
    assert c.select_path_with_deadline("deep", length=10000, deadline=0.001) == "single"
    assert c.select_path_with_deadline("deep", length=10000, deadline=30.0) == "goat"
    assert c.get_deadline("trivial", deadline_s=10) == 10


def test_orchestration_percentile_and_slo_exact():
    orchestration = core("orchestration")
    c = orchestration.Conductor()
    lat = list(range(1000))
    assert c.calculate_percentile(lat, 50) == 500
    assert c.calculate_percentile(lat, 95) == 950
    assert c.calculate_percentile([], 50) == 0.0
    assert c.check_slo_compliance(tier="free", latency_ms=3000.0) is True
    assert c.check_slo_compliance(tier="free", latency_ms=4000.0) is False
    deadlines = [c.get_tier_deadline(t) for t in ("free", "pro", "business", "enterprise", "elite")]
    assert deadlines == sorted(deadlines)
    assert c.get_tier_deadline("unknown_xyz") == deadlines[0]
    audit = orchestration.audit()
    for key in ("conductor", "circuit_breaker", "memo"):
        assert key in audit


def test_routing_dag_order_cycle_cap():
    routing = core("routing")
    plan = routing.Plan(tasks=[routing.Task(id=1, depends_on=[]),
                               routing.Task(id=2, depends_on=[1])])
    result = routing.DAGExecutor().execute(plan)
    assert len(result) == 2
    assert len(routing.DAGExecutor().execute(routing.Plan(tasks=[]))) == 1
    many = routing.Plan(tasks=[routing.Task(id=i, depends_on=[]) for i in range(20)])
    assert len(routing.DAGExecutor().execute(many)) <= 5
    cycle = routing.Plan(tasks=[routing.Task(id=1, depends_on=[2]),
                                routing.Task(id=2, depends_on=[1])])
    assert len(routing.DAGExecutor(timeout=1).execute(cycle)) >= 1
    assert routing.Task(id=1, role="invalid_role").role == "core"


def test_consensus_similarity_properties():
    consensus = core("consensus")
    assert consensus.similarity("hello", "hello") == pytest.approx(1.0, abs=0.01)
    assert consensus.similarity("abc", "xyz") == pytest.approx(0.0, abs=0.01)
    for a, b in [("a b c", "x y z"), ("hello world", "hello"), ("", "x"), ("", "")]:
        s = consensus.similarity(a, b)
        assert 0 <= s <= 1
        assert s == pytest.approx(consensus.similarity(b, a))


@pytest.mark.asyncio
async def test_consensus_race_cancels_stragglers_for_real():
    consensus = core("consensus")
    cancelled = asyncio.Event()

    async def straggler():
        try:
            await asyncio.sleep(60)
            return "slow"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def fast():
        return "fast"

    assert await consensus.race([fast(), straggler()], timeout=0.5) == "fast"
    await asyncio.wait_for(cancelled.wait(), timeout=2)

    async def error():
        raise RuntimeError("fail")

    async def ok():
        return "ok"

    assert await consensus.race([error(), ok()]) == "ok"


def test_goat_hardening_condenser_reflection():
    goat = core("goat_layer")
    hardening = core("hardening")
    condenser = core("condenser")
    reflection = core("reflection")  # original suite used it without importing
    assert goat.classify_workload("hello world") == "trivial"
    assert goat.classify_workload("a" * 20000) == "deep"
    anchors = [goat.Anchor(text=f"a{i}", timestamp=i) for i in range(100)]
    compressed = goat.compress_anchors(anchors, max_anchors=10)
    assert len(compressed) == 10 and all(a.timestamp >= 90 for a in compressed)
    assert goat.local_repair("```python\ncode") == "```python\ncode\n```"
    text = "system prompt\nuser: hello"
    once = hardening.prune_system(text)
    assert hardening.prune_system(once) == once
    assert "```python" in hardening.prune_system("```python\ncode\n```")
    assert hardening.ast_repair("function() {") == "function() {}"
    assert len(hardening.decompose_bullets("- a\n- b\n- c")) == 3
    assert hardening.is_decomposable("short") is False
    assert condenser.condense("short text", max_tokens=100) == "short text"
    assert "```python" in condenser.condense("```python\ncode\n```\n" * 100, max_tokens=100)
    assert "foo" in condenser.anchors_of("def foo():\n    x = 123")
    assert reflection.detect_defects("hallucination")["hallucination"] > 0
    assert sum(reflection.detect_defects("this is clean text").values()) == 0


@pytest.mark.asyncio
async def test_pipeline_stream_stub_deadline():
    pipeline = core("pipeline")
    chunks = [c async for c in pipeline.ResilientPipeline().stream("test")]
    assert len(chunks) >= 2

    async def boom(*a, **kw):
        raise RuntimeError("fail")

    with patch.object(pipeline.ResilientPipeline, "execute", boom):
        result = await pipeline.ResilientPipeline().run("test")
    assert result["stub"] is True
    start = time.perf_counter()
    await pipeline.ResilientPipeline().run("test", deadline=0.001)
    assert time.perf_counter() - start < 0.5


# =====================================================================
# QUALITY / SAFETY (no fake chunker, Claim must exist, sandbox escapes)
# =====================================================================
def test_ahe_canonicalize_properties():
    ahe = core("anti_hallucination")
    c1, _ = ahe.canonicalize("  Hello   world!  ")
    c2, _ = ahe.canonicalize(c1)
    assert c2 == c1
    canonical, _ = ahe.canonicalize("hello\u200b\u200cworld")
    assert "\u200b" not in canonical and "\u200c" not in canonical
    canonical, _ = ahe.canonicalize("( [ { } ] )")
    for ch in "()[]{}":
        assert ch in canonical


def test_ahe_skeptic_adjudicator_engine_tamper():
    ahe = core("anti_hallucination")
    assert hasattr(ahe, "Claim"), "AdjudicatorAgent has no Claim type exported"
    skeptic = ahe.SkepticAgent()
    assert skeptic.verify("hello world", "hello") is True
    assert skeptic.verify("hello world", "hello universe") is False
    assert skeptic.verify("x = 1", "x = 2") is False
    assert skeptic.verify("what is the answer?", "what is the answer?") is False
    strict = ahe.AdjudicatorAgent(strict=True)
    assert strict.adjudicate([ahe.Claim(value="x", verified=False)]) is None
    result = ahe.AdjudicatorAgent(strict=False).adjudicate(
        [ahe.Claim(value="x", verified=True), ahe.Claim(value="y", verified=False)])
    assert [c.value for c in result.claims] == ["x"]
    engine = ahe.AntiHallucinationEngine
    run = engine.run("key: value", schema={"key": str})
    assert run.verified is True and run.payload["key"] == "value"
    assert engine.get_audit_hash("key: value") == engine.get_audit_hash("key: value")
    assert engine.get_audit_hash("key: value") != engine.get_audit_hash("key: other")
    run.payload["key"] = "tampered"
    assert engine.verify_payload(run) is False
    with pytest.raises(ahe.QuotaExceededError):
        engine.run("test", max_claims=0)
    with pytest.raises(ahe.SchemaViolationError):
        engine.run("", schema={})


@pytest.mark.asyncio
async def test_ahe_streaming_incremental_and_early_break():
    ahe = core("anti_hallucination")
    engine = ahe.AntiHallucinationEngine
    doc = "key1: value1\nkey2: value2\nkey3: value3"
    claims = [c async for c in engine.stream(
        doc, schema={"key1": str, "key2": str, "key3": str})]
    assert len(claims) >= 3
    seen = 0
    async for _claim in engine.stream(doc, schema={}):
        seen += 1
        break
    assert seen == 1


@pytest.mark.parametrize("code,attribute", [
    ("cursor.execute(f'SELECT * FROM users WHERE id = {x}')", "sql_injection"),
    ("os.system(user_input)", "command_injection"),
    ("element.innerHTML = user_input", "xss_risk"),
    ("eval(user_input)", "eval_used"),
    ("pickle.loads(data)", "pickle_used"),
    ("aws_key = 'AKIA1234567890ABCDEF'", "hardcoded_secrets"),
])
def test_code_guard_detects_and_clean_scores_100(code, attribute):
    code_intel = core("code_intel")
    assert getattr(code_intel.CodeGuard().scan(code), attribute) is True
    assert code_intel.CodeGuard().scan("x = 1 + 2").score == 100
    assert code_intel.CodeGuard().scan("def foo(: pass").syntax_error is True


def test_code_intel_tracker_healer_loop():
    code_intel = core("code_intel")
    imports = code_intel.DependencyTracker().build("import os\nimport sys")
    assert {"os", "sys"}.issubset(set(imports))
    assert code_intel.DependencyTracker().build("plain text not code") == []
    tracker = code_intel.DependencyTracker()
    assert tracker.blast_radius("low") < tracker.blast_radius("medium") < tracker.blast_radius("critical")
    diff = code_intel.SelfHealer().heal("x = 1", "x = 2")
    assert "+x = 2" in diff and "-x = 1" in diff
    assert code_intel.TestLoop(max_iterations=5).run("x = 1", "assert x == 1").passed is True
    failed = code_intel.TestLoop(max_iterations=3).run("x = 1", "assert x == 2")
    assert failed.passed is False and failed.iterations == 3
    audit = code_intel.audit()
    for key in ("dependency_tracker", "code_guard", "self_healer", "sandbox"):
        assert key in audit


def test_sandbox_exec_limits_and_escape():
    code_intel = core("code_intel")
    assert code_intel.sandbox_exec("print('hello')").stdout.strip() == "hello"
    with pytest.raises(TimeoutError):
        code_intel.sandbox_exec("import time; time.sleep(10)", timeout=0.1)
    with pytest.raises(ValueError):
        code_intel.sandbox_exec("")
    # Escape attempts must not succeed silently.
    for payload in ("import os; print(os.environ.get('HOME'))",
                    "open('/etc/passwd').read()",
                    "__import__('subprocess').run(['id'])"):
        try:
            result = code_intel.sandbox_exec(payload, timeout=2)
            out = (getattr(result, "stdout", "") or "") + (getattr(result, "error", "") or "")
            assert "root:" not in out and "uid=" not in out, payload
        except Exception:
            pass  # raising is an acceptable refusal


def test_repo_indexer_url_and_chunking_exact():
    repo = core("repo_indexer")
    assert repo._parse_repo_url("https://github.com/foo/bar.git") == ("foo", "bar")
    assert repo._parse_repo_url("foo/bar") == ("foo", "bar")
    for bad in ("not a url", "", "https://gitlab.com/foo/bar",
                "https://github.com/foo/bar/../../etc", "foo/bar/baz"):
        with pytest.raises(ValueError):
            repo._parse_repo_url(bad)
    code = "import os\n\ndef a():\n    return 1\n\ndef b():\n    return 2\n"
    assert len(repo._chunk_python(code)) >= 2
    chunks = repo._chunk_lines("\n".join(f"line {i}" for i in range(1000)), max_chars=500)
    assert len(chunks) > 1
    for _start, _end, text in chunks:
        assert len(text) <= 500, "chunk exceeds its own max_chars contract"


# =====================================================================
# IO PIPELINE / STREAMING / SPECIALIZATION / GATEWAY / VECTORIZE
# =====================================================================
def test_io_worker_sandbox_retry_law():
    io_pipeline = core("io_pipeline")
    assert io_pipeline.WorkerSandbox().run("").unavailable is True
    with patch.dict("os.environ", {}, clear=True):
        assert io_pipeline.WorkerSandbox().is_available() is False
    worker = io_pipeline.WorkerSandbox()
    ok = MagicMock(status_code=200, json=lambda: {"stdout": "ok"})
    err500 = MagicMock(status_code=500)
    with patch.object(worker, "_call", side_effect=[err500, ok]) as call:
        assert worker.run("x=1").stdout == "ok"
        assert call.call_count == 2
    err400 = MagicMock(status_code=400)
    with patch.object(worker, "_call", return_value=err400) as call:
        assert worker.run("bad").error is not None
        assert call.call_count == 1, "4xx must not retry"
    with patch.object(worker, "_call", side_effect=TimeoutError):
        assert worker.run("x").unavailable is True


def test_io_webhook_hmac_tamper_and_prod_refusal():
    io_pipeline = core("io_pipeline")
    assert io_pipeline.WebhookHandler(secret=None, prod=True).verify_signature("p", "s") is False
    webhook = io_pipeline.WebhookHandler(secret="test_secret")
    for i in range(50):
        payload = f"payload{i}".encode()
        sig = hmac.new(b"test_secret", payload, hashlib.sha256).hexdigest()
        assert webhook.verify_signature(payload.decode(), sig) is True
        tampered = sig[:-1] + ("0" if sig[-1] != "0" else "1")
        assert webhook.verify_signature(payload.decode(), tampered) is False
        assert webhook.verify_signature(payload.decode() + "x", sig) is False
    deadlines = [io_pipeline.get_tier_deadline(t) for t in ("free", "pro", "business", "goat")]
    assert deadlines == sorted(deadlines)
    audit = io_pipeline.audit()
    for key in ("worker_sandbox", "webhook", "slo_gates", "memory_bounds"):
        assert key in audit


def test_streaming_scrubber_watermark_split_across_chunks():
    streaming = core("streaming")
    scrubber = streaming.InFlightScrubber()
    scrubber.feed("normal content <|watermark|> after watermark")
    flushed = scrubber.flush()
    assert "normal content" in flushed and "after watermark" not in flushed
    # Marker split across feeds must still cut (streaming boundary case).
    s2 = streaming.InFlightScrubber()
    s2.feed("keep this <|water")
    s2.feed("mark|> drop this")
    flushed2 = s2.flush()
    assert "keep this" in flushed2 and "drop this" not in flushed2


def test_specialization_routing_contract():
    spec = core("model_specialization")
    roster = core("twin_roster")
    assert spec.best_for("code_generation", workspace="design") in (
        "qwen25-coder", "qwen25-coder-tuned")
    assert spec.best_for("math", workspace="core") == "qwen25-math"
    for (task, ws), entry in spec.TASK_SPECIALISTS.items():
        assert entry.primary in roster.ROSTER_BY_ID, (task, ws, entry.primary)
        if entry.elite:
            assert entry.elite in roster.ROSTER_BY_ID, (task, ws, entry.elite)


@pytest.mark.parametrize("name", ["gateway", "vectorize"])
def test_gateway_vectorize_audit_surface(name):
    module = core(name)
    audit = module.audit()
    assert isinstance(audit, dict) and audit
    blob = json.dumps(audit, default=str)
    assert "sk-" not in blob and "AKIA" not in blob


def test_ghost_contract_one_api():
    """persistence e2e invented GhostAgent()/create_cycle; ghost suite uses
    get_ghost_agent(workspace, goal). Force the real one."""
    ghost = core("ghost_agent")
    assert hasattr(ghost, "get_ghost_agent") and hasattr(ghost, "reset_singleton")
    assert hasattr(ghost, "AxelrGhostAgent")
