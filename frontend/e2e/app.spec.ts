import path from 'node:path';

import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';

const FIXTURE = path.join(import.meta.dirname, 'fixtures', 'travel-policy.pdf');
// DEMO=1: save a screenshot at each step; scripts/demo-gif.sh turns them into docs/demo.gif.
const DEMO_DIR = process.env.DEMO === '1' ? path.join(import.meta.dirname, 'demo-frames') : null;
let frame = 0;
async function snap(page: Page): Promise<void> {
  if (!DEMO_DIR) return;
  frame += 1;
  await page.screenshot({ path: path.join(DEMO_DIR, `${String(frame).padStart(2, '0')}.png`) });
}
const QUESTION = 'What is the daily meal allowance when travelling?';

/** Console errors fail the test: a CSP violation or an unhandled rejection is a bug. */
function collectErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on('console', (m) => {
    if (m.type() === 'error') errors.push(m.text());
  });
  page.on('pageerror', (e) => errors.push(String(e)));
  return errors;
}

test('upload a PDF, ask about it, open the cited page, and see it audited', async ({ page }) => {
  const errors = collectErrors(page);
  const email = process.env.E2E_EMAIL ?? '';

  // Sign in.
  await page.goto('/');
  await page.getByLabel('Email').fill(email);
  await page.getByLabel('Password').fill(process.env.E2E_PASSWORD ?? '');
  await snap(page);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('heading', { name: 'Ask your documents' })).toBeVisible();
  await snap(page);

  // Upload, then watch the status change live until the document is ready.
  await page.getByRole('link', { name: 'Library' }).click();
  await page.getByTestId('file-input').setInputFiles(FIXTURE);
  const row = page.getByRole('row').filter({ hasText: 'travel-policy.pdf' });
  await expect(row).toBeVisible();
  await snap(page);
  await expect(row.getByText('Ready')).toBeVisible({ timeout: 5 * 60_000 });
  await expect(row.getByRole('cell').nth(3)).not.toHaveText('–'); // chunk count filled in
  await snap(page);

  // Ask, scoped to that document; the answer streams in.
  await row.getByRole('link', { name: 'Ask' }).click();
  await page.getByLabel('Question').fill(QUESTION);
  await page.getByLabel('Question').press('Enter');
  const turn = page.locator('article.turn').last();
  await expect(turn.getByText(QUESTION)).toBeVisible();
  await expect(turn.locator('.answer-text span').first()).toBeVisible({ timeout: 8 * 60_000 });
  await snap(page);
  await expect(turn).toHaveAttribute('aria-busy', 'false', { timeout: 8 * 60_000 });
  await expect(turn.locator('.error')).toHaveCount(0);
  await snap(page);

  // Open the top source: the PDF renders at the cited page with the passage highlighted.
  const sources = turn.locator('details.sources');
  if (!(await sources.getAttribute('open'))) await sources.locator('summary').click();
  const citation = turn.locator('button.cite').first();
  await ((await citation.count()) ? citation : turn.locator('button.source').first()).click();
  const viewer = page.getByRole('dialog');
  await expect(viewer.locator('canvas')).toBeVisible({ timeout: 30_000 });
  await expect(viewer.locator('.textLayer mark').first()).toBeVisible();
  await snap(page);
  await viewer.getByRole('button', { name: 'Close' }).click();
  await expect(viewer).toBeHidden();

  // Admin screens: the account is listed, and opening the PDF was audited.
  await page.getByRole('link', { name: 'Users' }).click();
  await expect(page.getByRole('cell', { name: new RegExp(email) })).toBeVisible();
  await snap(page);
  await page.getByRole('link', { name: 'Audit log' }).click();
  await page.getByLabel('Action').selectOption('document.viewed');
  await expect(page.getByRole('cell', { name: 'document.viewed' }).first()).toBeVisible();
  await snap(page);

  expect(errors).toEqual([]);
});

test('a signed-out deep link asks for sign-in and keeps the URL', async ({ page }) => {
  await page.goto('/library');
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible();
  await expect(page).toHaveURL(/\/library$/);
});
