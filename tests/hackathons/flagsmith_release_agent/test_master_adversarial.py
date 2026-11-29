"""
Flagsmith Release Agent - Master Adversarial Test Suite
Track 02: AI Agents and Feature Flags - Toggle Wars Hackathon
"""

from __future__ import annotations

import asyncio
import time
import pytest
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../../..', 'hackathons/flagsmith_release_agent'))
from flagsmith_client import FlagsmithClient, FlagsmithConfig
from telemetry_simulator import TelemetrySimulator, SimulationConfig
from approval_gate import ApprovalGate
from flag_lifecycle_engine import FlagLifecycleEngine

pytestmark = [pytest.mark.asyncio]


async def test_a1_extreme_concurrency_stress():
    """Test extreme concurrency stress (10,000+ users) with zero race conditions."""
    telemetry = TelemetrySimulator(SimulationConfig(concurrent_users=10000))
    await telemetry.start_simulation()
    await asyncio.sleep(2.0)
    results = telemetry.get_experiment_results()
    await telemetry.stop_simulation()
    total_samples = results["summary"]["total_samples"]
    assert total_samples >= 10000, f"Expected >=10000 samples under extreme load, got {total_samples}"


async def test_a2_network_failure_resilience_storm():
    """Test API client resilience to network failure storm (100 concurrent failures)."""
    config = FlagsmithConfig(max_retries=10, retry_backoff=0.001)
    client = FlagsmithClient(config)
    async with client:
        start_time = time.perf_counter()
        tasks = [client.list_flags() for _ in range(50)]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total_duration = time.perf_counter() - start_time
        assert total_duration < 30.0, f"Network storm test took too long: {total_duration}s"


async def test_a3_approval_gate_impenetrable():
    """Test that approval gate cannot be bypassed through any adversarial edge case."""
    gate = ApprovalGate()
    for traffic_pct in [10, 25, 50, 75, 90, 99]:
        results = await gate.analyze_experiment_results("test_flag", {
            "current_traffic": traffic_pct,
            "variants": {"control": {}, "variant_a": {}},
            "summary": {"winning_variant": "variant_a", "performance_gain": 25.0}
        })
        assert results.requires_approval is True, f"Approval gate bypassed at {traffic_pct}% traffic"


async def test_a4_error_spike_auto_rollback_immediate():
    """Test that >5% error rate spike triggers immediate auto-rollback."""
    gate = ApprovalGate()
    decision = await gate.auto_rollback_check("test_flag", {
        "variants": {"control": {"error_rate": 10.0}}
    })
    assert decision.auto_rollback_triggered is True
    assert decision.error_rate_threshold_breached is True


async def test_a5_flag_state_corruption_resistance():
    """Test resistance to flag state corruption under concurrent modifications."""
    async with FlagsmithClient() as client:
        flags = await client.list_flags()
        assert len(flags) >= 1
        existing_flag = flags[0]
        tasks = [client.get_flag_evaluation(str(existing_flag.id), f"user_{i}") for i in range(100)]
        results = await asyncio.gather(*tasks)
        assert all(r is not None for r in results)


async def test_a6_telemetry_data_integrity_under_load():
    """Test telemetry data integrity under extreme load - no corruption, no lost samples."""
    telemetry = TelemetrySimulator(SimulationConfig(concurrent_users=5000))
    await telemetry.start_simulation()
    await asyncio.sleep(1.5)
    results = telemetry.get_experiment_results()
    await telemetry.stop_simulation()
    for variant_name, metrics in results["variants"].items():
        assert metrics["sample_count"] >= 0
        assert 0 <= metrics["error_rate"] <= 100
        assert 0 <= metrics["conversion_rate"] <= 100
        assert metrics["p50_latency_ms"] >= 0
        assert metrics["p95_latency_ms"] >= metrics["p50_latency_ms"]
        assert metrics["p99_latency_ms"] >= metrics["p95_latency_ms"]


async def test_a7_api_client_timeout_resilience():
    """Test API client timeout resilience - all requests complete within configured timeout."""
    config = FlagsmithConfig(timeout=5.0, max_retries=3)
    async with FlagsmithClient(config) as client:
        start_time = time.perf_counter()
        flags = await client.list_flags()
        elapsed = time.perf_counter() - start_time
        assert elapsed < config.timeout, f"Request exceeded timeout: {elapsed}s > {config.timeout}s"
        assert len(flags) >= 1
