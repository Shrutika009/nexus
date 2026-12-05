import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiError, apiFetch, apiJson, errorMessage, tokens } from './client';
import type { TokenResponse } from './types';

const pair = (n: number): TokenResponse => ({
  access_token: `access-${n}`,
  refresh_token: `refresh-${n}`,
  token_type: 'bearer',
  expires_in: 900,
  role: 'member',
  org_id: 'org',
});

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

afterEach(() => {
  vi.unstubAllGlobals();
  tokens.clear();
});

describe('errorMessage', () => {
  it('reads FastAPI string and validation details', () => {
    expect(errorMessage({ detail: 'document not found' }, 'x')).toBe('document not found');
    expect(errorMessage({ detail: [{ msg: 'too short' }, { msg: 'bad email' }] }, 'x')).toBe(
      'too short; bad email',
    );
    expect(errorMessage('<html>', 'fallback')).toBe('fallback');
  });
});

describe('apiFetch', () => {
  it('sends the access token', async () => {
    tokens.set(pair(1));
    const fetchMock = vi.fn(() => Promise.resolve(json(200, {})));
    vi.stubGlobal('fetch', fetchMock);

    await apiFetch('/v1/auth/me');

    const init = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(new Headers(init[1].headers).get('Authorization')).toBe('Bearer access-1');
  });

  it('refreshes once for concurrent 401s, then retries each request', async () => {
    tokens.set(pair(1));
    let refreshes = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init: RequestInit) => {
        if (url === '/v1/auth/refresh') {
          refreshes += 1;
          return Promise.resolve(json(200, pair(2)));
        }
        const auth = new Headers(init.headers).get('Authorization');
        return Promise.resolve(
          auth === 'Bearer access-2' ? json(200, { ok: true }) : json(401, {}),
        );
      }),
    );

    const results = await Promise.all([apiJson('/v1/a'), apiJson('/v1/b'), apiJson('/v1/c')]);

    // One refresh: the token is single-use, a second would look like a replay.
    expect(refreshes).toBe(1);
    expect(results).toEqual([{ ok: true }, { ok: true }, { ok: true }]);
    expect(tokens.refreshToken).toBe('refresh-2');
  });

  it('ends the session when the refresh token is rejected', async () => {
    tokens.set(pair(1));
    const expired = vi.fn();
    const off = tokens.onExpired(expired);
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve(json(401, { detail: 'expired' }))),
    );

    await expect(apiJson('/v1/documents')).rejects.toMatchObject({ status: 401 });

    expect(expired).toHaveBeenCalledOnce();
    expect(tokens.refreshToken).toBeNull();
    expect(tokens.accessToken).toBeNull();
    off();
  });

  it('turns error responses into ApiError with the API message', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve(json(409, { detail: 'not failed' }))),
    );
    const err: unknown = await apiJson('/v1/documents/x/retry', { method: 'POST' }).catch(
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 409, message: 'not failed' });
  });
});
