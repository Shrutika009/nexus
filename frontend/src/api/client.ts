// HTTP client: bearer tokens, one transparent refresh on 401, readable errors.
//
// Token storage (docs/adr/0010-web-frontend.md): the access token lives only in
// memory. The refresh token is kept in sessionStorage so a reload doesn't log
// the user out; it is scoped to the tab, is single-use (the API rotates it and
// revokes the whole session if an old one is replayed), and is cleared on
// logout and when the tab closes.

import type { TokenResponse } from './types';

const REFRESH_KEY = 'nexus.refresh_token';

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

/** FastAPI errors are `{detail: string}` or, for validation, `{detail: [{msg}]}`. */
export function errorMessage(body: unknown, fallback: string): string {
  if (body && typeof body === 'object' && 'detail' in body) {
    const detail = body.detail;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((d: unknown) => (d && typeof d === 'object' && 'msg' in d ? String(d.msg) : ''))
        .filter(Boolean);
      if (msgs.length) return msgs.join('; ');
    }
  }
  return fallback;
}

type Listener = () => void;

class TokenStore {
  private access: string | null = null;
  private refreshing: Promise<boolean> | null = null;
  private readonly expiredListeners = new Set<Listener>();

  get accessToken(): string | null {
    return this.access;
  }

  get refreshToken(): string | null {
    try {
      return sessionStorage.getItem(REFRESH_KEY);
    } catch {
      return null;
    }
  }

  set(tokens: TokenResponse): void {
    this.access = tokens.access_token;
    try {
      sessionStorage.setItem(REFRESH_KEY, tokens.refresh_token);
    } catch {
      // Storage blocked: the session simply won't survive a reload.
    }
  }

  clear(): void {
    this.access = null;
    try {
      sessionStorage.removeItem(REFRESH_KEY);
    } catch {
      // nothing stored
    }
  }

  onExpired(listener: Listener): () => void {
    this.expiredListeners.add(listener);
    return () => this.expiredListeners.delete(listener);
  }

  expire(): void {
    this.clear();
    this.expiredListeners.forEach((l) => {
      l();
    });
  }

  /** Rotate the refresh token. Concurrent callers share one request: the
   * token is single-use, so two parallel refreshes would look like a replay
   * and revoke the session. */
  refresh(): Promise<boolean> {
    this.refreshing ??= this.doRefresh().finally(() => {
      this.refreshing = null;
    });
    return this.refreshing;
  }

  private async doRefresh(): Promise<boolean> {
    const token = this.refreshToken;
    if (!token) return false;
    const resp = await fetch('/v1/auth/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: token }),
    });
    if (!resp.ok) {
      this.clear();
      return false;
    }
    this.set((await resp.json()) as TokenResponse);
    return true;
  }
}

export const tokens = new TokenStore();

function withAuth(init: RequestInit): RequestInit {
  const headers = new Headers(init.headers);
  const access = tokens.accessToken;
  if (access) headers.set('Authorization', `Bearer ${access}`);
  return { ...init, headers };
}

/**
 * fetch with the access token; on 401, refresh once and retry. The body must
 * be replayable (a string, not a stream). Returns the raw Response so callers
 * can stream it (SSE, PDFs).
 */
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  let resp = await fetch(path, withAuth(init));
  if (resp.status === 401 && tokens.refreshToken) {
    if (await tokens.refresh()) {
      resp = await fetch(path, withAuth(init));
    }
  }
  if (resp.status === 401) tokens.expire();
  return resp;
}

async function failure(resp: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await resp.json();
  } catch {
    // not JSON
  }
  return new ApiError(resp.status, errorMessage(body, `${resp.status} ${resp.statusText}`));
}

export async function ensureOk(resp: Response): Promise<Response> {
  if (!resp.ok) throw await failure(resp);
  return resp;
}

export async function apiJson<T>(
  path: string,
  init: RequestInit & { json?: unknown } = {},
): Promise<T> {
  const { json, ...rest } = init;
  const headers = new Headers(rest.headers);
  if (json !== undefined) headers.set('Content-Type', 'application/json');
  const resp = await ensureOk(
    await apiFetch(path, {
      ...rest,
      headers,
      ...(json !== undefined ? { body: JSON.stringify(json) } : {}),
    }),
  );
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}
