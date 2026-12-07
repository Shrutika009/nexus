# Service-level objectives

What NEXUS promises, measured how, and where each number came from. Every objective here is
encoded as a k6 threshold in `loadtest/` and checked by `make loadtest`, so a regression shows up
as a failed run, not as a slow week. Results: [benchmarks/load-test.md](benchmarks/load-test.md).
Live view: the Grafana dashboard (`make up-obs`, http://localhost:3000).

## Objectives

| # | What | Objective | Measured on the reference machine | Dashboard panel |
|---|---|---|---|---|
| 1 | Search errors | < 0.1% of `POST /v1/search` fail | 0.00% at every level up to 16 users, cold and warm | 5xx / s |
| 2 | Search latency, new query | p95 < 1 s with up to 4 searches in flight | p95 715 ms at 4 | Latency p95 by route |
| 3 | Search latency, repeated query | p95 < 750 ms with up to 16 searches in flight | p95 505 ms at 16 | Latency p95 by route |
| 4 | Answer time to first token | **no objective yet**; see below | see [load test](benchmarks/load-test.md): 3.5 min to first token for one long NIST prompt with a 1B model on this CPU | Answering: first token |

Latency is measured at the client, through nginx, for the whole request. "In flight" means
requests sent back to back with no pause between them, which is harsher than the same number
of people using the product.

## How the numbers were chosen

The reference machine is a laptop: 8 vCPUs, a Docker Desktop VM with 3.7 GiB of memory, one API
process, and embeddings on CPU through Ollama. Objectives sit just above what this machine does
comfortably, inside its measured limits:

- **New queries are bounded by query embedding.** Dense and keyword retrieval take 15-30 ms and
  hardly change with load; embedding the question takes about 125 ms alone and queues in Ollama
  under concurrency (310 ms at 4 users, 1.7 s at 16). Throughput tops out at about 9 searches
  per second. Objective 2 therefore stops at 4 concurrent searches: beyond that the queue, not
  the code, sets the latency. More embedding capacity (a GPU, or a second Ollama) moves this
  limit; more API processes do not.
- **Repeated queries skip embedding and retrieval** (the Redis caches, ADR 0011) and cost about
  10 ms on the server at low load. They are bounded by the single API process at about 55 per
  second; at 16 users the cache lookup itself waits behind other requests on that process.
  Objective 3 covers 16 users with margin; adding API processes is the next lever.
- **Errors** stayed at zero under every load tested, including past the latency objectives'
  ranges: the system slows down rather than fails.

## What is not covered yet

- **Answers.** On this machine the configured model (`llama3.1:8b`) doesn't fit in memory, and
  the 1B stand-in takes tens of seconds to the first token on CPU. Phase 3's target of a first
  token under 1.5 s needs a GPU; an objective will be set from a measurement on the hardware it
  is meant for, not guessed here.
- **Availability over time** (for example 99.9% per month) needs a long-running deployment to
  measure against; that arrives with Phase 8.
- **Ingestion** is a background job; its objective is "no data loss", which Phase 1 measured
  ([ingestion benchmark](benchmarks/ingestion.md)), not latency.

## Using the objectives

A change that makes `make loadtest` miss an objective needs either a fix or a written decision
to change the objective. Raise an objective's load range only from a new measurement, and change
this page and the thresholds (`scripts/loadtest.py` defaults) in the same commit.
