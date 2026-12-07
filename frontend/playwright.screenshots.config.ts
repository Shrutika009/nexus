import { defineConfig, devices } from '@playwright/test';

// Captures docs/observability/*.png from a running `make up-obs` stack after
// some traffic (e.g. `make loadtest answers=5`). Not part of the e2e suite.
export default defineConfig({
  testDir: './screenshots',
  timeout: 120_000,
  reporter: 'list',
  use: { ...devices['Desktop Chrome'], viewport: { width: 1600, height: 1000 } },
});
