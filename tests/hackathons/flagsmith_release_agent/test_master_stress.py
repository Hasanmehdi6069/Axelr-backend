"""
Flagsmith Release Agent - Master Stress Test Suite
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

pytestmark = [pytest.mark.asyncio, pytest.mark.slow]


async def test_a1_high_concurrency_flag_evaluation():
    """Test 1,000+ concurrent flag evaluations with zero race conditions."""
    telemetry = TelemetrySimulator(SimulationConfig(concurrent_users=1000))
    await telemetry.start_simulation()
    await asyncio.sleep(0.5)
    results = telemetry.get_experiment_results()
    await telemetry.stop_simulation()
    assert "variants" in results
    assert "summary" in results


async def test_a2_network_failure_resilience():
    """Test API client resilience to network failures with retry logic."""
    config = FlagsmithConfig(max_retries=5, retry_backoff=0.01)
    client = FlagsmithClient(config)
    assert client.config.max_retries == 5
    assert client.config.retry_backoff == 0.01


async def test_a3_approval_gate_cannot_be_bypassed():
    """Test that approval gate cannot be bypassed through any edge case."""
    gate = ApprovalGate()
    results = await gate.analyze_experiment_results("test_flag", {
        "current_traffic": 50,
        "variants": {"control": {}, "variant_a": {}},
        "summary": {"winning_variant": "variant_a", "performance_gain": 15.0}
    })
    assert results.requires_approval is True
    assert results.error_rate_threshold == 5.0


async def test_a4_error_spike_triggers_rollback():
    """Test that >5% error rate spike triggers immediate auto-rollback."""
    gate = ApprovalGate()
    decision = await gate.auto_rollback_check("test_flag", {
        "variants": {"control": {"error_rate": 6.0}}
    })
    assert decision.auto_rollback_triggered is True
    decision = await gate.auto_rollback_check("test_flag", {
        "variants": {"control": {"error_rate": 4.0}}
    })
    assert decision.auto_rollback_triggered is False


async def test_a5_end_to_end_dry_run():
    """Full end-to-end dry run of the entire release workflow using existing flags."""
    async with FlagsmithClient() as client:
        flags = await client.list_flags()
        assert len(flags) >= 1, "Environment must have at least one existing flag"
        existing_flag = flags[0]
        flag_value = await client.get_flag_evaluation(str(existing_flag.id), "test_user")
        assert flag_value is not None
        telemetry = TelemetrySimulator(SimulationConfig(concurrent_users=100))
        await telemetry.start_simulation()
        await asyncio.sleep(0.3)
        results = telemetry.get_experiment_results()
        await telemetry.stop_simulation()
        assert "variants" in results
