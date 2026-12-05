import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import path from 'node:path';

/**
 * A fresh organization and admin per run, created the way an operator would
 * (`nexus-admin` inside the API container), so runs never share state.
 * Set E2E_EMAIL and E2E_PASSWORD to use an existing account instead.
 */
export default function globalSetup(): void {
  if (process.env.E2E_EMAIL && process.env.E2E_PASSWORD) return;
  const run = `${Date.now().toString(36)}${randomBytes(3).toString('hex')}`;
  const email = `e2e-${run}@example.com`;
  const password = randomBytes(18).toString('base64url');
  execFileSync(
    'docker',
    [
      'compose',
      'exec',
      '-T',
      'api',
      'nexus-admin',
      'org',
      'create',
      `Northwind ${run}`,
      '--admin-email',
      email,
      '--admin-password',
      password,
    ],
    {
      cwd: path.resolve(import.meta.dirname, '..', '..'),
      // nexus-admin echoes the password on stderr: capture it, never print it.
      stdio: ['ignore', 'ignore', 'pipe'],
    },
  );
  process.env.E2E_EMAIL = email;
  process.env.E2E_PASSWORD = password;
}
