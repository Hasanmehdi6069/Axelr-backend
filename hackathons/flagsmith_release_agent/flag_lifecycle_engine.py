"""
Flag Lifecycle Engine - Autonomous code-wrapping and flag management
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import sys
import os
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from flagsmith_client import FlagsmithClient, FeatureFlag
from telemetry_simulator import TelemetrySimulator, SimulationConfig
from approval_gate import ApprovalGate, ExperimentSummary, ApprovalDecision


@dataclass
class FlagLifecycleState:
    flag_name: str
    status: str = "initializing"
    traffic_percentage: int = 10
    created_at: float = field(default_factory=time.time)
    last_updated_at: float = field(default_factory=time.time)
    experiment_started_at: Optional[float] = None
    promotion_approved: bool = False
    rollback_triggered: bool = False
    performance_metrics: Dict[str, Any] = field(default_factory=dict)


class FlagLifecycleEngine:
    def __init__(self, flagsmith_client: Optional[FlagsmithClient] = None):
        self.flagsmith = flagsmith_client or FlagsmithClient()
        self.simulator = TelemetrySimulator()
        self.approval_gate = ApprovalGate()
        self.flag_states: Dict[str, FlagLifecycleState] = {}
        self._running = False
        self._monitor_task: Optional[asyncio.Task] = None

    async def create_experiment_flag(
        self,
        flag_name: str,
        description: str = "",
        initial_traffic: int = 10
    ) -> FlagLifecycleState:
        async with self.flagsmith:
            flag = await self.flagsmith.create_flag(
                name=flag_name,
                type="multivariate",
                default_value="control",
                description=description,
                multivariate_options=[
                    {"value": "control", "percentage": 34},
                    {"value": "variant_a", "percentage": 33},
                    {"value": "variant_b", "percentage": 33}
                ]
            )

        state = FlagLifecycleState(
            flag_name=flag_name,
            status="created",
            traffic_percentage=initial_traffic
        )
        self.flag_states[flag_name] = state
        return state

    async def start_experiment(self, flag_name: str, duration_seconds: int = 60) -> None:
        if flag_name not in self.flag_states:
            raise ValueError(f"Flag {flag_name} not found in lifecycle state")

        state = self.flag_states[flag_name]
        state.status = "experiment_running"
        state.experiment_started_at = time.time()
        state.last_updated_at = time.time()

        await self.simulator.start_simulation()

        await asyncio.sleep(duration_seconds)

        results = self.simulator.get_experiment_results()
        state.performance_metrics = results
        state.status = "experiment_completed"
        state.last_updated_at = time.time()

        await self._evaluate_experiment_results(flag_name, results)

    async def _evaluate_experiment_results(self, flag_name: str, results: Dict[str, Any]) -> None:
        state = self.flag_states[flag_name]

        auto_rollback_decision = await self.approval_gate.auto_rollback_check(flag_name, results)
        if auto_rollback_decision.auto_rollback_triggered:
            state.rollback_triggered = True
            state.status = "rollback_triggered"
            await self._execute_rollback(flag_name)
            return

        summary = await self.approval_gate.analyze_experiment_results(flag_name, results)
        human_decision = await self.approval_gate.request_human_approval(summary)

        if human_decision.approved:
            state.promotion_approved = True
            state.status = "promotion_approved"
            await self._promote_flag(flag_name)
        elif human_decision.auto_rollback_triggered:
            state.rollback_triggered = True
            state.status = "rollback_triggered"
            await self._execute_rollback(flag_name)
        else:
            state.status = "experiment_rejected"

        state.last_updated_at = time.time()
        await self.simulator.stop_simulation()

    async def _promote_flag(self, flag_name: str) -> None:
        async with self.flagsmith:
            await self.flagsmith.set_traffic_allocation(flag_name, 100)

        state = self.flag_states[flag_name]
        state.traffic_percentage = 100
        state.status = "fully_rolled_out"
        state.last_updated_at = time.time()

    async def _execute_rollback(self, flag_name: str) -> None:
        async with self.flagsmith:
            await self.flagsmith.set_traffic_allocation(flag_name, 0)

        state = self.flag_states[flag_name]
        state.traffic_percentage = 0
        state.status = "rolled_back"
        state.last_updated_at = time.time()

    async def inject_error_spike(self, severity: float = 0.5) -> None:
        self.simulator.inject_error_spike(severity)

    def get_flag_state(self, flag_name: str) -> Optional[FlagLifecycleState]:
        return self.flag_states.get(flag_name)

    def get_all_flag_states(self) -> List[FlagLifecycleState]:
        return list(self.flag_states.values())
