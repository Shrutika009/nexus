# NEXUS

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.104+-green.svg)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg)](https://docker.com/)

Document intelligence platform implementing Retrieval-Augmented Generation (RAG) using FastAPI, Ollama, ChromaDB, and PostgreSQL.

## Overview

NEXUS is a document intelligence system that builds its own retrieval pipeline rather than wrapping external APIs. It combines semantic search via embeddings, keyword-based retrieval, intelligent ranking, and local LLM inference to answer questions grounded in document sources.

**Stack:** Ollama (LLM), Chroma (vectors), PostgreSQL (metadata), FastAPI (API)

## Features

**Core RAG**
- Hybrid retrieval: semantic search + BM25 keyword matching with reciprocal rank fusion
- Multi-language support with semantic preservation
- Citation tracking: every answer links to source documents with page numbers
- Streaming responses for low latency

**System Features**
- Multi-tenant architecture with complete org/user/document isolation
- Role-based access control (admin, member, viewer)
- Audit logging for compliance
- Batch document processing (1000s/day)
- Kubernetes-ready with health checks and horizontal scaling
- Structured logging, metrics, distributed tracing

**Zero Vendor Lock-in**
- 100% open-source components
- Run anywhere: local, on-premises, or cloud
- No external API dependencies for core functionality

## Architecture

```
                 ┌─────────────────┐
                 │     Clients     │
                 │ React/Python/JS │
                 └────────┬────────┘
                          │ REST + WebSocket
                 ┌────────▼────────┐
                 │  FastAPI Server │
                 │  (async, fast)  │
                 └────────┬────────┘
         ┌────────────────┼────────────────┐
         ▼                ▼                ▼
    ┌─────────┐    ┌────────────┐   ┌──────────┐
    │ Ollama  │    │ PostgreSQL │   │ Chroma   │
    │  (LLM)  │    │ (metadata) │   │(vectors) │
    └─────────┘    └────────────┘   └──────────┘
```

**Key design:**
- Single-pass retrieval with intelligent reranking (dense + sparse fusion)
- Local LLM inference—no external API calls
- Async request handling for high throughput
- Streaming generation for real-time responses
- Row-level locking in PostgreSQL for concurrent safety

## Tech Stack

| Component | Technology |
|-----------|-----------|
| **LLM** | Ollama + Llama2 |
| **Embeddings** | sentence-transformers |
| **Vector Store** | Chroma |
| **Backend** | FastAPI (Python 3.11+) |
| **Database** | PostgreSQL |
| **Cache** | Redis |
| **Container** | Docker |

## Quick Start

### Local Development (30 seconds)

```bash
git clone https://github.com/Shrutika009/nexus.git
cd nexus

docker-compose up -d

# Services ready:
# API:      http://localhost:8000
# Docs:     http://localhost:8000/docs
```

### Upload a Document

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -H "Authorization: Bearer your-token" \
  -F "file=@contract.pdf"
```

### Query Documents

```bash
curl -X POST http://localhost:8000/api/v1/chat \
  -H "Authorization: Bearer your-token" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "What are the payment terms?",
    "document_ids": ["doc_abc123"]
  }'
```

Response includes answer, page citations, and confidence scores.


## Project Structure

```
nexus/
├── app/
│   ├── main.py           # FastAPI entry point
│   ├── api/              # Route handlers
│   ├── services/         # Business logic (RAG, embeddings, etc)
│   ├── models/           # SQLAlchemy models
│   └── utils/            # Helpers
├── frontend/             # React application
├── tests/                # Test suite
├── infra/
│   ├── k8s/              # Kubernetes manifests
│   └── docker-compose.yml
└── docs/
```

## Development

```bash
# Setup
python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Run locally with hot reload
uvicorn app.main:app --reload

# Run tests
pytest tests/ -v --cov=app

# Code formatting
black app/
pylint app/
```

## Deployment

### Development
```bash
docker-compose up -d
```

### Production
```bash
kubectl apply -f infra/k8s/
kubectl rollout status deployment/nexus-api
```

See [DEPLOYMENT.md](./docs/DEPLOYMENT.md) for production setup details.

## Design Notes

**Hybrid Retrieval**
- Dense retrieval via Chroma: semantic similarity using embeddings
- Sparse retrieval: BM25 keyword matching on document text
- Reciprocal Rank Fusion combines both signals for better relevance

**Concurrency**
- Async/await for I/O-bound operations (database, embeddings)
- Connection pooling to prevent resource exhaustion
- Row-level locking in PostgreSQL for safe concurrent updates

**Streaming**
- WebSocket connections for real-time chat
- Chunked responses for progressive token delivery
- Backpressure handling to prevent memory bloat

**Citation Tracking**
- Every retrieval step stores metadata: document ID, page number, chunk offset
- LLM generation includes span attribution back to source chunks
- Audit log of all queries for compliance

## Roadmap

- OCR support
- PDF image extraction
- Cross-encoder reranking
- Multi-document conversations
- Conversation memory
- Metadata filtering
- Agentic workflows
- Evaluation pipeline

## Documentation

- [API Reference](./docs/API.md) — Full endpoint documentation
- [Architecture](./docs/ARCHITECTURE.md) — System design details
- [Deployment](./docs/DEPLOYMENT.md) — Production setup guide
- [Contributing](./CONTRIBUTING.md) — How to contribute

## Why This Project

Document intelligence looks simple (ask a question, get an answer) but requires understanding:
- How to retrieve relevant context from thousands of documents
- How to rank results accurately
- How to generate answers grounded in sources
- How to scale to 100k+ documents
- How to deploy and monitor in production

NEXUS implements these mechanisms directly rather than wrapping APIs, focusing on practical implementation of concepts from LangChain, LlamaIndex, and RAG research papers.
