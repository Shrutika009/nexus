import { ApiError, apiFetch, apiJson, ensureOk, errorMessage, tokens } from './client';
import { parseSse } from './sse';
import type {
  AnswerOut,
  AuditEventOut,
  DocumentOut,
  DocumentStatus,
  Me,
  Page,
  Role,
  SearchMode,
  SourceOut,
  TokenResponse,
  UserOut,
} from './types';

// --- auth ---------------------------------------------------------------------

export async function login(email: string, password: string): Promise<TokenResponse> {
  const resp = await fetch('/v1/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (!resp.ok) {
    const body: unknown = await resp.json().catch(() => null);
    throw new ApiError(resp.status, errorMessage(body, 'Sign-in failed'));
  }
  const out = (await resp.json()) as TokenResponse;
  tokens.set(out);
  return out;
}

export async function logout(): Promise<void> {
  const refresh = tokens.refreshToken;
  tokens.clear();
  if (refresh) {
    // Best effort: the API always answers 204, and the local session is gone either way.
    await fetch('/v1/auth/logout', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: refresh }),
    }).catch(() => undefined);
  }
}

export const getMe = () => apiJson<Me>('/v1/auth/me');

// --- documents ------------------------------------------------------------------

export function listDocuments(params: {
  limit: number;
  offset: number;
  status?: DocumentStatus | undefined;
}): Promise<Page<DocumentOut>> {
  const q = new URLSearchParams({ limit: String(params.limit), offset: String(params.offset) });
  if (params.status) q.set('status', params.status);
  return apiJson(`/v1/documents?${q.toString()}`);
}

export const retryDocument = (id: string) =>
  apiJson<DocumentOut>(`/v1/documents/${id}/retry`, { method: 'POST' });

export async function fetchDocumentFile(id: string, signal?: AbortSignal): Promise<Blob> {
  const resp = await ensureOk(
    await apiFetch(`/v1/documents/${id}/file`, { signal: signal ?? null }),
  );
  return resp.blob();
}

/**
 * Upload a PDF as the raw request body. XMLHttpRequest rather than fetch,
 * because fetch can't report upload progress. A 401 refreshes and retries once.
 */
export function uploadDocument(
  file: File,
  onProgress: (fraction: number) => void,
  signal?: AbortSignal,
): Promise<{ document: DocumentOut; duplicate: boolean }> {
  const attempt = () =>
    new Promise<{ status: number; body: unknown }>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', `/v1/documents?filename=${encodeURIComponent(file.name)}`);
      xhr.setRequestHeader('Content-Type', 'application/pdf');
      const access = tokens.accessToken;
      if (access) xhr.setRequestHeader('Authorization', `Bearer ${access}`);
      xhr.responseType = 'json';
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) onProgress(e.loaded / e.total);
      };
      xhr.onload = () => {
        resolve({ status: xhr.status, body: xhr.response });
      };
      xhr.onerror = () => {
        reject(new ApiError(0, 'Network error during upload'));
      };
      xhr.onabort = () => {
        reject(new DOMException('Upload cancelled', 'AbortError'));
      };
      signal?.addEventListener('abort', () => {
        xhr.abort();
      });
      xhr.send(file);
    });

  return (async () => {
    let r = await attempt();
    if (r.status === 401 && (await tokens.refresh())) r = await attempt();
    if (r.status === 401) tokens.expire();
    if (r.status < 200 || r.status >= 300) {
      throw new ApiError(r.status, errorMessage(r.body, `Upload failed (${r.status})`));
    }
    // 202: queued for ingestion. 200: these exact bytes were already uploaded.
    return { document: r.body as DocumentOut, duplicate: r.status === 200 };
  })();
}

// --- answers --------------------------------------------------------------------

export type AnswerEvent =
  | { type: 'meta'; sources: SourceOut[]; degraded: string | null }
  | { type: 'delta'; text: string }
  | { type: 'done'; answer: AnswerOut }
  | { type: 'error'; detail: string };

export async function* streamAnswer(
  question: string,
  opts: { documentIds?: string[] | undefined; mode?: SearchMode; signal: AbortSignal },
): AsyncGenerator<AnswerEvent> {
  const resp = await ensureOk(
    await apiFetch('/v1/answers/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify({
        question,
        mode: opts.mode ?? 'hybrid',
        ...(opts.documentIds?.length ? { document_ids: opts.documentIds } : {}),
      }),
      signal: opts.signal,
    }),
  );
  if (!resp.body) throw new ApiError(0, 'The answer stream was empty');
  for await (const ev of parseSse(resp.body, opts.signal)) {
    const data = JSON.parse(ev.data) as Record<string, unknown>;
    switch (ev.event) {
      case 'meta':
        yield {
          type: 'meta',
          sources: data.sources as SourceOut[],
          degraded: (data.degraded as string | null) ?? null,
        };
        break;
      case 'delta':
        yield { type: 'delta', text: data.text as string };
        break;
      case 'done':
        yield { type: 'done', answer: data as unknown as AnswerOut };
        return;
      case 'error':
        yield { type: 'error', detail: (data.detail as string | undefined) ?? 'error' };
        return;
    }
  }
}

// --- admin ----------------------------------------------------------------------

export function listUsers(limit = 200, offset = 0): Promise<Page<UserOut>> {
  return apiJson(`/v1/admin/users?limit=${limit}&offset=${offset}`);
}

export const createUser = (body: { email: string; password: string; role: Role }) =>
  apiJson<UserOut>('/v1/admin/users', { method: 'POST', json: body });

export const updateUser = (
  id: string,
  body: { role?: Role; is_active?: boolean; password?: string },
) => apiJson<UserOut>(`/v1/admin/users/${id}`, { method: 'PATCH', json: body });

export const revokeSessions = (id: string) =>
  apiJson<undefined>(`/v1/admin/users/${id}/revoke-sessions`, { method: 'POST' });

export function listAudit(params: {
  limit: number;
  offset: number;
  action?: string | undefined;
}): Promise<Page<AuditEventOut>> {
  const q = new URLSearchParams({ limit: String(params.limit), offset: String(params.offset) });
  if (params.action) q.set('action', params.action);
  return apiJson(`/v1/admin/audit?${q.toString()}`);
}
