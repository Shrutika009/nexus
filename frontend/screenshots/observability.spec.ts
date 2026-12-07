import path from 'node:path';

import { expect, test } from '@playwright/test';

const OUT = path.resolve(import.meta.dirname, '..', '..', 'docs', 'observability');
const GRAFANA = process.env.GRAFANA_URL ?? 'http://127.0.0.1:3000';
const JAEGER = process.env.JAEGER_URL ?? 'http://127.0.0.1:16686';

test('Grafana: NEXUS overview dashboard', async ({ page }) => {
  await page.goto(`${GRAFANA}/d/nexus-overview?orgId=1&from=now-45m&to=now&kiosk`);
  await expect(page.getByText('Retrieval stages p50 / p95')).toBeVisible({ timeout: 30_000 });
  await page.waitForLoadState('networkidle');
  await page.waitForTimeout(3000); // let every panel finish drawing
  await page.screenshot({ path: path.join(OUT, 'grafana-dashboard.png'), fullPage: true });
});

test('Jaeger: one answer, API to retrieval to LLM', async ({ page, request }) => {
  const op = encodeURIComponent('POST /v1/answers/stream');
  const resp = await request.get(
    `${JAEGER}/api/traces?service=nexus-api&operation=${op}&limit=20&lookback=2h`,
  );
  const traces = ((await resp.json()) as { data: { traceID: string; spans: unknown[] }[] }).data;
  expect(traces.length).toBeGreaterThan(0);
  // The richest recent trace: retrieval, SQL and the model call all present.
  const trace = traces.reduce((a, b) => (b.spans.length > a.spans.length ? b : a));
  await page.goto(`${JAEGER}/trace/${trace.traceID}`);
  await expect(page.getByText('retrieval.search').first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(1500);
  await page.screenshot({ path: path.join(OUT, 'jaeger-answer-trace.png'), fullPage: false });
});
