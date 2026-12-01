# Ingestion benchmark results

Phase 1 exit criterion: *500 mixed PDFs ingest with no data loss, and throughput is known.*

Reproduce with `make bench` (or `python scripts/make_corpus.py` then
`python scripts/bench_ingest.py --corpus .corpus`). The script appends a section per run.

## Summary

| Question | Answer | Run |
|---|---|---|
| Does every file end up in the right state? | Yes: 0 problems in all three full runs | A, B, C |
| Does a worker crash mid-document lose or duplicate data? | No: 3 documents killed mid-parse/embed were redone (attempts = 2), 0 duplicate chunks | C |
| Pipeline throughput (everything except the model) | **286 docs/min, 3,019 pages/min** | A |
| Throughput with real embeddings (`nomic-embed-text`, CPU) | **~47 chunks/min ≈ 3.4 docs/min**; embedding is ~99% of processing time | D |

**Bottleneck:** on CPU, embedding dominates (median 53 s per document vs 184 ms parse,
19 ms chunk, 38 ms store). Ollama in Docker on this machine has 4 vCPUs and no GPU, and
it serves embedding requests one at a time. A GPU, a hosted embedding API, or more
Ollama replicas behind the same interface would move this number. The pipeline itself
is not the limit.

### Environment

- Laptop, Windows 11, Docker Desktop (WSL2 VM: 4 vCPUs, 3.7 GiB RAM); all services in Docker.
- Worker concurrency 4, upload concurrency 8, default chunking (max 700 / target 550 / overlap 80).
- Corpus: `scripts/make_corpus.py --count 500 --seed 7`: 112.9 MB.

| Kind | Files | Expected outcome |
|---|---|---|
| Structured reports (1–2 columns, 1–30 sections, running headers, hyphenation) | 347 | ready |
| Dense text (no headings) | 83 | ready |
| Scanned (image-only) | 20 | failed: `NoTextError` |
| Encrypted | 10 | failed: `EncryptedPdfError` |
| Truncated | 10 | ready if PyMuPDF repairs it, else failed (9 repaired, 1 failed) |
| Garbage after `%PDF-` header | 5 | failed: `InvalidPdfError` |
| Byte-identical duplicates | 15 | 200 with the original document |
| Not a PDF | 10 | 415 |

### What "no data loss" checks

For every file, against `manifest.json` and the database: expected-ready documents are
`ready`; unrecoverable ones are `failed` *with a reason*; duplicates return the original's
id; non-PDFs got 415; nothing is left in flight. For every ready document: page rows ==
`page_count`, chunk rows == `chunk_count`, every chunk has an embedding, and every chunk's
text equals its `[char_start, char_end)` slice of the stored page text.

---

## Run A: 2026-12-01 15:28 UTC (fake embeddings: pipeline only)

| Result | Value |
|---|---|
| Documents accepted / ready / failed | 475 / 439 / 36 |
| Failure reasons | NoTextError x20, EncryptedPdfError x10, InvalidPdfError x6 |
| Duplicates detected / non-PDFs rejected | 15 / 10 |
| Pages / chunks ingested | 4635 / 5361 |
| **Data-loss / integrity problems** | **0** |
| Wall time (first upload → last ready) | 92 s |
| **Throughput** | **286.0 docs/min**, 3019 pages/min, 3492 chunks/min |
| Per-document processing p50 / p95 | 0.36 s / 1.00 s |
| Stage p50 (ms) | chunk 22, embed 83, parse 80, store 82, download 21 |

## Run B: 2026-12-01 15:31 UTC (fake embeddings; worker SIGKILLed while jobs were queued)

The worker was killed 4 s after uploads finished and restarted 11 s later. Documents
took ~0.3 s each, so none was mid-processing at the kill (all ended with attempts = 1).
This shows queued jobs survive a worker crash; Run C covers in-flight documents.

| Result | Value |
|---|---|
| Documents accepted / ready / failed | 475 / 439 / 36 |
| **Data-loss / integrity problems** | **0** |
| Wall time (first upload → last ready) | 103 s |
| Throughput | 255.4 docs/min, 2696 pages/min, 3119 chunks/min |

## Run C: 2026-12-01 15:40 UTC (fake embeddings + 2 s delay; worker SIGKILLed mid-document)

`NEXUS_FAKE_EMBEDDING_DELAY_S=2` keeps each document in flight long enough to be
interrupted; `NEXUS_INGEST_JOB_TIMEOUT_S=60` so recovery takes about a minute instead of 15.
At the kill: 2 documents in `embedding`, 1 in `parsing`, 417 pending. Afterwards those
3 had `attempts = 2` and `status = ready`; 0 duplicate `(document_id, ordinal)` chunk rows.

| Result | Value |
|---|---|
| Documents accepted / ready / failed | 475 / 439 / 36 |
| Failure reasons | NoTextError x20, EncryptedPdfError x10, InvalidPdfError x6 |
| Duplicates detected / non-PDFs rejected | 15 / 10 |
| Pages / chunks ingested | 4635 / 5361 |
| **Data-loss / integrity problems** | **0** |
| Wall time (first upload → last ready) | 354 s (includes the artificial delay and recovery) |
| Per-document processing p50 / p95 | 2.18 s / 2.64 s |

## Run D: 2026-12-01 15:13 UTC (real embeddings: Ollama `nomic-embed-text@0a109f422b47`, CPU)

Stopped early on purpose: at this rate the full corpus would take hours. Measured over
the first documents to finish. Smaller documents finish first, so docs/min is optimistic;
chunks/min is the reliable number because the embedding model is the bottleneck.

| Result | Value |
|---|---|
| Documents completed | 9 (103 pages, 124 chunks) in 159 s |
| **Embedding throughput** | **46.8 chunks/min** (≈ 3.4 docs/min for these documents) |
| Stage p50 (ms) | download 245, parse 184, chunk 19, **embed 53,330**, store 38 |
| Embedding per chunk | median 7.3 s with 4 documents contending for one Ollama slot |
