import { defineConfig, devices } from '@playwright/test';

// End-to-end against the real stack (`make up`, then `make web-e2e`): nginx,
// API, worker, Postgres, object storage and Ollama, nothing mocked.

export default defineConfig({
  testDir: './e2e',
  timeout: 10 * 60_000, // CPU-only ingestion and generation are slow
  expect: { timeout: 15_000 },
  fullyParallel: false,
  retries: 0,
  reporter: [['list'], ['html', { open: 'never' }]],
  globalSetup: './e2e/global-setup.ts',
  use: {
    baseURL: process.env.E2E_BASE_URL ?? 'http://127.0.0.1:8080',
    trace: 'retain-on-failure',
    viewport: { width: 1280, height: 800 },
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'], viewport: { width: 1280, height: 800 } },
    },
  ],
});
