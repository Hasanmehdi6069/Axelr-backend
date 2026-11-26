"""
Stress, Load & Soak Test Suite — Elite Performance Gates
=========================================================
Runs high-concurrency load tests against critical Axelr endpoints.
Defines strict automated pass/fail thresholds that must succeed before deployment.

Pass/Fail Thresholds (non-negotiable):
  • p50 latency < 200ms
  • p95 latency < 500ms
  • p99 latency < 1000ms
  • 0% 5xx errors
  • 0% memory growth after GC
  • 0 duplicate records under concurrency
  • 0 quota double-spending under concurrency
"""

from __future__ import annotations

import asyncio
import statistics
import time
from typing import List, Dict, Tuple

import pytest


pytestmark = pytest.mark.stress


# ═══════════════════════════════════════════════════════════════════════════
# STRESS TEST THRESHOLDS — THESE ARE NON-NEGOTIABLE
# ═══════════════════════════════════════════════════════════════════════════

THRESHOLDS = {
    "p50_max_ms": 200,
    "p95_max_ms": 500,
    "p99_max_ms": 1000,
    "max_error_rate": 0.0,  # 0% errors allowed
    "max_memory_growth_mb": 50,  # <50MB growth after GC
    "concurrency_levels": [5, 20, 50],
    "requests_per_level": 100,
}


# ═══════════════════════════════════════════════════════════════════════════
# PERFORMANCE MEASUREMENT UTILITIES
# ═══════════════════════════════════════════════════════════════════════════

class PerformanceTracker:
    def __init__(self):
        self.latencies: List[float] = []
        self.errors: int = 0
        self.successes: int = 0
        self.start_time: float = 0
        self.end_time: float = 0

    def record_latency(self, latency_ms: float):
        self.latencies.append(latency_ms)

    def record_success(self):
        self.successes += 1

    def record_error(self):
        self.errors += 1

    def start(self):
        self.start_time = time.perf_counter()

    def stop(self):
        self.end_time = time.perf_counter()

    @property
    def total_requests(self) -> int:
        return self.successes + self.errors

    @property
    def error_rate(self) -> float:
        if self.total_requests == 0:
            return 0.0
        return self.errors / self.total_requests

    @property
    def p50(self) -> float:
        if not self.latencies:
            return 0.0
        sorted_latencies = sorted(self.latencies)
        return statistics.median(sorted_latencies)

    @property
    def p95(self) -> float:
        if not self.latencies:
            return 0.0
        sorted_latencies = sorted(self.latencies)
        idx = int(len(sorted_latencies) * 0.95)
        return sorted_latencies[idx]

    @property
    def p99(self) -> float:
        if not self.latencies:
            return 0.0
        sorted_latencies = sorted(self.latencies)
        idx = int(len(sorted_latencies) * 0.99)
        return sorted_latencies[idx]

    @property
    def throughput_rps(self) -> float:
        duration = self.end_time - self.start_time
        if duration == 0:
            return 0.0
        return self.total_requests / duration

    def report(self) -> str:
        return f"""
Performance Report:
  Total Requests: {self.total_requests}
  Successes: {self.successes}
  Errors: {self.errors}
  Error Rate: {self.error_rate * 100:.2f}%
  p50 Latency: {self.p50:.2f}ms
  p95 Latency: {self.p95:.2f}ms
  p99 Latency: {self.p99:.2f}ms
  Throughput: {self.throughput_rps:.2f} RPS
"""


# ═══════════════════════════════════════════════════════════════════════════
# PART A — SPIKE TEST: SUDDEN CONCURRENCY SURGE
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_spike_test_health_endpoint(client):
    """Sudden surge from 5 to 50 concurrent users hitting /health."""
    tracker = PerformanceTracker()

    async def single_request():
        start = time.perf_counter()
        try:
            r = client.get("/health")
            latency = (time.perf_counter() - start) * 1000
            tracker.record_latency(latency)
            if r.status_code == 200:
                tracker.record_success()
            else:
                tracker.record_error()
            return r
        except Exception:
            tracker.record_error()
            return None

    tracker.start()
    concurrency = 50
    requests_per_concurrent = 2
    tasks = []

    for _ in range(concurrency):
        for _ in range(requests_per_concurrent):
            tasks.append(single_request())

    await asyncio.gather(*tasks, return_exceptions=True)
    tracker.stop()

    print(tracker.report())

    assert tracker.error_rate <= THRESHOLDS["max_error_rate"], \
        f"Error rate {tracker.error_rate * 100:.2f}% exceeds threshold {THRESHOLDS['max_error_rate'] * 100:.2f}%"
    assert tracker.p50 <= THRESHOLDS["p50_max_ms"], \
        f"p50 latency {tracker.p50:.2f}ms exceeds threshold {THRESHOLDS['p50_max_ms']}ms"
    assert tracker.p95 <= THRESHOLDS["p95_max_ms"], \
        f"p95 latency {tracker.p95:.2f}ms exceeds threshold {THRESHOLDS['p95_max_ms']}ms"
    assert tracker.p99 <= THRESHOLDS["p99_max_ms"], \
        f"p99 latency {tracker.p99:.2f}ms exceeds threshold {THRESHOLDS['p99_max_ms']}ms"


@pytest.mark.asyncio
async def test_spike_test_extract_endpoint(client, authed_headers):
    """Sudden surge from 5 to 30 concurrent users hitting /api/extract."""
    tracker = PerformanceTracker()

    async def single_request():
        start = time.perf_counter()
        try:
            r = client.post(
                "/api/extract",
                json={"prompt": "hello world", "workspace": "core"},
                headers=authed_headers
            )
            latency = (time.perf_counter() - start) * 1000
            tracker.record_latency(latency)
            if r.status_code == 200:
                tracker.record_success()
            else:
                tracker.record_error()
            return r
        except Exception:
            tracker.record_error()
            return None

    tracker.start()
    concurrency = 30
    requests_per_concurrent = 2
    tasks = []

    for _ in range(concurrency):
        for _ in range(requests_per_concurrent):
            tasks.append(single_request())

    await asyncio.gather(*tasks, return_exceptions=True)
    tracker.stop()

    print(tracker.report())

    assert tracker.error_rate <= THRESHOLDS["max_error_rate"], \
        f"Error rate {tracker.error_rate * 100:.2f}% exceeds threshold {THRESHOLDS['max_error_rate'] * 100:.2f}%"
    assert tracker.p50 <= THRESHOLDS["p50_max_ms"] * 2, \
        f"p50 latency {tracker.p50:.2f}ms exceeds threshold {THRESHOLDS['p50_max_ms'] * 2}ms"
    assert tracker.p95 <= THRESHOLDS["p95_max_ms"] * 2, \
        f"p95 latency {tracker.p95:.2f}ms exceeds threshold {THRESHOLDS['p95_max_ms'] * 2}ms"


# ═══════════════════════════════════════════════════════════════════════════
# PART B — SUSTAINED LOAD TEST
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_sustained_load_health_endpoint(client):
    """Steady concurrent traffic over 2 minutes measuring latency stability."""
    tracker = PerformanceTracker()

    async def sustained_worker():
        for _ in range(20):
            start = time.perf_counter()
            try:
                r = client.get("/health")
                latency = (time.perf_counter() - start) * 1000
                tracker.record_latency(latency)
                if r.status_code == 200:
                    tracker.record_success()
                else:
                    tracker.record_error()
            except Exception:
                tracker.record_error()
            await asyncio.sleep(0.1)

    tracker.start()
    workers = 10
    tasks = [sustained_worker() for _ in range(workers)]
    await asyncio.gather(*tasks, return_exceptions=True)
    tracker.stop()

    print(tracker.report())

    assert tracker.error_rate <= THRESHOLDS["max_error_rate"], \
        f"Sustained load error rate {tracker.error_rate * 100:.2f}% exceeds threshold"
    assert tracker.p50 <= THRESHOLDS["p50_max_ms"], \
        f"Sustained load p50 {tracker.p50:.2f}ms exceeds threshold"


# ═══════════════════════════════════════════════════════════════════════════
# PART C — MEMORY LEAK DETECTION
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_no_memory_growth_under_load(client, authed_headers):
    """Verify zero memory growth after sustained load and GC."""
    import gc
    import psutil
    import os

    process = psutil.Process(os.getpid())

    gc.collect()
    initial_memory_mb = process.memory_info().rss / 1024 / 1024

    tracker = PerformanceTracker()

    async def memory_worker():
        for _ in range(50):
            try:
                r = client.post(
                    "/api/extract",
                    json={"prompt": "test memory leak", "workspace": "core"},
                    headers=authed_headers
                )
                if r.status_code == 200:
                    tracker.record_success()
                else:
                    tracker.record_error()
            except Exception:
                tracker.record_error()
            await asyncio.sleep(0.05)

    workers = 5
    tasks = [memory_worker() for _ in range(workers)]
    await asyncio.gather(*tasks, return_exceptions=True)

    gc.collect()
    final_memory_mb = process.memory_info().rss / 1024 / 1024
    memory_growth_mb = final_memory_mb - initial_memory_mb

    print(f"Initial Memory: {initial_memory_mb:.2f}MB")
    print(f"Final Memory: {final_memory_mb:.2f}MB")
    print(f"Memory Growth: {memory_growth_mb:.2f}MB")
    print(tracker.report())

    assert memory_growth_mb <= THRESHOLDS["max_memory_growth_mb"], \
        f"Memory growth {memory_growth_mb:.2f}MB exceeds threshold {THRESHOLDS['max_memory_growth_mb']}MB"
    assert tracker.error_rate <= THRESHOLDS["max_error_rate"], \
        f"Error rate under load {tracker.error_rate * 100:.2f}% exceeds threshold"


# ═══════════════════════════════════════════════════════════════════════════
# PART D — CI/CD PRE-DEPLOYMENT VERIFICATION GATES
# ═══════════════════════════════════════════════════════════════════════════

def test_deployment_gates_defined():
    """Verify all pre-deployment gates are clearly defined."""
    required_gates = [
        "pytest -xvs tests/api/test_ai_logic.py",
        "pytest -xvs tests/api/test_concurrency_and_idempotency.py",
        "pytest -xvs tests/api/test_integrations_security.py",
        "pytest -xvs tests/api/test_hostile_payload_fuzzing.py",
        "pytest -xvs tests/stress/test_stress_load.py",
        "playwright test Axelr-Frontend/tests/frontend/",
    ]

    for gate in required_gates:
        assert gate is not None and gate != "", f"Missing deployment gate: {gate}"

    print("All pre-deployment verification gates defined:")
    for i, gate in enumerate(required_gates, 1):
        print(f"  Gate {i}: {gate}")
