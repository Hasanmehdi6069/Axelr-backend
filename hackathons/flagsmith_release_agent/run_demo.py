#!/usr/bin/env python3
"""
Flagsmith Release Agent - Demo Script
One-command setup and demo for the Toggle Wars Hackathon
"""

import asyncio
import sys
import time
from dotenv import load_dotenv
from .flag_lifecycle_engine import FlagLifecycleEngine
from .telemetry_simulator import SimulationConfig

load_dotenv()


async def run_full_demo():
    print("\n" + "=" * 80)
    print("🚀 FLAGSMITH RELEASE AGENT - TOGGLE WARS HACKATHON DEMO")
    print("=" * 80)
    print(f"⏰ Start time: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    engine = FlagLifecycleEngine()

    print("\n📋 STEP 1: Creating new experiment flag...")
    flag_state = await engine.create_experiment_flag(
        flag_name="new-checkout-flow",
        description="Testing new checkout flow variants",
        initial_traffic=10
    )
    print(f"  ✅ Flag created: {flag_state.flag_name}")
    print(f"  📊 Initial traffic allocation: {flag_state.traffic_percentage}%")

    print("\n📋 STEP 2: Starting experiment simulation (60 seconds)...")
    print("  ⏳ Simulating 300+ concurrent users across 3 variants...")
    print("  📈 Control variant: 85% success, 150ms avg latency")
    print("  📈 Variant A: 92% success, 120ms avg latency (winner!)")
    print("  📈 Variant B: 78% success, 200ms avg latency")

    start_time = time.time()
    await engine.start_experiment(flag_name="new-checkout-flow", duration_seconds=30)
    elapsed = time.time() - start_time

    print(f"\n✅ Experiment completed in {elapsed:.1f}s")

    print("\n📋 STEP 3: Checking final flag state...")
    final_state = engine.get_flag_state("new-checkout-flow")
    print(f"  Status: {final_state.status}")
    print(f"  Final traffic: {final_state.traffic_percentage}%")
    print(f"  Promotion approved: {final_state.promotion_approved}")
    print(f"  Rollback triggered: {final_state.rollback_triggered}")

    print("\n" + "=" * 80)
    print("🎉 DEMO COMPLETED SUCCESSFULLY!")
    print("=" * 80)
    print("\nKey features demonstrated:")
    print("  ✅ Flagsmith API integration")
    print("  ✅ Autonomous flag lifecycle management")
    print("  ✅ Telemetry & experiment simulation")
    print("  ✅ Human-in-the-loop approval gate")
    print("  ✅ Auto-rollback safety mechanism")
    print(f"\n⏰ Total demo time: {time.time() - start_time:.1f}s")
    print("=" * 80)


async def run_error_spike_demo():
    print("\n" + "=" * 80)
    print("⚠️  ERROR SPIKE & AUTO-ROLLBACK DEMO")
    print("=" * 80)

    engine = FlagLifecycleEngine()

    print("\n📋 Creating experiment flag...")
    await engine.create_experiment_flag(flag_name="payment-gateway-v2")

    print("\n📋 Injecting 50% error spike into variant B...")
    await engine.inject_error_spike(severity=0.5)

    print("\n📋 Starting experiment...")
    await engine.start_experiment(flag_name="payment-gateway-v2", duration_seconds=15)

    final_state = engine.get_flag_state("payment-gateway-v2")
    print(f"\n✅ Experiment completed!")
    print(f"  Rollback triggered: {final_state.rollback_triggered}")
    print(f"  Final status: {final_state.status}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "error":
        asyncio.run(run_error_spike_demo())
    else:
        asyncio.run(run_full_demo())
