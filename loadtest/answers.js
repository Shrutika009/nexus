// Answer latency (k6): one user asking golden-set questions one after another.
// Generation on a CPU-only machine takes seconds per answer, so this measures
// time to first token and total time, not throughput.
import http from 'k6/http';
import { check, fail } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://web:8080';
const questions = open('/golden/questions.jsonl')
  .split('\n')
  .filter((l) => l.trim())
  .map((l) => JSON.parse(l).question);

const ttft = new Trend('answer_ttft_ms', true);
const total = new Trend('answer_total_ms', true);
const abstained = new Counter('answer_abstained');
const errors = new Counter('answer_stream_errors');

export const options = {
  // One user, N questions, however long they take: CPU generation can take
  // minutes per answer, past k6's default 10-minute cap.
  scenarios: {
    answers: {
      executor: 'shared-iterations',
      vus: 1,
      iterations: Number(__ENV.ANSWERS || 5),
      maxDuration: '3h',
    },
  },
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'max'],
  thresholds: { answer_stream_errors: ['count==0'] },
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
  const q = questions[__ITER % questions.length];
  const r = http.post(`${BASE}/v1/answers/stream`, JSON.stringify({ question: q }), {
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${data.token}` },
    timeout: '600s',
  });
  check(r, { 'status 200': (res) => res.status === 200 });
  // The stream is read whole; the server's own timings come in the `done` event.
  const done = r.body.split('\n\n').find((ev) => ev.startsWith('event: done'));
  if (!done) {
    errors.add(1);
    return;
  }
  const answer = JSON.parse(done.split('\ndata: ')[1]);
  if (answer.timings_ms.ttft !== undefined) ttft.add(answer.timings_ms.ttft);
  total.add(answer.timings_ms.total);
  if (answer.abstained) abstained.add(1);
}
