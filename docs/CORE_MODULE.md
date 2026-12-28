# Core Architecture

**Version**: v27.0 | **Last Updated**: 2026

---

## Overview

The Core module (`core/`) provides the foundational intelligence layer of the AXELR AI system. It implements a modular dependency-inverted architecture for AI inference, resilience, memory, and code intelligence.

### Design Principles

1. Strict dependency inversion: Modules may only import from modules with lower dependency rank
2. Determinism: Core operations produce identical results given identical input
3. Resilience: All components include circuit breakers, retries, fallbacks
4. Zero trust: All inputs validated, all outputs verified
5. Observability: All operations instrumented for metrics and tracing

---

## Module Inventory

The core runtime consists of the following modules:

| File | Purpose |
|------|---------|
| `adaptive.py` | Adaptive control logic |
| `axelr_core.py` | Core runtime initialization |
| `cache.py` | Semantic caching system |
| `code_intel.py` | Code analysis and intelligence |
| `compliance.py` | Compliance and policy enforcement |
| `condenser.py` | Context condensation logic |
| `config.py` | Configuration management |
| `consensus.py` | Consensus algorithm implementation |
| `context.py` | Context window management |
| `elite_memory_pipeline.py` | Elite memory processing pipeline |
| `foundation.py` | Base utilities and type definitions |
| `gateway.py` | Request gateway and routing |
| `ghost_agent.py` | Background agent execution |
| `ghost_agent_ops.py` | Ghost agent operations |
| `goat_layer.py` | GOAT execution layer |
| `guards.py` | Runtime guard conditions |
| `hardening.py` | Security hardening measures |
| `infra.py` | Infrastructure utilities |
| `io_pipeline.py` | Input/output pipeline |
| `local_library.py` | Local knowledge library |
| `mcp_integration.py` | MCP protocol integration |
| `memory.py` | Memory management system |
| `meter.py` | Usage metering and tracking |
| `micro_volatile.py` | Micro volatile storage |
| `model_expertise.py` | Model expertise mapping |
| `model_routing.py` | Model selection and routing |
| `model_specialization.py` | Model specialization logic |
| `observe.py` | Observability and monitoring |
| `orchestration.py` | Request orchestration |
| `override_timer.py` | Timer override system |
| `permissions.py` | Permission and access control |
| `persistence.py` | Persistence layer |
| `pii_vault.py` | PII secure storage |
| `pipeline.py` | Request processing pipeline |
| `quality_conductor.py` | Quality control conductor |
| `rank_bm25.py` | BM25 ranking implementation |
| `reflection.py` | Self-reflection logic |
| `repo_indexer.py` | Repository indexing system |
| `resilience.py` | Resilience and fault tolerance |
| `routing.py` | Provider routing logic |
| `semantic_anchor.py` | Semantic anchoring system |
| `shedder.py` | Task shedding mechanism |
| `streaming.py` | Streaming response handling |
| `structured_gen.py` | Structured output generation |
| `supabase_async.py` | Supabase async client |
| `system_utils.py` | System utility functions |
| `task_shedder.py` | Task scheduling and shedding |
| `telemetry.py` | Telemetry collection |
| `thermal_guard.py` | Thermal protection guard |
| `token_governor.py` | Token usage governance |
| `token_tools.py` | Token manipulation utilities |
| `twin_engine.py` | Twin fallback engine |
| `twin_roster.py` | Twin engine roster management |
| `ux_input.py` | User experience input handling |

---

## Dependency Rules

A module may only import from modules with lower dependency rank. No upward imports allowed. Circular imports are blocked at initialization.

---

## Module Categories

### Foundation Primitives (`foundation.py`, `config.py`)

Root of the dependency graph. All other modules depend on this category.

Components:
- `Settings`: Pydantic model with validation rules
- `Tier`: Enum (Free, Pro, Business, Enterprise)
- `select_profile()`: Returns configuration based on tier and environment
- Environment variable loading with type coercion and defaults

### Resilience Layer (`resilience.py`, `guards.py`, `shedder.py`)

System protection from overload and failures.

Modules:
- `resilience.py`: Circuit breakers, failover chains, health checks
- `guards.py`: Runtime protection (thermal, token, memory)
- `shedder.py`: Load shedding based on request complexity
- `task_shedder.py`: Priority-based task queue management
- `thermal_guard.py`: CPU/GPU temperature monitoring
- `token_governor.py`: Token reservation and settling
- `micro_volatile.py`: Micro-volatile memory management

### Caching Layer (`cache.py`)

Multi-layer semantic caching.

Cache hierarchy:
1. L1: In-memory KV cache (per-session, sub-millisecond)
2. L2: Semantic cache (embedding-based query matching)
3. L3: Response cache (TTL-based full response storage)
4. L4: Persistent cache (SQLite-backed long-term storage)

Hit rate target: 40-70% for typical workloads.

### Persistence Layer (`persistence.py`)

Asynchronous persistence with ACID guarantees.

Features:
- SQLite WAL mode for concurrency
- Audit logging for all write operations
- Conversation history storage
- User profiles and preferences
- Session state persistence
- Automatic backup and recovery

### Memory Layer (`memory.py`, `repo_indexer.py`)

Long-term memory and contextual understanding.

Components:
- `memory.py`: Vector storage of past conversations
- `repo_indexer.py`: Code repository indexing and semantic search
- `context.py`: Context building and intent classification
- `condenser.py`: Conversation history compression
- `semantic_anchor.py`: Semantic anchor management

### Twin Engine (`twin_engine.py`, `twin_roster.py`)

Unified local inference engine.

Features:
- Local execution without external API calls
- Model roster management
- KV cache optimization
- Hardware acceleration (CUDA, Metal, OpenCL)
- Model quantization for memory efficiency

### Anti-Hallucination Engine (`anti_hallucination/`)

Multi-agent verification pipeline.

Pipeline:
1. Bounding: Establish mathematical bounds on output
2. Multi-agent review: Independent verifiers check response
3. Invariant checks: Verify mathematical and logical invariants
4. Consensus: Require majority agreement from verifiers
5. Bounding box: Return only content within verified bounds

### AI Routing Layer (`routing.py`, `model_routing.py`)

Intelligent AI provider routing with failover.

Routing logic:
1. Task classification (chat, code, reasoning)
2. Provider selection based on task, health, tier
3. Failover chain to next best provider
4. Load balancing across healthy providers
5. Wave racing: Multiple providers race for fastest response

### Cognitive Pipeline (`goat_layer.py`, `cognitive_pipeline.py`)

Main cognitive execution pipeline.

Components:
- `goat_layer.py`: Main cognitive execution
- `cognitive_pipeline.py`: Pipeline orchestration
- `reflection.py`: LLM reflection and self-repair
- `consensus.py`: Multi-provider consensus system
- `adaptive.py`: Dynamic parameter tuning
- `pipeline.py`: End-to-end request processing

### API Layer (`api/`)

External interface to the system.

Components:
- FastAPI REST endpoints
- WebSocket streaming
- Middleware stack
- Route handlers
- Authentication and authorization
