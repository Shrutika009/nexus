// Mirrors the API's response models (src/nexus/api/*.py). Kept by hand: the
// API is small, and a mismatch shows up in the e2e test.

export type Role = 'admin' | 'member' | 'viewer';

export type DocumentStatus = 'pending' | 'parsing' | 'embedding' | 'ready' | 'failed';

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
  role: Role;
  org_id: string;
}

export interface Me {
  user_id: string | null;
  email: string | null;
  org_id: string;
  role: Role;
  authenticated_by: string;
}

export interface DocumentOut {
  id: string;
  filename: string;
  title: string | null;
  status: DocumentStatus;
  error: string | null;
  size_bytes: number;
  sha256: string;
  attempts: number;
  page_count: number | null;
  chunk_count: number | null;
  embedding_model: string | null;
  created_at: string;
  updated_at: string;
  ingested_at: string | null;
}

export interface Page<T> {
  items: T[];
  total: number;
}

export interface SourceOut {
  index: number;
  chunk_id: string;
  document_id: string;
  filename: string;
  document_title: string | null;
  page_start: number;
  page_end: number;
  heading_path: string[];
  text: string;
}

export type SearchMode = 'hybrid' | 'dense' | 'sparse';

export interface AnswerOut {
  answer: string;
  abstained: boolean;
  cited: number[];
  sources: SourceOut[];
  mode: SearchMode;
  degraded: string | null;
  warnings: string[];
  timings_ms: Record<string, number>;
}

export interface UserOut {
  id: string;
  email: string;
  role: Role;
  is_active: boolean;
  created_at: string;
  last_login_at: string | null;
}

export interface AuditEventOut {
  id: string;
  at: string;
  actor_user_id: string | null;
  actor_email: string | null;
  action: string;
  resource_type: string | null;
  resource_id: string | null;
  outcome: string;
  request_id: string | null;
  ip: string | null;
  detail: Record<string, unknown> | null;
}

export const ACTIVE_STATUSES: readonly DocumentStatus[] = ['pending', 'parsing', 'embedding'];
