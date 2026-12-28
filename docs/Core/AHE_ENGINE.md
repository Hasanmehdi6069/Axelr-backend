# Anti-Hallucination Engine

**Version**: v4.0 | **Last Updated**: 2026

---

## Overview

The Anti-Hallucination Engine implements a multi-agent verification system. It requires independent verification from multiple agents before a response is returned.

Features:
- Multi-agent review
- Bounding box system
- Invariant checks
- Consensus system
- Tiered budgets

---

## Verification Pipeline

```
LLM Response → Bounding → Multi-Agent Review → Invariant Checks → Consensus → Final Response
```

### Verification Agents

| Agent | Type |
|-------|------|
| Factual Agent | Fact-checking against knowledge base |
| Logical Agent | Logical consistency validation |
| Mathematical Agent | Arithmetic verification |
| Context Agent | Context alignment |

### Consensus Requirements

| Tier | Required Agreement |
|------|-------------------|
| Free | ≥ 2/4 agents |
| Pro | ≥ 3/4 agents |
| Business | ≥ 4/4 agents |
| Enterprise | Custom threshold |

---

## Bounding Box System

Bounding types:
1. Length bounds (minimum/maximum token counts)
2. Format bounds (required structure)
3. Content bounds (allowed topics)
4. Confidence bounds (minimum confidence scores)

Operation:
1. Request analysis
2. Bound calculation
3. Response validation
4. Regeneration if out of bounds

---

## Mathematical Invariant Checks

Common invariants:
- Arithmetic invariant (calculation correctness)
- Conservation invariant (sum of parts equals whole)
- Type invariant (consistent variable types)
- Unit invariant (consistent units)
- Logical invariant (no contradictions)

---

## Tiered Budget System

| Tier | Verification Budget | Agents | Max Regenerations |
|------|---------------------|--------|-------------------|
| Free | 100 tokens | 2 | 1 |
| Pro | 500 tokens | 3 | 2 |
| Business | 2000 tokens | 4 | 3 |
| Enterprise | Custom | Custom | Custom |

---

## Performance Characteristics

| Metric | Target |
|--------|--------|
| Hallucination rate | < 1% |
| Verification overhead | < 200ms |
| Consensus success rate | > 95% |
| Regeneration rate | < 5% |
