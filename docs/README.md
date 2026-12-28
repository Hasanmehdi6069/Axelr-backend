# AXELR AI Platform Documentation

**Version**: v27.0 | **Last Updated**: 2026

---

## System Overview

AXELR AI is an intelligence execution platform built on Python backend and JavaScript frontend. The system comprises core runtime modules, anti-hallucination engine, Aether Voice local inference engine, API layer, adapter integrations, and frontend interface.

---

## Documentation Index

| Document | Purpose |
|----------|---------|
| README.md | System overview, component inventory, quick start |
| CORE_ARCHITECTURE.md | Runtime architecture, module specifications, execution flow |
| API_REFERENCE.md | REST endpoints, WebSocket API, authentication, rate limits |
| AETHER_ENGINE.md | Local inference runtime, IPC server, ASR pipeline |
| AHE_ENGINE.md | Multi-agent verification, bounding system, invariant checks |

---

## Quick Start

```bash
cd Axelr-backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m core.axelr_aether.engine.axelr_ipc_server
uvicorn api.axelr_api:app --host 0.0.0.0 --port 8000
```

Frontend:
```bash
cd Axelr-Frontend
python -m http.server 5500
```

---

## Complete System Components

### Backend Core Runtime Modules

| File | Purpose |
|------|---------|
| `adaptive.py` | Adaptive request throttling and dynamic resource allocation |
| `axelr_core.py` | Core runtime initialization, dependency graph, system boot |
| `cache.py` | Semantic caching layer with embedding-based lookup |
| `code_intel.py` | Code analysis, repository indexing, symbol resolution |
| `compliance.py` | Regulatory compliance checks, data residency enforcement |
| `condenser.py` | Context compression, token optimization, semantic extraction |
| `config.py` | Runtime configuration, environment validation, feature flags |
| `consensus.py` | Multi-agent consensus coordination, voting system |
| `context.py` | Context window management, conversation state tracking |
| `elite_memory_pipeline.py` | High-priority memory retrieval, long-term context persistence |
| `foundation.py` | Base system primitives, type definitions, core utilities |
| `gateway.py` | Request routing, provider abstraction, load balancing |
| `ghost_agent.py` | Background processing agents, speculative execution |
| `ghost_agent_ops.py` | Ghost agent orchestration, task scheduling, lifecycle management |
| `goat_layer.py` | Gateway orchestration and traffic management |
| `guards.py` | Request validation, input sanitization, security boundaries |
| `hardening.py` | Runtime security hardening, attack surface reduction |
| `infra.py` | Infrastructure abstraction, cloud provider interface |
| `io_pipeline.py` | Input/output pipeline, streaming processing |
| `local_library.py` | Local knowledge base, document indexing, retrieval |
| `mcp_integration.py` | Model Context Protocol integration, tool execution |
| `memory.py` | Memory system, vector store, embedding management |
| `meter.py` | Usage metering, token tracking, quota enforcement |
| `model_routing.py` | Model selection logic, provider routing, cost optimization |
| `observe.py` | Observability, logging, metrics collection |
| `orchestration.py` | Request orchestration, pipeline coordination, state machine |
| `permissions.py` | RBAC system, access control, tier-based feature gates |
| `persistence.py` | State persistence, database operations, transaction management |
| `pii_vault.py` | PII detection, redaction, secure storage |
| `pipeline.py` | Request pipeline definition, middleware chain, execution flow |
| `quality_conductor.py` | Quality control, output validation, consistency checks |
| `repo_indexer.py` | Repository indexing, code search, file analysis |
| `resilience.py` | Circuit breakers, retries, timeout management, failure recovery |
| `routing.py` | Request routing, endpoint mapping, load distribution |
| `semantic_anchor.py` | Semantic anchoring, context grounding, fact correlation |
| `shedder.py` | Request shedding, overload protection, priority queueing |
| `streaming.py` | Streaming response handling, chunk encoding, WebSocket management |
| `structured_gen.py` | Structured output generation, schema enforcement, format validation |
| `supabase_async.py` | Async Supabase client, database operations |
| `system_utils.py` | System utilities, process management, resource monitoring |
| `task_shedder.py` | Task scheduling, background job management, queue processing |
| `telemetry.py` | Telemetry collection, analytics, performance monitoring |
| `thermal_guard.py` | Thermal throttling, CPU usage monitoring, load management |
| `token_governor.py` | Token budgeting, rate limiting, quota management |
| `token_tools.py` | Token counting, encoding, decoding, optimization |
| `twin_engine.py` | Twin execution engine, parallel verification, consistency checking |
| `twin_roster.py` | Twin agent roster, peer management, synchronization |

### Anti-Hallucination Engine Modules

| File | Purpose |
|------|---------|
| `_runtime.py` | AHE runtime environment, agent lifecycle management |
| `_verify.py` | Verification execution, agent coordination, result aggregation |
| `adapters.py` | AHE provider adapters, external verification integration |
| `agents.py` | Verification agent implementations, factual, logical, mathematical |
| `bounding.py` | Response bounding, constraint enforcement, format validation |
| `deterministic.py` | Deterministic verification, invariant checking, mathematical validation |
| `elite_features.py` | Elite tier verification features, extended agent roster |
| `engine.py` | AHE engine core, pipeline orchestration, consensus calculation |
| `primitives.py` | Verification primitives, base validation functions |
| `schemas.py` | AHE data schemas, request/response types, configuration |
| `verifiers.py` | Verifier implementations, independent validation modules |

### Aether Local Inference Engine Modules

| File | Purpose |
|------|---------|
| `axelr_adapters.py` | Aether provider adapters, inference backend integration |
| `axelr_audio.py` | Audio processing, format conversion, signal analysis |
| `axelr_config.py` | Aether runtime configuration, feature flags, performance tuning |
| `axelr_context_injector.py` | Zero-latency context injection, real-time context preloading |
| `axelr_devices.py` | Device management, hardware detection, resource allocation |
| `axelr_elite_v2.py` | Elite v2 features, enhanced inference capabilities |
| `axelr_engine.py` | Aether Voice core, inference pipeline, session management |
| `axelr_features.py` | Feature detection, capability negotiation, runtime flags |
| `axelr_hardware_accel.py` | Hardware acceleration, GPU/TPU detection, optimization |
| `axelr_hex_fusion.py` | Hex fusion processing, multi-model ensemble coordination |
| `axelr_ipc.py` | IPC client, WebSocket communication, message serialization |
| `axelr_ipc_server.py` | IPC server, session management, request routing |
| `axelr_main.py` | Aether main entry point, service initialization |
| `axelr_model_registry.json` | Model registry, available models, performance characteristics |
| `axelr_packmanager.py` | Model package management, download, verification, updates |
| `axelr_phonetics.py` | Phonetic correction, vocabulary matching, pronunciation analysis |
| `axelr_pipeline.py` | Inference pipeline, stage coordination, execution flow |
| `axelr_resource.py` | Resource management, memory allocation, load balancing |
| `axelr_ring.py` | Ring buffer management, streaming audio processing |
| `axelr_silero_vad.py` | Voice activity detection, speech segmentation, silence filtering |
| `axelr_streaming.py` | Streaming inference, real-time processing, chunk management |
| `axelr_telemetry.py` | Aether telemetry, performance metrics, health monitoring |
| `axelr_utils.py` | Aether utilities, helper functions, common operations |

### API Layer Modules

| File | Purpose |
|------|---------|
| `ai_router.py` | AI request routing, provider selection, load balancing |
| `auth.py` | Authentication, JWT validation, session management |
| `axelr_api.py` | FastAPI application, middleware chain, route registration |
| `byok_proxy.py` | Bring-your-own-key proxy, custom provider routing |
| `enhancer.py` | Response enhancement, post-processing, quality improvement |
| `integrations.py` | Third-party integrations, webhook handling |
| `lifecycle.py` | API lifecycle management, startup/shutdown hooks |
| `limits.py` | Rate limiting, quota enforcement, tier-based constraints |
| `local_library.py` | Local library endpoints, document management, search |
| `memory_guard.py` | Memory guard, memory limit enforcement, leak protection |
| `middleware.py` | API middleware, request processing, logging, validation |
| `model_manifest.py` | Model manifest, available models, capabilities, pricing |
| `neuron_budget.py` | Neuron budgeting, compute allocation, cost tracking |
| `prompts.py` | Prompt management, template rendering, system prompts |
| `provider_http.py` | Provider HTTP client, external API communication |
| `providers.py` | Provider management, configuration, health checking |
| `qstash_webhook.py` | QStash webhook handler, async job processing |
| `routes_admin.py` | Admin endpoints, system status, metrics, diagnostics |
| `routes_chat.py` | Chat endpoints, completions, streaming, conversation |
| `routes_ops.py` | Operations endpoints, cache management, system controls |
| `routes_tools.py` | Tools endpoints, function calling, tool execution |
| `state.py` | API state management, connection tracking, session state |
| `twin_bridge.py` | Twin bridge, cross-engine communication, synchronization |
| `workspace_diagnostics.py` | Workspace diagnostics, health checks, issue detection |
| `workspace_engine.py` | Workspace engine, file monitoring, context building |
| `workspace_vocab.py` | Workspace vocabulary, term extraction, domain terminology |

### Adapter Integrations

#### Appwrite Adapter
- `database_migrations.py` - Database schema migrations, version management
- `environment_isolation.py` - Environment isolation, tenant separation
- `payment_email_processor.py` - Payment email processing, notifications
- `payment_processor.py` - Payment processing, subscription management
- `retry.py` - Retry logic, idempotent operations
- `schemas.py` - Appwrite data schemas, type definitions
- `support_triage_processor.py` - Support ticket triage, routing, prioritization
- `zero_trust_onboarding.py` - Zero-trust onboarding, user verification

#### Nebius Adapter
- `inference.py` - Nebius inference client, API integration
- `retry.py` - Retry logic, failure handling
- `schemas.py` - Nebius data schemas, request/response types

#### PayPal Adapter
- `auditing.py` - Transaction auditing, compliance logging
- `axelr_ai.py` - PayPal-AXELR integration logic
- `client.py` - PayPal API client, authentication
- `core.py` - PayPal core operations, payment processing
- `retry.py` - Retry logic, idempotency
- `routes.py` - PayPal webhook routes, endpoint handlers
- `schemas.py` - PayPal data schemas, type definitions
- `transactions.py` - Transaction management, history, reconciliation
- `webhooks.py` - Webhook handling, event processing, verification

### Frontend Core Modules

| File | Purpose |
|------|---------|
| `00-core.js` | Frontend core initialization, runtime setup |
| `05-recovery.js` | Error recovery, state restoration, fallback handling |
| `12-workspace-client.js` | Workspace client, file system integration |
| `15-cognitive.js` | Cognitive processing, context analysis, intent detection |
| `16-shrinker.js` | Context shrinking, token optimization, compression |
| `17-personas.js` | Persona management, system prompts, personality configuration |
| `20-auth.js` | Authentication, session management, token handling |
| `30-ui.js` | UI rendering, component management, state updates |
| `35-thinking.js` | Thinking visualization, reasoning display, progress indicators |
| `40-history.js` | Conversation history, persistence, search, navigation |
| `50-command.js` | Command system, slash commands, quick actions |
| `60-modals.js` | Modal system, dialog management, user interactions |
| `70-features.js` | Feature flags, capability detection, tier gating |
| `80-billing.js` | Billing UI, subscription management, payment flows |
| `axelr-master.js` | Frontend master controller, orchestration, coordination |
| `axelr-worker.js` | Web worker, background processing, off-main-thread operations |
| `byok.js` | BYOK UI, key management, custom provider configuration |
| `enhancer-system.js` | UI enhancement, quality improvements, polish |
| `local-master.js` | Local mode controller, offline operation, local inference |
| `puter-integration.js` | Puter platform integration, file system, UI embedding |
| `twin-master.js` | Twin UI, parallel display, consistency verification |

### Frontend Input Engine Modules

| File | Purpose |
|------|---------|
| `axelr-aether-ux.js` | Aether UX integration, local inference UI controls |
| `axelr-asr.js` | ASR client, speech recognition, real-time transcription |
| `axelr-audio.js` | Audio processing, recording, format conversion |
| `axelr-bridge-elite.js` | Elite bridge, enhanced IPC, advanced features |
| `axelr-bridge.js` | IPC bridge, WebSocket communication, message handling |
| `axelr-build.js` | Input engine build system, bundling, compilation |
| `axelr-cnn.js` | CNN feature extraction, audio analysis, pattern detection |
| `axelr-context.js` | Context management, real-time context building |
| `axelr-core.js` | Input engine core, initialization, runtime |
| `axelr-elite-v2.js` | Elite v2 input features, enhanced capabilities |
| `axelr-orchestrator.js` | Input orchestration, pipeline coordination, flow control |
| `axelr-phonetic.js` | Phonetic correction, vocabulary matching, typo tolerance |
| `axelr-polish.js` | Input polish, quality improvements, UX refinement |
| `axelr-resources.js` | Resource management, loading, caching |
| `axelr-runtime-health.js` | Runtime health monitoring, diagnostics, alerts |
| `axelr-setup.js` | Input engine setup, initialization, configuration |
| `axelr-symspell.js` | SymSpell correction, fuzzy matching, spell check |
| `axelr-telemetry.js` | Input telemetry, performance metrics, analytics |
| `axelr-ux.js` | Input UX, interaction design, feedback, animations |
| `axelr-wasm-asr.js` | WASM ASR client, browser-based speech recognition |
| `axelr-worker.js` | Input worker, background processing, async operations |
| `axelr-worklet.js` | Audio worklet, real-time audio processing, low-latency |

---

## Tier Parameters

| Tier | Requests/min | Tokens/day | Max Context | AHE Agents |
|------|--------------|------------|-------------|------------|
| Free | 30 | 300,000 | 8k | 2 |
| Pro | 120 | 2,000,000 | 16k | 3 |
| Business | 300 | 8,000,000 | 32k | 4 |
| Enterprise | Custom | Custom | Custom | Custom |

---

## Validation Procedures

All runtime modules pass import-time dependency validation. Lower layers never import from higher layers.
