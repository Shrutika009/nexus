# 0008. Grounded generation: citation checking, abstention and SSE streaming

- **Status:** Accepted
- **Date:** 2026-12-02

## Context

The product promise is "answers grounded in your documents, with citations to the page". A
language model asked to cite will sometimes cite a source it was never given, cite one that
doesn't support the claim, or answer confidently from parametric memory when retrieval found
nothing. Prompting alone does not fix any of these, because the prompt is a request and the
output is a sample.

Document text is also attacker-controlled: anyone who can upload a PDF can write instructions
into it.

## Decision

**Nothing the model produces is trusted.** The pipeline is retrieve → gate → generate → verify.

1. **Abstain before generating.** If retrieval returns nothing, or the nearest chunk's cosine
   similarity is below `answer_min_similarity`, the model is never called. Irrelevant sources are
   where fabrication comes from, and skipping the call is also the cheapest path. Cosine
   similarity is used rather than the fused RRF score because RRF scores are a rank-agreement
   measure and are not comparable across queries.
2. **Numbered sources, checked citations.** Sources are presented as `[1]`…`[n]`. Every marker
   the model writes is checked against that set; one that doesn't match is *removed from the
   answer* and counted. The rate served to users is therefore zero by construction, and the rate
   the model attempted is still measurable in the eval.
3. **An answer that cites nothing is an abstention** (`answer_require_citation`, on by default).
   An uncited claim cannot be traced to a document, which is the one thing this system promises.
   This is a product decision, not a technical one, so it is a setting.
4. **Streaming is the primitive.** `LLMProvider.stream` is the only generation method;
   the non-streaming endpoint collects it. The two paths cannot drift apart, and time to first
   token is measurable on the path users actually wait on.

**Prompt injection: four layers, weakest last.**

1. Answering has no tools, no network and no write access, so a successful injection produces a
   wrong answer, not an action. This is the layer that actually bounds the damage.
2. Each source sits in a delimiter carrying a random per-request nonce. Document text cannot
   close its own envelope or open another, because it was written before the nonce existed.
3. Source text is sanitised: control characters stripped, anything shaped like a delimiter
   defanged.
4. The system prompt says source text is data. Useful, and the easiest to defeat, which is why
   it is not alone.

**Transport: Server-Sent Events, not WebSockets.** Answering is one request and a one-way stream
of text. SSE is that shape exactly, survives proxies and `curl` with no protocol upgrade, and
reconnects for free. WebSockets would be warranted only if the client needed to send during
generation. The event sequence is `meta` (sources, so the UI can render citation chips before
any text), then `delta`, then exactly one `done` or `error`.

Clients must render `done.answer`, not the concatenated deltas: an answer that turns out to cite
nothing becomes an abstention after the fact, and a space already streamed cannot be unsent.
A failure mid-stream is an `error` event, not a 503 — the status line was sent long before.

## Alternatives considered

- **Trusting the model's citations** and showing them unchecked: cheapest, and exactly the
  failure the project exists to avoid. Rejected.
- **Rejecting the whole answer** when a citation is fabricated: throws away a mostly good answer
  over one bad marker. Removing the marker and recording it keeps the answer and the measurement.
- **Post-hoc citation insertion** (generate, then attribute each sentence by similarity):
  produces citations that look right regardless of what the model was reasoning from. Rejected as
  measurement theatre.
- **Stripping or rewriting suspicious instructions** out of document text: breaks legitimate
  documents (a security policy quoting an attack is not an attack) and gives a false sense of
  completeness. Rejected in favour of containment.
- **WebSockets** for streaming: more moving parts, no benefit for a one-way stream.

## Consequences

- An answer can be slower to start than a raw model call, because retrieval and the gate run
  first. The gate pays for itself on questions that would have been refused anyway.
- `answer_min_similarity` is model-dependent: changing the embedding model invalidates it.
  `nexus-eval-gen` reports false and correct abstention rates so it can be recalibrated.
- The streaming endpoint opens its own database session. FastAPI closes dependency-provided
  sessions before the response body is streamed, so it must bind the tenant itself
  ([0003](0003-tenant-isolation.md)).
- Faithfulness is scored by an LLM judge, which is indicative rather than exact. The judge model
  is recorded in every report and can be swapped with `--judge-model`; the citation metrics
  beside it are deterministic and need no judge.
