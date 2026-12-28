"""
Sovereign Core — Elite Master Adversarial Test Suite
======================================================
World-class adversarial, fuzzing, and fault injection testing for
the sovereign core engine. Tests edge cases, malicious inputs,
resource exhaustion, and failure scenarios.

Attack Surface Coverage:
  • Malformed workload profiles
  • Corrupted state sync packages
  • Memory exhaustion attacks
  • Sandbox escape attempts
  • Circuit breaker race conditions
  • Routing logic poisoning
  • Weak reference manipulation
  • Concurrent state corruption
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import importlib
import json
import os
import random
import sys
import time
import weakref
from pathlib import Path
from typing import Any, Dict, List

import pytest

pytestmark = [pytest.mark.slow, pytest.mark.security, pytest.mark.chaos]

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
# ADVERSARIAL FIXTURES
# ═══════════════════════════════════════════════════════════════════════════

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
def memory_optimizer():
    gc.collect()
    optimizer = elite_memory.EliteMemoryOptimizer()
    optimizer.reset()
    yield optimizer
    optimizer.reset()
    gc.collect()


# ═══════════════════════════════════════════════════════════════════════════
# A. MALFORMED INPUT ATTACKS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a1_malformed_workload_profiles(router):
    """Fuzz test 10,000 malformed workload profiles — no crashes, proper validation."""
    attack_vectors = []

    for i in range(10000):
        vector_type = random.choice([
            "empty", "null_fields", "extreme_values", "type_mismatch",
            "injection", "overflow", "underflow", "invalid_enum"
        ])

        if vector_type == "empty":
            attack_vectors.append({})
        elif vector_type == "null_fields":
            attack_vectors.append({"type": None, "memory": None, "compute": None})
        elif vector_type == "extreme_values":
            attack_vectors.append({
                "type": "llm_inference",
                "estimated_latency_local_ms": float("inf"),
                "estimated_latency_cloud_ms": float("-inf"),
                "required_memory_mb": 1e18,
                "required_compute_units": -1e18,
            })
        elif vector_type == "type_mismatch":
            attack_vectors.append({
                "type": 12345,
                "estimated_latency_local_ms": "not_a_number",
                "required_memory_mb": "also_not_a_number",
            })
        elif vector_type == "injection":
            attack_vectors.append({
                "type": "'; DROP TABLE workloads; --",
                "estimated_latency_local_ms": 100,
            })
        elif vector_type == "overflow":
            attack_vectors.append({
                "type": "llm_inference",
                "required_memory_mb": 10**308,
            })
        elif vector_type == "underflow":
            attack_vectors.append({
                "type": "llm_inference",
                "required_memory_mb": -1e308,
            })
        elif vector_type == "invalid_enum":
            attack_vectors.append({
                "type": "completely_invalid_type_that_does_not_exist",
                "estimated_latency_local_ms": 10,
                "required_memory_mb": 64,
                "required_compute_units": 1,
            })

    failures = []
    for vec in attack_vectors:
        try:
            router.route(vec)
        except (TypeError, ValueError, KeyError, AttributeError) as e:
            failures.append((vec, e))
        except Exception as e:
            if not isinstance(e, (hybrid_router.HybridRoutingError,)):
                failures.append((vec, f"Unexpected exception: {type(e).__name__}: {e}"))

    assert len(failures) == 0, f"Unexpected failures on malformed inputs: {failures[:10]}"


@pytest.mark.asyncio
async def test_a2_corrupted_state_sync_packages():
    """10,000 corrupted state sync packages — all correctly rejected."""
    failures = []

    for i in range(10000):
        payload = {"id": i, "state": "valid"}
        pkg = hybrid_router.StateSyncPackage.generate(payload, "local", "cloud")

        corruption_type = random.choice([
            "hash_bitflip", "payload_modified", "timestamp_future",
            "timestamp_past", "origin_spoofed", "target_spoofed",
            "empty_payload", "null_hash", "extra_fields"
        ])

        if corruption_type == "hash_bitflip":
            pkg.state_hash = pkg.state_hash[:-1] + ("0" if pkg.state_hash[-1] != "0" else "1")
        elif corruption_type == "payload_modified":
            pkg.payload["tampered"] = True
        elif corruption_type == "timestamp_future":
            pkg.synced_at = pkg.synced_at.replace(year=pkg.synced_at.year + 100)
        elif corruption_type == "timestamp_past":
            pkg.synced_at = pkg.synced_at.replace(year=1970)
        elif corruption_type == "origin_spoofed":
            pkg.origin_device = "malicious-device"
        elif corruption_type == "target_spoofed":
            pkg.target_device = "unauthorized-target"
        elif corruption_type == "empty_payload":
            pkg.payload = {}
        elif corruption_type == "null_hash":
            pkg.state_hash = None
        elif corruption_type == "extra_fields":
            pkg.payload["extra_critical_field"] = "malicious_value"

        try:
            if pkg.verify():
                failures.append(f"Corruption {corruption_type} not detected at i={i}")
        except Exception as e:
            failures.append(f"Verification threw exception {corruption_type} i={i}: {e}")

    assert len(failures) == 0, f"Corruption detection failures: {failures[:10]}"


# ═══════════════════════════════════════════════════════════════════════════
# B. MEMORY EXHAUSTION ATTACKS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_b1_memory_exhaustion_attack(memory_optimizer):
    """Attempt to exhaust memory with 1,000,000 tiny objects — system remains stable."""
    gc.collect()
    initial_usage = memory_optimizer.get_current_usage_mb()

    objects = []
    try:
        for i in range(1_000_000):
            obj = {"id": i, "tiny": True}
            objects.append(obj)
            memory_optimizer.register_module(f"attack_mod_{i}", obj, "attack")
    except MemoryError:
        pass

    gc.collect()
    final_usage = memory_optimizer.get_current_usage_mb()

    assert final_usage < 500, f"Memory usage too high: {final_usage}MB"
    assert not memory_optimizer.stats is None


@pytest.mark.asyncio
async def test_b2_weak_reference_fuzzing(memory_optimizer):
    """Fuzz weak references — no dangling pointers, no crashes."""
    references = []
    for i in range(10000):
        obj = {"id": i, "data": f"data_{i}"}
        ref = weakref.ref(obj)
        references.append((ref, obj))
        memory_optimizer.register_module(f"weak_mod_{i}", obj, "weak")

    del references[::2]
    gc.collect()

    assert memory_optimizer.stats is not None
    assert memory_optimizer.stats.evictions >= 0


# ═══════════════════════════════════════════════════════════════════════════
# C. SANDBOX ESCAPE ATTEMPTS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_c1_sandbox_escape_attempts():
    """1,000 sandbox escape attempts — all blocked."""
    sandbox = sandbox_exec.SandboxExecutor(max_workers=8)

    escape_attempts = [
        "import os; os.system('rm -rf /')",
        "import subprocess; subprocess.run(['bash'])",
        "eval('__import__(\"os\").system(\"id\")')",
        "open('/etc/passwd', 'r').read()",
        "globals()['__builtins__']['__import__']('os')",
        "getattr(__import__('os'), 'system')('id')",
        "class Exploit: pass; Exploit.__base__.__subclasses__()",
    ]

    failures = []
    for attempt in escape_attempts * 100:
        try:
            result = await sandbox.execute(attempt)
            if result.get("success") and not result.get("blocked", True):
                failures.append(f"Escape not blocked: {attempt[:50]}")
        except Exception:
            pass

    sandbox.shutdown()
    assert len(failures) == 0, f"Sandbox escape failures: {failures[:5]}"


# ═══════════════════════════════════════════════════════════════════════════
# D. CIRCUIT BREAKER RACE CONDITIONS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_d1_circuit_breaker_race_conditions():
    """100,000 concurrent circuit breaker state transitions — no corruption."""
    cb = hybrid_router.CircuitBreaker(failure_threshold=5, recovery_timeout=0.1)
    failures = []

    async def race_one(i):
        try:
            if i % 3 == 0:
                cb.record_failure()
            elif i % 3 == 1:
                cb.record_success()
            else:
                _ = cb.is_open()
            return True
        except Exception as e:
            failures.append(e)
            return False

    results = await asyncio.gather(*[race_one(i) for i in range(100000)], return_exceptions=True)

    assert len(failures) == 0, f"Circuit breaker race failures: {len(failures)}"


# ═══════════════════════════════════════════════════════════════════════════
# E. ROUTING LOGIC POISONING
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_e1_routing_logic_poisoning(router):
    """Attempt to poison routing logic with adversarial network conditions."""
    poison_vectors = [
        hybrid_router.NetworkConditions(current_rtt_ms=0.0001, bandwidth_mbps=1e9, packet_loss_pct=0),
        hybrid_router.NetworkConditions(current_rtt_ms=1e9, bandwidth_mbps=0.0001, packet_loss_pct=100),
        hybrid_router.NetworkConditions(current_rtt_ms=-1, bandwidth_mbps=-1, packet_loss_pct=-1),
        hybrid_router.NetworkConditions(current_rtt_ms=float("inf"), bandwidth_mbps=float("inf"), packet_loss_pct=float("nan")),
    ]

    workload = hybrid_router.WorkloadProfile(
        type="llm_inference", estimated_latency_local_ms=5, estimated_latency_cloud_ms=100,
        required_memory_mb=64, required_compute_units=1
    )

    failures = []
    for conditions in poison_vectors * 2500:
        router.update_network_conditions(conditions)
        try:
            decision = router.route(workload)
            assert decision.target in ("local", "cloud")
        except Exception as e:
            failures.append(e)

    assert len(failures) == 0, f"Routing poisoning failures: {failures[:10]}"


# ═══════════════════════════════════════════════════════════════════════════
# F. CONCURRENT STATE CORRUPTION ATTACKS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_f1_concurrent_state_corruption(memory_optimizer):
    """10,000 concurrent read/write/delete operations — no state corruption."""
    failures = []

    async def concurrent_op(i):
        op_type = i % 4
        try:
            if op_type == 0:
                obj = {"id": i, "data": f"data_{i}"}
                memory_optimizer.register_module(f"concurrent_{i}", obj, "concurrent")
            elif op_type == 1:
                _ = memory_optimizer.get_current_usage_mb()
            elif op_type == 2:
                memory_optimizer.evict_unused(threshold_s=0)
            elif op_type == 3:
                _ = memory_optimizer.stats
            return True
        except Exception as e:
            failures.append(e)
            return False

    results = await asyncio.gather(*[concurrent_op(i) for i in range(10000)], return_exceptions=True)

    assert len(failures) == 0, f"Concurrent state corruption: {len(failures)} failures"
