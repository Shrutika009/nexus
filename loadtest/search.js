// Search load test (k6). Run through scripts/loadtest.py, which creates the
// account, starts k6 inside the compose network, and writes the report.
//
// Each virtual user sends searches back to back (no think time), so N VUs is
// N requests always in flight: a closed-loop load, the worst case for N users.
//
//   QUERIES=unique    every query is new: both caches miss (cold path)
//   QUERIES=repeated  the golden set's 122 questions, repeated: mostly cache hits
import http from 'k6/http';
import { check, fail } from 'k6';
import { Rate, Trend } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://web:8080';
const QUERIES = __ENV.QUERIES || 'repeated';
// The objective for this run, if the load is within the range it covers (docs/slo.md).
const P95_MS = __ENV.SLO_P95_MS ? Number(__ENV.SLO_P95_MS) : null;
const RUN = __ENV.RUN || 'run';

const questions = open('/golden/questions.jsonl')
  .split('\n')
  .filter((l) => l.trim())
  .map((l) => JSON.parse(l).question);

const fromCache = new Rate('search_served_from_cache');
const serverTotal = new Trend('search_server_ms', true);
// Server-side time per stage, from the response's timings_ms.
const STAGES = ['cache', 'embed', 'dense', 'sparse', 'load'];
const stageTrends = Object.fromEntries(STAGES.map((s) => [s, new Trend(`search_stage_${s}_ms`, true)]));

export const options = {
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  thresholds: {
    // The SLOs (docs/slo.md). A breach makes k6 exit non-zero. The latency
    // objective only applies up to the load it is defined for.
    http_req_failed: ['rate<0.001'],
    'http_req_duration{name:search}': P95_MS ? [`p(95)<${P95_MS}`] : ['p(95)>=0'],
  },
};

export function setup() {
  const r = http.post(
    `${BASE}/v1/auth/login`,
    JSON.stringify({ email: __ENV.EMAIL, password: __ENV.PASSWORD }),
    { headers: { 'Content-Type': 'application/json' } },
  );
  if (r.status !== 200) fail(`login failed: ${r.status}`);
  return { token: r.json('access_token') };
}

export default function (data) {
  let q = questions[Math.floor(Math.random() * questions.length)];
  if (QUERIES === 'unique') {
    // A unique nonsense term changes the text, so neither cache can match it;
    // it matches no document, so ranking is the same as for the bare question.
    q = `${q} zq${RUN}v${__VU}i${__ITER}`;
  }
  const r = http.post(`${BASE}/v1/search`, JSON.stringify({ query: q, k: 10 }), {
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${data.token}` },
    tags: { name: 'search' },
    timeout: '60s',
  });
  check(r, { 'status 200': (res) => res.status === 200 });
  if (r.status === 200) {
    const t = r.json('timings_ms');
    fromCache.add('cache' in t);
    serverTotal.add(t.total);
    for (const s of STAGES) if (t[s] !== undefined) stageTrends[s].add(t[s]);
  }
}
