"""
Telemetry & Experiment Simulator - Simulates realistic user/agent traffic, error spikes, and latency metrics
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from collections import deque


@dataclass
class VariantMetrics:
    variant_name: str
    success_count: int = 0
    error_count: int = 0
    total_latency_ms: float = 0.0
    latency_samples: deque[float] = field(default_factory=lambda: deque(maxlen=1000))
    conversion_rate: float = 0.0
    error_rate: float = 0.0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    p99_latency_ms: float = 0.0
    sample_count: int = 0

    def add_sample(self, success: bool, latency_ms: float) -> None:
        self.sample_count += 1
        if success:
            self.success_count += 1
        else:
            self.error_count += 1

        self.total_latency_ms += latency_ms
        self.latency_samples.append(latency_ms)

        if self.sample_count > 0:
            self.error_rate = self.error_count / self.sample_count
            self.conversion_rate = self.success_count / self.sample_count

        if len(self.latency_samples) >= 10:
            sorted_latencies = sorted(self.latency_samples)
            self.p50_latency_ms = sorted_latencies[len(sorted_latencies) // 2]
            self.p95_latency_ms = sorted_latencies[int(len(sorted_latencies) * 0.95)]
            self.p99_latency_ms = sorted_latencies[int(len(sorted_latencies) * 0.99)]


@dataclass
class SimulationConfig:
    concurrent_users: int = 100
    duration_seconds: int = 60
    error_spike_probability: float = 0.0
    latency_variance: float = 0.2
    control_success_rate: float = 0.85
    control_avg_latency_ms: float = 150.0
    variant_a_success_rate: float = 0.92
    variant_a_avg_latency_ms: float = 120.0
    variant_b_success_rate: float = 0.78
    variant_b_avg_latency_ms: float = 200.0


class TelemetrySimulator:
    def __init__(self, config: Optional[SimulationConfig] = None):
        self.config = config or SimulationConfig()
        self.variants: Dict[str, VariantMetrics] = {}
        self._running = False
        self._simulation_tasks: List[asyncio.Task] = []

    def register_variant(self, variant_name: str) -> None:
        self.variants[variant_name] = VariantMetrics(variant_name=variant_name)

    async def _simulate_user_traffic(self, variant_name: str, config: SimulationConfig) -> None:
        while self._running:
            start_time = time.perf_counter()

            if random.random() < config.error_spike_probability:
                success = False
                latency_ms = random.uniform(500, 2000)
            else:
                if variant_name == "control":
                    success = random.random() < config.control_success_rate
                    avg_latency = config.control_avg_latency_ms
                elif variant_name == "variant_a":
                    success = random.random() < config.variant_a_success_rate
                    avg_latency = config.variant_a_avg_latency_ms
                elif variant_name == "variant_b":
                    success = random.random() < config.variant_b_success_rate
                    avg_latency = config.variant_b_avg_latency_ms
                else:
                    success = True
                    avg_latency = 100.0

                latency_ms = random.gauss(avg_latency, avg_latency * config.latency_variance)
                latency_ms = max(10, latency_ms)

            self.variants[variant_name].add_sample(success, latency_ms)

            elapsed = (time.perf_counter() - start_time) * 1000
            await asyncio.sleep(max(0, random.uniform(0.1, 1.0) - elapsed / 1000))

    async def start_simulation(self) -> None:
        self._running = True
        self.register_variant("control")
        self.register_variant("variant_a")
        self.register_variant("variant_b")

        for variant in self.variants.keys():
            for _ in range(self.config.concurrent_users // 3):
                task = asyncio.create_task(self._simulate_user_traffic(variant, self.config))
                self._simulation_tasks.append(task)

    async def stop_simulation(self) -> None:
        self._running = False
        for task in self._simulation_tasks:
            task.cancel()

        await asyncio.gather(*self._simulation_tasks, return_exceptions=True)
        self._simulation_tasks.clear()

    def get_experiment_results(self) -> Dict[str, Any]:
        results = {
            "timestamp": time.time(),
            "variants": {},
            "summary": {}
        }

        for variant_name, metrics in self.variants.items():
            results["variants"][variant_name] = {
                "success_count": metrics.success_count,
                "error_count": metrics.error_count,
                "sample_count": metrics.sample_count,
                "conversion_rate": round(metrics.conversion_rate * 100, 2),
                "error_rate": round(metrics.error_rate * 100, 2),
                "p50_latency_ms": round(metrics.p50_latency_ms, 2),
                "p95_latency_ms": round(metrics.p95_latency_ms, 2),
                "p99_latency_ms": round(metrics.p99_latency_ms, 2)
            }

        winner = max(self.variants.values(), key=lambda x: x.conversion_rate - x.error_rate * 2)
        results["summary"] = {
            "winning_variant": winner.variant_name,
            "performance_gain": round(
                (winner.conversion_rate - self.variants["control"].conversion_rate) * 100,
                2
            ),
            "total_samples": sum(m.sample_count for m in self.variants.values()),
            "has_significant_results": all(m.sample_count >= 100 for m in self.variants.values())
        }

        return results

    def inject_error_spike(self, severity: float = 0.5) -> None:
        self.config.error_spike_probability = severity

    def reset_metrics(self) -> None:
        for variant in self.variants.values():
            variant.success_count = 0
            variant.error_count = 0
            variant.sample_count = 0
            variant.latency_samples.clear()
            variant.conversion_rate = 0.0
            variant.error_rate = 0.0
            variant.p50_latency_ms = 0.0
            variant.p95_latency_ms = 0.0
            variant.p99_latency_ms = 0.0
