# Aether Voice

**Version**: v3.0 | **Last Updated**: 2026

---

## Overview

The Aether Voice provides local speech recognition and inference runtime. It exposes capabilities through a WebSocket IPC server.

Features:
- Local processing
- End-to-end latency <500ms
- Word error rate <5%
- Streaming transcription
- Offline operation

---

## IPC Server Architecture

The IPC server (`axelr_ipc_server.py`) is an aiohttp WebSocket server.

Endpoint: `ws://localhost:8765`

### Components
- Session manager
- Token bucket
- Request deduplication
- Metrics export
- Engine pipeline
- Phonetic corrector

### Connection Flow
1. Client connects
2. Server assigns session ID
3. Client sends `session_init`
4. Server responds `session_ready`
5. ASR streaming begins

---

## ASR Pipeline

```
Audio Input → VAD → Feature Extraction → Whisper Inference → Post-Processing → Output
```

| Stage | Latency |
|-------|---------|
| VAD | <10ms |
| Feature Extraction | <20ms |
| Whisper Inference | 100-300ms |
| Post-Processing | <10ms |
| Phonetic Correction | <50ms |

### Supported Formats
- PCM 16-bit 16kHz mono
- WebM Opus
- WAV

---

## Phonetic Correction System

Pipeline:
1. Phonetic matching against vocabulary
2. Context analysis
3. Candidate ranking
4. Confidence threshold application

Vocabulary sources:
- Workspace files
- Conversation history
- Domain terminology
- User dictionaries

---

## Zero-Latency Context Injector

Operation:
1. Real-time audio analysis
2. Context pattern prediction
3. Embedding pre-computation
4. Context injection before inference

---

## Performance Characteristics

| Metric | Target |
|--------|--------|
| End-to-end latency | <500ms |
| Word error rate | <5% |
| Streaming latency | <200ms |
| Memory footprint | <500MB |
| CPU idle | <5% |
| CPU active | <50% |

---

## Configuration

```env
AETHER_IPC_PORT=8765
AETHER_IPC_HOST=0.0.0.0
AETHER_MODEL_SIZE=base
AETHER_SAMPLE_RATE=16000
AETHER_VAD_THRESHOLD=0.5
AETHER_ENABLE_KV_CACHE=true
AETHER_ENABLE_PHONETIC_CORRECTION=true
AETHER_MAX_SESSIONS=100
```

### Startup
```bash
python -m core.axelr_aether.engine.axelr_ipc_server
uvicorn api.axelr_api:app
```
