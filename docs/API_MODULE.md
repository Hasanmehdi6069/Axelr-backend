# AXELR API: Unified Documentation

**Version**: 27.0

---

## 1. Overview

The AXELR API is the public-facing interface for the AXELR AI backend. It is a FastAPI-based REST and WebSocket API that provides a comprehensive set of features, including lifecycle management, rate limiting, and workspace orchestration. This API serves as the single entry point for all external interactions with the AXELR system.

This document provides a unified view of the API, including both the backend and frontend perspectives. It is intended to be a comprehensive guide for developers who are building applications on top of the AXELR platform.

---

## 2. Unified API Architecture

The AXELR API is designed as a layered architecture with a clear separation of concerns. The following diagram illustrates the complete API architecture, from the frontend's initial request to the backend's response:

```
┌──────────────────────────┐      ┌──────────────────────────┐
│      Frontend App        │      │        Backend API       │
└──────────┬───────────────┘      └───────────┬──────────────┘
           │                                  │
┌──────────▼───────────┐           ┌──────────▼───────────┐
│   API Integration    │           │    Middleware Stack    │
│ (Frontend Service)   │           │ (CORS, Auth, Logging)  │
└──────────┬───────────┘           └──────────┬───────────┘
           │                                  │
┌──────────▼───────────┐           ┌──────────▼───────────┐
│   WebSocket Client   │           │      Route Handler     │
└──────────┬───────────┘           └──────────┬───────────┘
           │                                  │
           └─────────────┐   ┌──────────────┘
                         │   │
                  ┌──────▼───▼──────┐
                  │    AI Router    │
                  └─────────────────┘
```

---

## 3. Backend API Architecture

The backend API is organized into the following modules:

```
api/
├── lifecycle.py          # Application boot, health, shutdown
├── limits.py             # Tiered rate limiting, quota management
├── middleware.py         # Request processing pipeline
├── state.py              # Global application state
├── ai_router.py          # Intelligent AI provider routing
├── workspace_engine.py   # Workspace detection, code analysis
├── routes_chat.py        # Chat completion endpoints
├── routes_admin.py       # Admin management endpoints
├── routes_ops.py         # Operations monitoring endpoints
├── routes_tools.py       # Tool execution endpoints
└── relay/                # WebSocket relay infrastructure
```

---

## 4. Core Components

### 4.1. Lifecycle Management (`lifecycle.py`)

This module handles the complete application lifecycle, from boot to graceful shutdown. It is the first module executed on startup and is responsible for orchestrating the entire boot sequence.

-   **`lifespan()`**: A FastAPI lifespan context manager that initializes the cognitive pipeline, installs system protections, starts background health monitoring, and registers all routes and middleware.
-   **`install_boot()`**: Installs core system protections, including request validation middleware, error handling wrappers, and circuit breaker initialization.
-   **`background_health_check()`**: A continuous background process that monitors the health of all configured AI providers, database connections, and system resources.

### 4.2. Rate Limiting & Tiers (`limits.py`)

This module implements a tiered rate-limiting system with quota management for four distinct user tiers. All rate limiting is enforced at the middleware level before any request processing.

**Tier Configuration:**

| Tier         | Requests/min | Tokens/day  | Max Context |
| :----------- | :----------- | :---------- | :---------- |
| **Free**     | 30           | 300,000     | 8k          |
| **Pro**      | 120          | 2,000,000   | 16k         |
| **Business** | 300          | 8,000,000   | 32k         |
| **Enterprise** | Unlimited    | Custom      | Custom      |

### 4.3. Middleware (`middleware.py`)

This module contains the FastAPI middleware stack that processes every incoming request. The middleware is registered in a specific order to ensure proper request handling.

**Middleware Pipeline:**

1.  **CORS Middleware**: Handles Cross-Origin Resource Sharing.
2.  **Request ID Middleware**: Assigns a unique ID to each request for tracing.
3.  **Logging Middleware**: Provides structured logging for all requests.
4.  **Rate Limit Middleware**: Enforces the tiered rate limits.
5.  **Auth Middleware**: Validates JWT tokens and extracts user information.
6.  **Quota Middleware**: Manages token quota reservations.
7.  **Error Handling Middleware**: Catches and formats all exceptions.

---

### 4.4. State Management (`state.py`)

This module manages the global application state and caching infrastructure. All state is accessible through a singleton pattern.

-   **`init_db()`**: Initializes the Supabase async client with connection pooling.
-   **`init_redis()`**: Initializes the Redis connection with retry logic.
-   **`init_qstash()`**: Initializes QStash for the async task queue.
-   **`get_redis_cache()` / `set_redis_cache()`**: Provides methods for getting and setting cached values with a configurable TTL.

### 4.5. AI Routing (`ai_router.py`)

This module is the core decision engine for all AI requests. It provides intelligent AI request routing with provider selection, failover, and load balancing.

**Routing Logic:**

1.  **Task Classification**: Classifies the request type (e.g., chat, code, reasoning).
2.  **Provider Selection**: Selects the optimal provider based on task type, provider health, user tier, and latency.
3.  **Failover Chain**: Automatically fails over to the next best provider if the primary provider fails.
4.  **Load Balancing**: Distributes requests across all healthy providers.

**Supported Providers:**

-   OpenAI (GPT-4o, GPT-4o-mini)
-   Anthropic (Claude 3.5 Sonnet, Claude 3 Opus)
-   Meta AI (Llama 3.1 405B)
-   Nebius NVIDIA (Llama 3, Mistral)
-   Local Twin Engine (on-premise inference)

### 4.6. Workspace Engine (`workspace_engine.py`)

This module provides workspace management and code analysis for local development environments. It automatically detects and analyzes code repositories to provide context for AI requests.

-   **Workspace Detection**: Auto-detects the project type from the file structure and existing configuration files.
-   **Code Analysis**: Provides real-time code diagnostics, syntax error detection, and import dependency analysis.
-   **Vocabulary Management**: Builds a dynamic vocabulary from the workspace code to provide context for AI requests.

---

## 5. Routes

### 5.1. Chat Routes (`routes_chat.py`)
- **POST `/v1/chat/completions`**: Main chat completion endpoint.
  - Supports streaming and non-streaming responses.
  - Tool calling support.
  - Context window management.
- **GET `/v1/chat/models`**: List available models and their capabilities.
- **POST `/v1/chat/stream`**: WebSocket streaming endpoint.

### 5.2. Admin Routes (`routes_admin.py`)
- **GET `/admin/health`**: System health status.
- **GET `/admin/metrics`**: Request metrics and statistics.
- **POST `/admin/reload`**: Reload configuration.
- **GET `/admin/providers`**: AI provider health status.

### 5.3. Operations Routes (`routes_ops.py`)
- **GET `/ops/status`**: Real-time system status.
- **GET `/ops/logs`**: Recent request logs.
- **POST `/ops/cache/clear`**: Clear cache.
- **GET `/ops/trace/{request_id}`**: Request trace details.

### 5.4. Tools Routes (`routes_tools.py`)
- **POST `/v1/tools/execute`**: Execute tool calls.
- **GET `/v1/tools/list`**: List available tools.
- **POST `/v1/tools/register`**: Register custom tools.

---

## 6. Configuration

The API module is fully configurable through environment variables:

| Variable | Default | Description |
|---|---|---|
| `AXELR_MAX_TOKENS` | 8192 | Maximum tokens per request. |
| `AXELR_TEMPERATURE` | 0.7 | Default model temperature. |
| `AXELR_DEBUG` | False | Debug mode flag. |
| `AXELR_DEFAULT_MODEL` | gpt-4o | Default AI model. |
| `AXELR_CONDUCTOR_DEADLINE_S` | 25.0 | Request deadline in seconds. |
| `REDIS_URL` | - | Redis connection URL. |
| `SUPABASE_URL` | - | Supabase project URL. |
| `SUPABASE_KEY` | - | Supabase API key. |

---

## 7. Key Features

### 7.1. Performance
- **Async-first design**: All I/O operations are fully asynchronous.
- **Redis caching**: Semantic and response caching for a 40-70% hit rate.
- **Connection pooling**: Database and HTTP connection pooling.
- **Streaming support**: Server-sent events and WebSocket streaming.

### 7.2. Reliability
- **Circuit breakers**: Per-provider circuit breakers with automatic recovery.
- **Failover chains**: Automatic provider failover on failures.
- **Health monitoring**: Continuous background health checks.
- **Graceful shutdown**: Proper connection cleanup on shutdown.

### 7.3. Security
- **JWT authentication**: Stateless authentication with JWT tokens.
- **Rate limiting**: Tiered rate limiting to prevent abuse.
- **PII detection**: Automatic PII detection and redaction.
- **Input validation**: Full request validation at the middleware level.

### 7.4. Observability
- **Request tracing**: Unique request IDs with full trace context.
- **Structured logging**: JSON logging with all request details.
- **Metrics collection**: Real-time request metrics and statistics.
- **Health endpoints**: Comprehensive health check endpoints.

---

## 8. Request Flow

```
Incoming Request
    ↓
Middleware Pipeline
    ├─ CORS Check
    ├─ Request ID Assignment
    ├─ Logging
    ├─ Rate Limit Check
    ├─ Auth Validation
    └─ Quota Check
    ↓
Route Handler
    ↓
AI Router
    ├─ Task Classification
    ├─ Provider Selection
    ├─ Routing Decision
    └─ Failover Setup
    ↓
Core Pipeline
    ├─ Context Building
    ├─ Request Processing
    └─ Response Generation
    ↓
Response
```

---

## 9. Deployment

### 9.1. Production Deployment
The API module is designed for production deployment with:
- Uvicorn ASGI server with workers.
- Redis for caching and rate limiting.
- Supabase for persistence.
- Horizontal scaling support.
- Kubernetes-ready configuration.

### 9.2. Performance Characteristics
- **Latency**: ~100ms overhead before AI provider call.
- **Throughput**: ~1000 requests/sec per instance.
- **Memory**: ~200MB baseline memory usage.
- **Uptime**: 99.9%+ with proper configuration.

---

## 10. Testing

All API routes are fully testable with pytest:
```bash
pytest api/tests/ -v --cov=api
```

Test coverage targets: 90%+ for all API modules.
