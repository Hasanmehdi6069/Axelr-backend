// stress_test_config.js - Formalized stress testing requirements
// This file defines the pass/fail thresholds for all stress and load tests

module.exports = {
  // Spike Test: Sudden surge from 5 to 100+ concurrent virtual users
  spikeTest: {
    vus: 100,
    duration: '30s',
    passCriteria: {
      p50_latency_ms: 500,
      p95_latency_ms: 1000,
      p99_latency_ms: 2000,
      error_rate_percent: 0.1,
      non_2xx_responses: 0
    }
  },
  
  // Sustained Load Test: Steady concurrent traffic over 2-5 minutes
  sustainedLoadTest: {
    vus: 50,
    duration: '5m',
    passCriteria: {
      p50_latency_ms: 300,
      p95_latency_ms: 600,
      p99_latency_ms: 1200,
      error_rate_percent: 0.05,
      memory_growth_mb: 50,
      non_2xx_responses: 0
    }
  },
  
  // Soak Test: Extended run time to detect memory leaks
  soakTest: {
    vus: 20,
    duration: '30m',
    passCriteria: {
      p50_latency_ms: 400,
      p95_latency_ms: 800,
      p99_latency_ms: 1600,
      error_rate_percent: 0.01,
      memory_growth_mb: 100,
      non_2xx_responses: 0
    }
  },
  
  // Critical Endpoints to Test
  criticalEndpoints: [
    {
      path: '/api/extract',
      method: 'POST',
      weight: 10
    },
    {
      path: '/api/extract_stream',
      method: 'POST',
      weight: 15
    },
    {
      path: '/api/history',
      method: 'GET',
      weight: 5
    },
    {
      path: '/api/suggestions',
      method: 'GET',
      weight: 3
    },
    {
      path: '/api/user/profile',
      method: 'GET',
      weight: 2
    }
  ],
  
  // CI/CD Integration Requirements
  ciCdRequirements: {
    mandatoryTests: [
      'pytest tests/ -v --tb=short',
      'npx playwright test'
    ],
    optionalStressTests: [
      'k6 run stress/spike_test.js',
      'k6 run stress/load_test.js'
    ],
    passThresholds: {
      test_pass_rate_percent: 100,
      coverage_percent: 85,
      lint_errors: 0,
      type_errors: 0
    }
  }
};