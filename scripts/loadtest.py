"""Load test the running stack and write docs/benchmarks/load-test.md.

    python scripts/loadtest.py                 # search, cold and warm, at 1..16 users
    python scripts/loadtest.py --answers 5     # also 5 sequential answers (needs an LLM)

Needs the stack (`make up`) and the golden corpus already ingested (`make eval` does
that). k6 runs inside the compose network (service `k6`, profile `loadtest`) and
talks to nginx, so the numbers include the proxy, exactly as a browser sees it.

Each run creates a fresh viewer account in the golden-corpus organization; a
viewer can search and ask but not change anything.
"""

import argparse
import json
import os
import platform
import secrets
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "loadtest" / "results"
REPORT = ROOT / "docs" / "benchmarks" / "load-test.md"


def compose(*args: str, capture: bool = True) -> str:
    out = subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, check=True, capture_output=capture, text=True
    )
    return out.stdout if capture else ""


def golden_org() -> str:
    org = compose(
        "exec", "-T", "postgres", "psql", "-U", "nexus", "-d", "nexus", "-tAc",
        "SELECT id FROM organizations WHERE name LIKE 'eval-golden-%' ORDER BY created_at LIMIT 1",
    ).strip()  # fmt: skip
    if not org:
        sys.exit("no golden corpus: run `make eval` first")
    return org


def make_account(org: str) -> tuple[str, str]:
    email = f"loadtest-{secrets.token_hex(4)}@example.com"
    password = secrets.token_urlsafe(18)
    compose(
        "exec", "-T", "api", "nexus-admin", "user", "create", org, email,
        "--role", "viewer", "--password", password,
    )  # fmt: skip
    return email, password


@dataclass(frozen=True, slots=True)
class Run:
    name: str
    script: str
    env: dict[str, str]
    vus: int
    duration: str | None = None
    iterations: int | None = None


def k6(run: Run, email: str, password: str) -> tuple[dict[str, object], bool]:
    out = f"/results/{run.name}.json"
    args = ["--profile", "loadtest", "run", "--rm"]
    for k, v in {**run.env, "EMAIL": email, "PASSWORD": password}.items():
        args += ["-e", f"{k}={v}"]
    args += ["k6", "run", "--quiet", "--summary-export", out]
    if run.duration:  # otherwise the script's own scenario decides
        args += ["--vus", str(run.vus), "--duration", run.duration]
    args.append(f"/scripts/{run.script}")
    print(f"-> {run.name}", flush=True)
    # k6 exits 99 when a threshold (an SLO) is breached: recorded, not fatal.
    proc = subprocess.run(["docker", "compose", *args], cwd=ROOT, check=False)
    if proc.returncode not in (0, 99):
        sys.exit(f"k6 failed for {run.name} (exit {proc.returncode})")
    data = json.loads((RESULTS / f"{run.name}.json").read_text(encoding="utf-8"))
    return data, proc.returncode == 0


def metric(data: dict[str, object], name: str) -> dict[str, float]:
    metrics = data["metrics"]
    if not isinstance(metrics, dict):
        raise TypeError("unexpected k6 summary format")
    return metrics.get(name, {})  # type: ignore[no-any-return]


def thresholds_passed(data: dict[str, object]) -> bool:
    """k6 records each threshold as ``true`` when it was crossed."""
    metrics = data["metrics"]
    if not isinstance(metrics, dict):
        raise TypeError("unexpected k6 summary format")
    return not any(
        crossed for m in metrics.values() for crossed in m.get("thresholds", {}).values()
    )


def fmt_ms(v: float | None) -> str:
    return "-" if v is None else f"{v:,.0f}"


def verdict(ok: bool, slo_ms: int | None) -> str:
    if slo_ms is None:
        return "beyond range" if ok else "**errors**"
    return "met" if ok else "**missed**"


Rows = list[tuple[str, int, dict[str, object], bool, int | None]]


def render(rows: Rows, answers: dict[str, object] | None, args: argparse.Namespace) -> list[str]:
    lines = [
        "# Load test",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by `scripts/loadtest.py` "
        "(k6 inside the compose network, through nginx). Objectives and how they were "
        "chosen: [docs/slo.md](../slo.md).",
        "",
        "**Setup.** Everything on one machine: the whole stack in Docker Desktop "
        f"({os.environ.get('LOADTEST_HOST', platform.processor() or platform.machine())}), "
        "k6 on the same machine. API: one uvicorn process. Embeddings: `nomic-embed-text` on "
        "CPU via Ollama. Corpus: the golden set, 6 NIST publications, 382 chunks, searched "
        "by one organization. Each virtual user sends requests back to back with no "
        "think time, so *N users* means N requests always in flight.",
        "",
        "**Unique** queries never repeat, so both caches miss and every request embeds "
        "its query. **Repeated** queries cycle through the 122 golden questions after a "
        "warm-up, so most are answered from the retrieval cache.",
        "",
        "## Search (`POST /v1/search`, hybrid, k=10)",
        "",
        f"Objectives: unique queries p95 < {args.cold_slo_ms} ms up to {args.cold_slo_users} "
        f"users; repeated queries p95 < {args.warm_slo_ms} ms up to {args.warm_slo_users} users; "
        "errors < 0.1% at every level. Levels beyond an objective's range are measured to "
        "find the limit, not judged.",
        "",
        "| Queries | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | From cache "
        "| Server time p50 ms | Objective |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for queries, vus, data, ok, slo_ms in rows:
        d = metric(data, "http_req_duration{name:search}")
        failed = metric(data, "http_req_failed").get("value", 0.0)
        cache = metric(data, "search_served_from_cache").get("value", 0.0)
        server = metric(data, "search_server_ms")
        lines.append(
            f"| {queries} | {vus} | {metric(data, 'http_reqs').get('rate', 0):.1f} "
            f"| {fmt_ms(d.get('med'))} | {fmt_ms(d.get('p(95)'))} | {fmt_ms(d.get('p(99)'))} "
            f"| {failed:.2%} | {cache:.0%} | {fmt_ms(server.get('med'))} "
            f"| {verdict(ok, slo_ms)} |"
        )
    lines += [
        "",
        "### Where the server spends a search (median ms per stage)",
        "",
        "| Queries | Users | cache | embed | dense | sparse | load | total |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for queries, vus, data, _, _ in rows:
        stages = [
            fmt_ms(metric(data, f"search_stage_{s}_ms").get("med"))
            for s in ("cache", "embed", "dense", "sparse", "load")
        ]
        total = fmt_ms(metric(data, "search_server_ms").get("med"))
        lines.append(f"| {queries} | {vus} | {' | '.join(stages)} | {total} |")
    if answers:
        t, tot = metric(answers, "answer_ttft_ms"), metric(answers, "answer_total_ms")
        n = int(metric(answers, "iterations").get("count", 0))
        lines += [
            "",
            f"## Answers (`POST /v1/answers/stream`), one user, {n} question(s) in a row",
            "",
            f"Model `{os.environ.get('NEXUS_LLM_MODEL', 'see NEXUS_LLM_MODEL')}` on CPU, "
            "golden-set questions, six source chunks per prompt (about 12 KB of text). "
            "Evaluating that prompt dominates on a CPU, so these numbers describe this "
            "machine, not the product: no answer objective is set from them "
            "([SLOs](../slo.md)). Server-side timings, from the `done` event.",
            "",
            "| | median ms | p95 ms | max ms |",
            "|---|---|---|---|",
            f"| Time to first token | {fmt_ms(t.get('med'))} | {fmt_ms(t.get('p(95)'))} "
            f"| {fmt_ms(t.get('max'))} |",
            f"| Whole answer | {fmt_ms(tot.get('med'))} | {fmt_ms(tot.get('p(95)'))} "
            f"| {fmt_ms(tot.get('max'))} |",
        ]
    return lines


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", default="1,2,4,8,16", help="concurrency levels to test")
    ap.add_argument("--duration", default="45s", help="per level")
    ap.add_argument("--answers", type=int, default=0, help="sequential answers to time")
    ap.add_argument("--reuse", action="store_true", help="re-render the report from the last runs")
    ap.add_argument("--cold-slo-ms", type=int, default=1000, help="p95, unique queries")
    ap.add_argument("--cold-slo-users", type=int, default=4)
    ap.add_argument("--warm-slo-ms", type=int, default=750, help="p95, repeated queries")
    ap.add_argument("--warm-slo-users", type=int, default=16)
    args = ap.parse_args()

    RESULTS.mkdir(parents=True, exist_ok=True)
    # Re-rendering from saved runs sends no requests, so it needs no account.
    email, password = ("", "") if args.reuse else make_account(golden_org())
    levels = [int(u) for u in args.users.split(",")]
    # The objectives (docs/slo.md): p95 latency up to a given number of users.
    slos = {"unique": (args.cold_slo_ms, args.cold_slo_users),
            "repeated": (args.warm_slo_ms, args.warm_slo_users)}  # fmt: skip
    nonce = secrets.token_hex(3)

    rows: Rows = []
    for queries in ("unique", "repeated"):
        # Warm up first: load the embedding model (unique) or fill the caches (repeated).
        if not args.reuse:
            warmup = {"QUERIES": queries, "RUN": f"{nonce}w"}
            k6(Run(f"warmup-{queries}", "search.js", warmup, 2, "30s"), email, password)
        slo_ms, slo_users = slos[queries]
        for vus in levels:
            env = {"QUERIES": queries, "RUN": f"{nonce}{vus}"}
            within = vus <= slo_users
            if within:
                env["SLO_P95_MS"] = str(slo_ms)
            name = f"search-{queries}-{vus}"
            if args.reuse:
                data = json.loads((RESULTS / f"{name}.json").read_text(encoding="utf-8"))
                ok = thresholds_passed(data)
            else:
                data, ok = k6(Run(name, "search.js", env, vus, args.duration), email, password)
            rows.append((queries, vus, data, ok, slo_ms if within else None))

    answers = None
    if args.reuse and (RESULTS / "answers.json").exists():
        answers = json.loads((RESULTS / "answers.json").read_text(encoding="utf-8"))
    elif args.answers:
        answers, _ = k6(
            Run("answers", "answers.js", {"ANSWERS": str(args.answers)}, 1), email, password
        )

    lines = render(rows, answers, args)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {REPORT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
