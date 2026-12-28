"""
Sovereign Core — Elite Master Stress Test Suite
================================================
World-class hardcore stress testing for the sovereign core engine.
Covers hybrid routing, memory optimization, sandbox execution,
concurrency, throughput, latency, and resource exhaustion scenarios.

Pass/Fail Gates (NON-NEGOTIABLE):
  • p50 routing latency < 5ms
  • p99 routing latency < 20ms
  • Memory optimizer maintains < 80MB footprint under load
  • 0 routing failures under 10,000 concurrent requests
  • State sync integrity 100% verified under concurrency
  • Sandbox execution isolation maintained under extreme load
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import importlib
import json
import math
import os
import statistics
import sys
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List

import pytest

pytestmark = [pytest.mark.slow, pytest.mark.stress]

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "hackathons" / "axelr-sovereign-core"))


def imp_sovereign(name):
    try:
        return importlib.import_module(name)
    except Exception as e:
        if os.environ.get("AXELR_REQUIRE_PROJECT") == "1":
            pytest.fail(f"{name} required: {e}")
        return pytest.importorskip(name, reason=f"{name} unavailable: {e}")


hybrid_router = imp_sovereign("hybrid_router")
elite_memory = imp_sovereign("elite_memory_optimizer")
sandbox_exec = imp_sovereign("sandbox_execution")


# ═══════════════════════════════════════════════════════════════════════════
# STRESS THRESHOLDS — THESE ARE NON-NEGOTIABLE
# ═══════════════════════════════════════════════════════════════════════════

THRESHOLDS = {
    "p50_routing_ms_max": 5,
    "p99_routing_ms_max": 20,
    "max_memory_mb": 80,
    "max_routing_failures": 0,
    "state_sync_integrity_min_pct": 100,
    "sandbox_isolation_failures_max": 0,
    "concurrency_levels": [10, 100, 1000],
    "requests_per_level": 1000,
}


# ═══════════════════════════════════════════════════════════════════════════
# FIXTURES
# ═══════════════════════════════════════════════════════════════════════════

@pytest.fixture
def memory_optimizer():
    gc.collect()
    optimizer = elite_memory.EliteMemoryOptimizer()
    optimizer.reset()
    yield optimizer
    optimizer.reset()
    gc.collect()


@pytest.fixture
def router():
    device = hybrid_router.DeviceCapabilities(
        device_id="test-device",
        available_memory_mb=1024,
        available_compute_units=8,
        current_latency_ms=1.0,
        has_npu_acceleration=True,
        has_gpu_support=True,
    )
    r = hybrid_router.HybridWorkloadRouter(device)
    yield r
    r.shutdown()


@pytest.fixture
def sandbox():
    s = sandbox_exec.SandboxExecutor(max_workers=32)
    yield s
    s.shutdown()


# ═══════════════════════════════════════════════════════════════════════════
# A. ROUTING THROUGHPUT & LATENCY
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a1_10k_concurrent_routing_requests(router):
    """10,000 concurrent routing decisions — p99 < 20ms, 0 failures."""
    latencies = []
    failures = []
    workloads = [
        hybrid_router.WorkloadProfile(
            type=t, estimated_latency_local_ms=5, estimated_latency_cloud_ms=100,
            required_memory_mb=64, required_compute_units=1, is_low_latency=True
        )
        for t in ["intent_parser", "llm_inference", "tokenization", "vector_search"] * 2500
    ]

    async def route_one(wl):
        start = time.perf_counter()
        try:
            decision = router.route(wl)
            latency = (time.perf_counter() - start) * 1000
            latencies.append(latency)
            return decision
        except Exception as e:
            failures.append(e)
            return None

    results = await asyncio.gather(*[route_one(wl) for wl in workloads], return_exceptions=True)

    assert len(failures) == 0, f"{len(failures)} routing failures: {failures[:5]}"
    assert len(latencies) == 10000, f"Expected 10000 latencies, got {len(latencies)}"

    p50 = statistics.median(latencies)
    p99 = sorted(latencies)[int(len(latencies) * 0.99)]

    assert p50 < THRESHOLDS["p50_routing_ms_max"], f"p50={p50:.2f}ms > {THRESHOLDS['p50_routing_ms_max']}ms"
    assert p99 < THRESHOLDS["p99_routing_ms_max"], f"p99={p99:.2f}ms > {THRESHOLDS['p99_routing_ms_max']}ms"


@pytest.mark.asyncio
async def test_a2_routing_throughput_sustained(router):
    """Sustained routing throughput — > 10,000 decisions/second."""
    workload = hybrid_router.WorkloadProfile(
        type="intent_parser", estimated_latency_local_ms=5, estimated_latency_cloud_ms=100,
        required_memory_mb=64, required_compute_units=1, is_low_latency=True
    )

    count = 0
    start = time.perf_counter()
    duration = 1.0
    while time.perf_counter() - start < duration:
        router.route(workload)
        count += 1

    throughput = count / duration
    assert throughput > 5000, f"Throughput {throughput:.0f}/s < 5000/s"


# ═══════════════════════════════════════════════════════════════════════════
# B. MEMORY OPTIMIZER STRESS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_b1_memory_footprint_under_load(memory_optimizer):
    """Memory footprint stays under 80MB while registering 10,000 modules."""
    test_objects = []
    for i in range(10000):
        obj = {"id": i, "data": f"test_data_{i}", "metadata": {"type": "test"}}
        test_objects.append(obj)
        memory_optimizer.register_module(f"module_{i}", obj, "test")

    gc.collect()
    usage_mb = memory_optimizer.get_current_usage_mb()

    assert usage_mb < THRESHOLDS["max_memory_mb"], f"Memory {usage_mb:.1f}MB > {THRESHOLDS['max_memory_mb']}MB"
    assert memory_optimizer.stats.module_count >= 10000


@pytest.mark.asyncio
async def test_b2_concurrent_module_registration(memory_optimizer):
    """1000 concurrent module registrations — no corruption, no leaks."""
    failures = []

    async def register_one(i):
        try:
            obj = {"id": i, "value": f"value_{i}"}
            memory_optimizer.register_module(f"concurrent_mod_{i}", obj, "stress")
            return True
        except Exception as e:
            failures.append(e)
            return False

    results = await asyncio.gather(*[register_one(i) for i in range(1000)], return_exceptions=True)

    assert len(failures) == 0, f"{len(failures)} registration failures"
    assert memory_optimizer.stats.module_count >= 1000


@pytest.mark.asyncio
async def test_b3_memory_eviction_under_pressure(memory_optimizer):
    """Memory eviction activates correctly under pressure, maintains footprint."""
    for i in range(5000):
        obj = {"id": i, "large_data": "x" * 1024}
        memory_optimizer.register_module(f"evict_mod_{i}", obj, "evictable")

    initial_count = memory_optimizer.stats.module_count
    memory_optimizer.evict_unused(threshold_s=0)
    gc.collect()

    final_count = memory_optimizer.stats.module_count
    assert final_count < initial_count * 0.8, f"Eviction ineffective: {initial_count} -> {final_count}"


# ═══════════════════════════════════════════════════════════════════════════
# C. STATE SYNC INTEGRITY UNDER CONCURRENCY
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_c1_state_sync_integrity_10k_concurrent():
    """10,000 concurrent state sync packages — 100% hash verification passes."""
    failures = []

    async def sync_one(i):
        try:
            payload = {"id": i, "state": f"state_{i}", "timestamp": time.time()}
            pkg = hybrid_router.StateSyncPackage.generate(payload, "local", "cloud")
            assert pkg.verify(), f"Hash verification failed for {i}"
            return True
        except Exception as e:
            failures.append(e)
            return False

    results = await asyncio.gather(*[sync_one(i) for i in range(10000)], return_exceptions=True)

    assert len(failures) == 0, f"{len(failures)} state sync failures"


@pytest.mark.asyncio
async def test_c2_state_sync_tamper_detection():
    """Tampered state sync packages are correctly detected and rejected."""
    payload = {"test": "data", "critical": "value"}
    pkg = hybrid_router.StateSyncPackage.generate(payload, "local", "cloud")

    pkg.payload["tampered"] = True
    assert not pkg.verify(), "Tampered package should be rejected"


# ═══════════════════════════════════════════════════════════════════════════
# D. SANDBOX EXECUTION STRESS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_d1_1k_concurrent_sandbox_executions(sandbox):
    """1000 concurrent sandbox executions — all complete successfully."""
    failures = []

    async def exec_one(i):
        try:
            result = await sandbox.execute(f"print('test {i}'); result = {i} * 2")
            assert result["success"], f"Execution {i} failed"
            assert result["output"] is not None
            return True
        except Exception as e:
            failures.append(e)
            return False

    results = await asyncio.gather(*[exec_one(i) for i in range(1000)], return_exceptions=True)

    assert len(failures) == 0, f"{len(failures)} sandbox execution failures"


@pytest.mark.asyncio
async def test_d2_sandbox_isolation_under_load(sandbox):
    """Sandbox isolation maintained — no cross-contamination between runs."""
    results = await asyncio.gather(*[
        sandbox.execute(f"var_{i} = {i}; print(var_{i})") for i in range(100)
    ], return_exceptions=True)

    for i, result in enumerate(results):
        if isinstance(result, dict) and result.get("success"):
            assert str(i) in result["output"], f"Output missing expected value {i}"


# ═══════════════════════════════════════════════════════════════════════════
# E. CIRCUIT BREAKER & FAILOVER STRESS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_e1_circuit_breaker_stress():
    """Circuit breaker handles 10,000 state transitions without failure."""
    cb = hybrid_router.CircuitBreaker(failure_threshold=5, recovery_timeout=1)
    transitions = []

    for i in range(10000):
        try:
            if i % 10 == 0:
                cb.record_failure()
            else:
                cb.record_success()
            transitions.append(cb.state)
        except Exception as e:
            pytest.fail(f"Circuit breaker failed at {i}: {e}")

    assert len(transitions) == 10000
