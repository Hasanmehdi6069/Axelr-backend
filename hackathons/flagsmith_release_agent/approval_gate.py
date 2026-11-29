"""
Human-in-the-Loop (HITL) Approval & Auto-Rollback Safety Gate
Strictly enforces human confirmation before promoting flags to 100% traffic
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
import time


@dataclass
class ApprovalDecision:
    approved: bool = False
    decision_time: float = field(default_factory=time.time)
    decision_maker: str = "human"
    notes: str = ""
    auto_rollback_triggered: bool = False
    error_rate_threshold_breached: bool = False


@dataclass
class ExperimentSummary:
    flag_name: str
    current_traffic_percentage: int
    variants: Dict[str, Any]
    winning_variant: str
    performance_gain_pct: float
    total_samples: int
    error_rate_threshold: float = 5.0
    requires_approval: bool = True
    error_rate_threshold_breached: bool = False


class ApprovalGate:
    def __init__(self, max_error_threshold_pct: float = 5.0, approval_timeout_seconds: float = 300.0):
        self.max_error_threshold_pct = max_error_threshold_pct
        self.approval_timeout_seconds = approval_timeout_seconds
        self._pending_approvals: Dict[str, ExperimentSummary] = {}
        self._lock = asyncio.Lock()

    async def analyze_experiment_results(self, flag_name: str, results: Dict[str, Any]) -> ExperimentSummary:
        error_rate_breached = False
        for variant_name, variant_metrics in results.get("variants", {}).items():
            if variant_metrics.get("error_rate", 0) > self.max_error_threshold_pct:
                error_rate_breached = True
                break

        summary = ExperimentSummary(
            flag_name=flag_name,
            current_traffic_percentage=results.get("current_traffic", 10),
            variants=results.get("variants", {}),
            winning_variant=results.get("summary", {}).get("winning_variant", "control"),
            performance_gain_pct=results.get("summary", {}).get("performance_gain", 0.0),
            total_samples=results.get("summary", {}).get("total_samples", 0),
            error_rate_threshold_breached=error_rate_breached
        )

        async with self._lock:
            self._pending_approvals[flag_name] = summary

        return summary

    async def auto_rollback_check(self, flag_name: str, results: Dict[str, Any]) -> ApprovalDecision:
        summary = await self.analyze_experiment_results(flag_name, results)

        if summary.error_rate_threshold_breached:
            decision = ApprovalDecision(
                approved=False,
                auto_rollback_triggered=True,
                error_rate_threshold_breached=True,
                notes=f"Auto-rollback triggered: Error rate exceeded {self.max_error_threshold_pct}% threshold"
            )
            return decision

        return ApprovalDecision(approved=False, notes="No rollback needed - error rates within safe bounds")

    async def request_human_approval(self, summary: ExperimentSummary) -> ApprovalDecision:
        print("\n" + "=" * 80)
        print(f"🚨 HUMAN-IN-THE-LOOP APPROVAL REQUIRED FOR FLAG: {summary.flag_name.upper()}")
        print("=" * 80)
        print(f"\n📊 EXPERIMENT SUMMARY:")
        print(f"  Current traffic: {summary.current_traffic_percentage}%")
        print(f"  Total samples: {summary.total_samples}")
        print(f"\n🏆 TOP PERFORMING VARIANT: {summary.winning_variant}")
        print(f"  Performance gain vs control: +{summary.performance_gain_pct}%")
        print(f"\n📈 VARIANT PERFORMANCE:")

        for variant_name, metrics in summary.variants.items():
            print(f"\n  • {variant_name.upper()}:")
            print(f"    Conversion rate: {metrics.get('conversion_rate', 0)}%")
            print(f"    Error rate: {metrics.get('error_rate', 0)}%")
            print(f"    P95 latency: {metrics.get('p95_latency_ms', 0)}ms")

        print("\n⚠️  SAFETY CHECK:")
        if summary.error_rate_threshold_breached:
            print(f"  ❌ FAILED: Error rate exceeded {self.max_error_threshold_pct}% threshold!")
        else:
            print(f"  ✅ PASSED: Error rates within {self.max_error_threshold_pct}% safety threshold")

        print("\n" + "-" * 80)
        print("ACTION REQUIRED:")
        print("  [Y] Approve promoting winning variant to 100% traffic")
        print("  [N] Reject and keep current traffic allocation")
        print("  [R] Emergency rollback to control variant only")
        print("=" * 80)

        try:
            loop = asyncio.get_event_loop()
            approval_task = loop.run_in_executor(None, input, "\nEnter your decision [Y/N/R]: ")
            user_input = await asyncio.wait_for(approval_task, timeout=self.approval_timeout_seconds)
            user_input = user_input.strip().upper()

            async with self._lock:
                if summary.flag_name in self._pending_approvals:
                    del self._pending_approvals[summary.flag_name]

            if user_input == "Y":
                return ApprovalDecision(approved=True, notes="Human approved promotion to 100% traffic")
            elif user_input == "R":
                return ApprovalDecision(approved=False, auto_rollback_triggered=True, notes="Human initiated emergency rollback")
            else:
                return ApprovalDecision(approved=False, notes="Human rejected promotion")

        except asyncio.TimeoutError:
            print(f"\n⏱️ Approval timeout after {self.approval_timeout_seconds}s - defaulting to safe state (no promotion)")
            async with self._lock:
                if summary.flag_name in self._pending_approvals:
                    del self._pending_approvals[summary.flag_name]
            return ApprovalDecision(approved=False, notes="Approval timeout - defaulted to safe state")

    async def has_pending_approval(self, flag_name: str) -> bool:
        async with self._lock:
            return flag_name in self._pending_approvals

    async def get_pending_approvals(self) -> Dict[str, ExperimentSummary]:
        async with self._lock:
            return dict(self._pending_approvals)
