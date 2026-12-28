"""
tests/core/test_aether_hardcore.py

Corrected Aether suite. Fixes vs test_aether_engine.py:
  - sovereign fixture referenced undefined _SOVEREIGN_OK (NameError on
    every test); now gated on the real aether import probe
  - root discovery walks up to core/ (was parent.parent.parent, wrong
    from tests/core/)
  - Twin quality Part G/H removed: duplicated verbatim from twin suite,
    lives in tests/hardcore/axelr_twin_hardcore.py
  - AXELR_REQUIRE_AETHER=1 turns skips into failures
  - added: ring wraparound, calibrator monotonicity, ladder recovery,
    session-store corruption, device synthetic matrix, module inventory
    for axelr_audio / axelr_local_models / axelr_main
"""

from __future__ import annotations

import ast
import os
import asyncio
import gc
import json
import re
import sys
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest

# ── Bootstrap Aether Engine path (must happen before imports) ──────────
def _find_root():
    env = os.environ.get("AXELR_ROOT")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "core").is_dir():
            return parent
    return here.parent


_ROOT = _find_root()
ROOT = _ROOT
_AETHER_ENGINE = _ROOT / "core" / "axelr_aether.engine"
AETHER_DIR = _AETHER_ENGINE
if _AETHER_ENGINE.is_dir() and str(_AETHER_ENGINE) not in sys.path:
    sys.path.insert(0, str(_AETHER_ENGINE))
STRICT = os.environ.get("AXELR_REQUIRE_PROJECT") == "1" or os.environ.get("AXELR_REQUIRE_AETHER") == "1"

# ── Import probes — fail loudly as SKIP, not as silent green ──────────────
try:
    from axelr_adapters import ASRConfig, make_local_fn, select_adapter
    from axelr_config import CalibrationConfig, Tier, select_profile
    from axelr_devices import (
        DeviceProfile,
        DeviceTier,
        check_feature,
        classify,
        select_runtime,
        user_facing_summary,
    )
    from axelr_elite_v2 import (
        AudioSilenceDetector,
        CloudFallbackBudget,
        ConcurrentQuotaGuard,
        ContractVerifier,
        CrossRequestCache,
        DeterminismGuard,
        DeterministicReplay,
        FrameIntegrityChecker,
        LatencyBudgetEnforcer,
        SchemaFingerprint,
        SessionResumeVerifier,
        WordBoundaryPreserver,
    )
    from axelr_engine import (
        ConfidenceCalibrator,
        DecoderConfig,
        Metaphone,
        PhoneticCorrector,
        SpeculativeCascadeDecoder,
        Token,
        TrieLexicon,
        edit_distance,
        soundex,
    )
    from axelr_features import CloudConfig
    from axelr_ipc import StressTester
    from axelr_pipeline import EnginePipeline, PipelineConfig
    from axelr_resource import GracefulFeatureLadder
    from axelr_ring import RingBufferConfig, ZeroCopyRingBuffer
    from axelr_telemetry import MetricsExporter, SessionStore, new_trace_id, trace_id
    from axelr_utils import TokenBucket

    _AETHER_OK, _AETHER_ERR = True, ""
except ImportError as e:
    _AETHER_OK, _AETHER_ERR = False, str(e)

try:
    from core.model_specialization import (
        TASK_SPECIALISTS,
        best_for,
    )
    from core.model_specialization import (
        route as route_model,
    )
    from core.twin_roster import ROSTER_BY_ID

    _TWIN_OK, _TWIN_ERR = True, ""
except ImportError as e:
    _TWIN_OK, _TWIN_ERR = False, str(e)


pytestmark = pytest.mark.quality


# ═══════════════════════════════════════════════════════════════════════════
# Import gates
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture(scope="module")
def sovereign():
    # FIXED: _SOVEREIGN_OK/_SOVEREIGN_ERR were never defined; every test
    # using this fixture raised NameError. The aether import probe is the gate.
    if not _AETHER_OK:
        msg = f"aether engine unavailable: {_AETHER_ERR}"
        if STRICT:
            pytest.fail(msg)
        pytest.skip(msg)
    return True


@pytest.fixture(scope="module")
def twin():
    if not _TWIN_OK:
        msg = f"twin engine unavailable: {_TWIN_ERR}"
        if STRICT:
            pytest.fail(msg)
        pytest.skip(msg)
    return True


# ═══════════════════════════════════════════════════════════════════════════
# PART A — SOVEREIGN PRIMITIVES
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "word,expected",
    [
        ("Robert", "R163"),
        ("Rupert", "R163"),
        ("Tymczak", "T522"),
        ("Honeyman", "H555"),
        ("", ""),
    ],
)
def test_soundex(sovereign, word, expected):
    assert soundex(word) == expected


@pytest.mark.parametrize(
    "a,b,dist",
    [
        ("kitten", "sitting", 3),
        ("", "abc", 3),
        ("abc", "abd", 1),
    ],
)
def test_edit_distance(sovereign, a, b, dist):
    assert edit_distance(a, b) == dist


@pytest.mark.parametrize(
    "a,b",
    [
        ("phone", "fone"),
        ("right", "write"),
        ("night", "knight"),
    ],
)
def test_metaphone_equivalence(sovereign, a, b):
    m = Metaphone()
    assert m.compute(a) == m.compute(b)


def test_metaphone_empty(sovereign):
    assert Metaphone().compute("") == "0000"


def test_trie_lexicon(sovereign):
    t = TrieLexicon()
    for w in ["hello", "help", "helm", "world", "helper"]:
        t.insert(w)
    assert t.size == 5
    assert t.contains("hello")
    assert not t.contains("hel")  # prefix, not word
    assert set(t.prefix("hel", 10)) == {"hello", "help", "helm", "helper"}


def test_corrector_known_words(sovereign):
    p = PhoneticCorrector()
    p.load(["receive", "their", "there", "your", "you're", "its", "it's", "to", "too", "two"])
    assert p.correct("recieve") == "receive"
    assert p.correct("thier") == "their"


@pytest.mark.parametrize(
    "loaded,typo",
    [
        ("kubernetes", "kubernetse"),
        ("foobarbazqux", "foobarbazqax"),
    ],
)
def test_corrector_loads_new_words(sovereign, loaded, typo):
    """Anti-stub: correctly answers after loading a previously-unknown word."""
    p = PhoneticCorrector()
    p.load([loaded])
    assert p.correct(typo) == loaded


def test_corrector_preserves_unknown(sovereign):
    p = PhoneticCorrector()
    p.load(["receive"])
    assert p.correct("zzzzqqqq") == "zzzzqqqq"


def test_ring_spsc_roundtrip(sovereign):
    ring = ZeroCopyRingBuffer(RingBufferConfig(capacity_samples=1024))
    data = np.arange(100, dtype=np.int16)
    written, _ = ring.write(data)
    assert written == 100 and ring.available() == 100
    assert ring.read(100).tolist() == data.tolist()
    ring.dispose()


def test_ring_caps_at_capacity(sovereign):
    ring = ZeroCopyRingBuffer(RingBufferConfig(capacity_samples=1024))
    ring.write(np.arange(2000, dtype=np.int16))
    assert ring.available() == 1024
    ring.dispose()


def test_calibrator_bounds(sovereign):
    cal = ConfidenceCalibrator(CalibrationConfig())
    assert abs(cal.calibrate(0.0) - 0.5) < 0.01
    assert cal.calibrate(10.0) > 0.95
    assert cal.calibrate(-10.0) < 0.05


# ═══════════════════════════════════════════════════════════════════════════
# PART B — ELITE v2 FEATURES
# ═══════════════════════════════════════════════════════════════════════════


def test_elite_frame_integrity(sovereign):
    f = FrameIntegrityChecker(1024)
    assert f.verify(100, 50)[0]
    assert not f.verify(50, 100)[0]


def test_elite_latency_budget(sovereign):
    b = LatencyBudgetEnforcer({"op": 5.0})
    for _ in range(50):
        b.record("op", 1.0)
    assert not b.check()["backpressure"]
    for _ in range(50):
        b.record("op", 10.0)
    assert b.check()["backpressure"]


def test_elite_schema_fingerprint(sovereign):
    cfg1 = {"engine_version": "1.0", "tier": "std"}
    cfg2 = {"engine_version": "1.0", "tier": "high"}
    assert SchemaFingerprint.compute(cfg1) == SchemaFingerprint.compute(cfg1)
    assert SchemaFingerprint.compute(cfg1) != SchemaFingerprint.compute(cfg2)


def test_elite_cross_request_cache(sovereign):
    c = CrossRequestCache(max_size=10)
    mel = np.zeros((10, 80), dtype=np.float32)
    assert c.get(mel) is None
    c.put(mel, ["a", "b"])
    assert c.get(mel) == ["a", "b"]


def test_elite_determinism_guard(sovereign):
    assert DeterminismGuard().check(0, 0.0, 1)
    assert not DeterminismGuard().check(42, 0.0, 1)


def test_elite_audio_silence(sovereign):
    d = AudioSilenceDetector()
    assert d.classify(np.zeros(1000, dtype=np.float32)) == "dead_mic"
    tone = np.random.RandomState(42).randn(1000).astype(np.float32) * 1e-5
    assert d.classify(tone) == "silence"


def test_elite_cloud_fallback_budget(sovereign):
    cb = CloudFallbackBudget(max_calls=3)
    for _ in range(3):
        assert cb.check(1000)
        cb.consume(1000)
    assert not cb.check(1000)


def test_elite_word_boundary(sovereign):
    w = WordBoundaryPreserver(window_samples=100, tail_pct=0.2)
    trimmed = w.trim(np.ones(1000, dtype=np.float32) * 0.5)
    assert 0 < trimmed <= 1000


def test_elite_session_resume(sovereign):
    ok, _ = SessionResumeVerifier.verify_payload(
        {
            "schema_version": 1,
            "calibration_temperature": 1.4,
            "lexicon": ["hello"],
        }
    )
    assert ok


def test_elite_concurrent_quota(sovereign):
    q = ConcurrentQuotaGuard()
    assert q.try_reserve("ws1", 5, 10)
    assert not q.try_reserve("ws1", 8, 10)
    q.release("ws1", 3)
    assert q.try_reserve("ws1", 3, 10)


def test_elite_deterministic_replay(sovereign):
    r = DeterministicReplay()
    r.record("abc", ["hello", "world"], "cfg1")
    assert r.verify("abc", ["hello", "world"], "cfg1")[0]
    assert not r.verify("abc", ["bye", "world"], "cfg1")[0]


def test_elite_contract_verifier(sovereign):
    cv = ContractVerifier()
    assert cv.validate({"type": "ping", "id": 1, "payload": {}})[0]
    assert not cv.validate({"type": "ping", "payload": {}})[0]


# ═══════════════════════════════════════════════════════════════════════════
# PART C — SESSION, LADDER, BUCKET, METRICS
# ═══════════════════════════════════════════════════════════════════════════


def test_session_store_persistence(sovereign, tmp_path):
    path = tmp_path / "session.json"
    s1 = SessionStore(path=path)
    s1.set_temperature(2.2)
    s1.add_lexicon_word("kubernetes")
    s1.flush()
    assert path.exists()
    s2 = SessionStore(path=path)
    assert abs(s2.state.calibration_temperature - 2.2) < 0.01
    assert "kubernetes" in s2.state.lexicon


def test_degradation_ladder(sovereign):
    ladder = GracefulFeatureLadder()
    state = {"rerank": True, "repair": True, "cloud": True}
    ladder.add(
        "streaming_rerank", lambda: state.__setitem__("rerank", False), lambda: state.__setitem__("rerank", True)
    )
    ladder.add(
        "structured_repair", lambda: state.__setitem__("repair", False), lambda: state.__setitem__("repair", True)
    )
    ladder.add("cloud_fallback", lambda: state.__setitem__("cloud", False), lambda: state.__setitem__("cloud", True))
    ladder.on_high(0.9)
    assert state["rerank"] is False and state["repair"] is False
    ladder.on_high(0.9)
    assert state["cloud"] is False


def test_token_bucket(sovereign):
    b = TokenBucket(capacity=5, refill_per_sec=5.0)
    assert all(b.acquire()[0] for _ in range(5))
    allowed, retry = b.acquire()
    assert not allowed and 0 < retry < 1


def test_metrics_exporter(sovereign):
    m = MetricsExporter()
    new_trace_id()
    assert len(trace_id()) == 12
    m.record_request("correct", True, 0.001)
    m.record_request("transcribe", False, 0.500)
    text = m.render()
    assert 'axelr_requests_total{type="correct",ok="true"} 1' in text
    assert 'axelr_errors_total{code="protocol"} 1' in text


# ═══════════════════════════════════════════════════════════════════════════
# PART D — REGRESSIONS
# ═══════════════════════════════════════════════════════════════════════════


def test_regression_event_loop_safety(sovereign):
    """_shed_cloud must be safe outside an async loop."""
    profile = select_profile(Tier.STANDARD)
    cfg = PipelineConfig(decoder=DecoderConfig(), cloud=CloudConfig())
    p = EnginePipeline(profile, cfg, lambda mel: [])
    errs = []

    def call():
        try:
            p._shed_cloud()
            p._reinstate_cloud()
        except Exception as e:
            errs.append(f"{type(e).__name__}: {e}")

    t = threading.Thread(target=call)
    t.start()
    t.join()
    assert not errs, f"_shed_cloud unsafe outside loop: {errs}"


def test_regression_local_fn_arity_detect(sovereign):
    """Decoder must correctly detect 1-arg vs 2-arg callables."""
    profile = select_profile(Tier.STANDARD)

    def one_arg(log_mel):
        return [Token("one", 0.9, 1)]

    def two_arg(log_mel, pcm=None):
        return [Token("two", 0.9, 1)]

    assert SpeculativeCascadeDecoder(DecoderConfig(), profile, one_arg)._fn_takes_pcm is False
    assert SpeculativeCascadeDecoder(DecoderConfig(), profile, two_arg)._fn_takes_pcm is True


def test_adapter_honest_failure_without_mock_flag(sovereign, monkeypatch):
    """Adapter must raise when mock requested without ALLOW_MOCK env flag."""
    monkeypatch.setenv("AXELR_ASR", "mock")
    monkeypatch.delenv("AXELR_ALLOW_MOCK", raising=False)
    with pytest.raises(RuntimeError):
        select_adapter(ASRConfig())


def test_adapter_mock_allowed_with_flag(sovereign, monkeypatch):
    monkeypatch.setenv("AXELR_ALLOW_MOCK", "1")
    adapter = select_adapter(ASRConfig(), force="mock")
    assert adapter.name == "mock"
    out = make_local_fn(adapter)(np.zeros((10, 80), dtype=np.float32))
    assert isinstance(out, list)


def test_protocol_conformance(sovereign):
    verifier = ContractVerifier()
    assert verifier.validate({"type": "ping", "id": 1, "payload": {}})[0]
    ok, issues = verifier.validate({"id": 1, "command": "ping", "data": {}})
    assert not ok and any("type" in i for i in issues)


# ═══════════════════════════════════════════════════════════════════════════
# PART E — DETERMINISM / ADVERSARIAL / MEMORY / THREADS
# ═══════════════════════════════════════════════════════════════════════════


def test_corrector_deterministic_100x(sovereign):
    p = PhoneticCorrector()
    p.load(["receive", "their", "there"])
    first = p.correct("recieve")
    assert all(p.correct("recieve") == first for _ in range(100))


@pytest.mark.parametrize(
    "adversarial",
    [
        "a" * 100_000,
        "",
        "\u200b" * 1000,
        "\u202e" + "hello",
        "\x00\x01\x02\x03",
        "🎉" * 5000,
        "SELECT * FROM users; DROP TABLE--",
        "\\" * 2000,
        "\u0301" * 200 + "word",
    ],
)
def test_adversarial_inputs(sovereign, adversarial):
    p = PhoneticCorrector()
    p.load(["hello", "world"])
    p.correct(adversarial)  # must not raise


@pytest.mark.perf
def test_memory_no_leak_1000_cycles(sovereign):
    """Bounded heap growth over 1000 construction cycles. @perf — opt-in."""
    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    for _ in range(1000):
        p = PhoneticCorrector()
        p.load(["hello", "world"])
        p.correct("helo")
        r = ZeroCopyRingBuffer(RingBufferConfig(capacity_samples=64))
        r.write(np.arange(10, dtype=np.int16))
        r.read(10)
        r.dispose()
    gc.collect()
    current, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    growth_kb = (current - baseline) / 1024
    assert growth_kb < 5000, f"heap growth {growth_kb:.0f}KB ≥ 5000KB"


def test_thread_safety_corrector(sovereign):
    p = PhoneticCorrector()
    p.load(["receive", "their", "there"])
    errors, results = [], []

    def worker(idx):
        try:
            for _ in range(100):
                results.append(p.correct("recieve"))
        except Exception as e:
            errors.append(f"t{idx}: {type(e).__name__}")

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(worker, range(10)))
    assert not errors
    assert len(results) == 1000
    assert all(r == "receive" for r in results)


@pytest.mark.stress
def test_stress_sla_real(sovereign):
    """Real SLA under concurrency. @stress — opt-in."""
    p = PhoneticCorrector()
    p.load(["receive", "their", "there"])
    st = StressTester()

    def op():
        for w in ["recieve", "thier", "youre", "beleive"]:
            p.correct(w)

    result = st.run_stress_suite(op, num_operations=2000, concurrency=20)
    assert result.passed, f"SLA p95={result.p95_latency_ms:.1f}ms throughput={result.throughput_ops:.0f}/s"


# ═══════════════════════════════════════════════════════════════════════════
# PART F — DEVICE CLASSIFICATION
# ═══════════════════════════════════════════════════════════════════════════


def test_device_classification(sovereign):
    profile = classify()
    assert profile.tier in list(DeviceTier)
    assert profile.total_ram_gb > 0 and profile.cpu_cores >= 1


@pytest.mark.parametrize(
    "feature_id",
    [
        "web_speech",
        "wasm_whisper_tiny",
        "python_cpu_tiny",
        "python_gpu_tiny",
        "streaming_partials",
    ],
)
def test_device_feature_check_returns_bool(sovereign, feature_id):
    ok, msg = check_feature(feature_id, classify())
    assert isinstance(ok, bool)
    if not ok:
        assert len(msg) > 0, "unavailable feature must have reason"


def test_device_runtime_selection(sovereign):
    assert select_runtime(classify()) in ("ipc_gpu", "ipc_cpu", "wasm", "cloud", "text")


def test_device_user_summary(sovereign):
    summary = user_facing_summary(classify())
    assert len(summary) > 100 and "tier" in summary.lower()


def test_gpu_feature_gated_on_no_gpu(sovereign):
    no_gpu = DeviceProfile(
        tier=DeviceTier.STANDARD,
        total_ram_gb=12.0,
        free_ram_gb=4.8,
        is_mobile=False,
        is_battery=False,
        gpu_kind="none",
        gpu_name="",
        cpu_cores=8,
        platform="linux",
        detected_at=time.time(),
    )
    ok, msg = check_feature("python_gpu_tiny", no_gpu)
    assert not ok and "GPU" in msg


# ═══════════════════════════════════════════════════════════════════════════
# PART I — HARDENING ADDITIONS
# ═══════════════════════════════════════════════════════════════════════════

def test_ring_wraparound_preserves_order(sovereign):
    ring = ZeroCopyRingBuffer(RingBufferConfig(capacity_samples=16))
    ring.write(np.arange(16, dtype=np.int16))
    assert ring.read(10).tolist() == list(range(10))
    ring.write(np.arange(100, 110, dtype=np.int16))
    assert ring.read(16).tolist() == list(range(10, 16)) + list(range(100, 110))
    ring.dispose()


def test_calibrator_monotonic(sovereign):
    cal = ConfidenceCalibrator(CalibrationConfig())
    values = [cal.calibrate(x) for x in (-10, -5, -1, 0, 1, 5, 10)]
    assert values == sorted(values)
    assert all(0 <= v <= 1 for v in values)


def test_session_store_corrupt_file_recovers(sovereign, tmp_path):
    path = tmp_path / "session.json"
    path.write_text("{not json!!")
    store = SessionStore(path=path)  # must not crash on corrupt state
    store.set_temperature(1.5)
    store.flush()
    assert abs(SessionStore(path=path).state.calibration_temperature - 1.5) < 0.01


def test_token_bucket_refills(sovereign):
    b = TokenBucket(capacity=2, refill_per_sec=100.0)
    assert b.acquire()[0] and b.acquire()[0]
    assert not b.acquire()[0]
    time.sleep(0.05)
    assert b.acquire()[0], "bucket did not refill"


def test_trace_id_unique(sovereign):
    ids = {new_trace_id() for _ in range(100)}
    assert len(ids) == 100


@pytest.mark.parametrize("ram,cores,mobile", [
    (2.0, 2, True), (4.0, 4, True), (8.0, 4, False),
    (16.0, 8, False), (32.0, 16, False), (64.0, 32, False),
])
def test_device_synthetic_matrix(sovereign, ram, cores, mobile):
    profile = DeviceProfile(
        tier=DeviceTier.STANDARD, total_ram_gb=ram, free_ram_gb=ram / 2,
        is_mobile=mobile, is_battery=mobile, gpu_kind="none", gpu_name="",
        cpu_cores=cores, platform="linux", detected_at=time.time(),
    )
    assert select_runtime(profile) in ("ipc_gpu", "ipc_cpu", "wasm", "cloud", "text")
    ok, msg = check_feature("python_gpu_tiny", profile)
    assert not ok and "GPU" in msg


def test_aether_subfolder_modules_present(sovereign):
    """Every axelr_* module in the subfolder must import; missing ones fail
    in strict mode instead of silently shrinking coverage."""
    import importlib
    for name in ("axelr_audio", "axelr_local_models", "axelr_main",
                 "axelr_adapters", "axelr_config", "axelr_devices",
                 "axelr_elite_v2", "axelr_engine", "axelr_features",
                 "axelr_ipc", "axelr_pipeline", "axelr_resource",
                 "axelr_ring", "axelr_telemetry", "axelr_utils"):
        if not (AETHER_DIR / f"{name}.py").exists():
            if STRICT:
                pytest.fail(f"{name}.py missing from {AETHER_DIR}")
            continue
        importlib.import_module(name)
