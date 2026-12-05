import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { useState } from 'react';

import { listAudit } from '../api/endpoints';
import { formatDateTime } from '../lib/format';

const PAGE_SIZE = 50;
// The API's audit actions (src/nexus/auth/audit.py).
const ACTIONS = [
  'auth.login',
  'auth.login_failed',
  'auth.logout',
  'auth.token_refresh',
  'auth.token_reuse_detected',
  'user.created',
  'user.updated',
  'user.deactivated',
  'document.uploaded',
  'document.viewed',
  'search.query',
  'answer.query',
  'access.denied',
];

export function AdminAuditPage() {
  const [action, setAction] = useState('');
  const [offset, setOffset] = useState(0);
  const events = useQuery({
    queryKey: ['admin-audit', { action, offset }],
    queryFn: () => listAudit({ limit: PAGE_SIZE, offset, action: action || undefined }),
    placeholderData: keepPreviousData,
  });
  const total = events.data?.total ?? 0;

  return (
    <div>
      <div className="page-head">
        <h1>Audit log</h1>
        <p className="muted">
          Who did what, and when. Append-only: the database refuses edits and deletes, for every
          role.
        </p>
      </div>
      <section className="card">
        <div className="section-head">
          <h2>
            Events <span className="muted">({total})</span>
          </h2>
          <label className="inline-field">
            <span>Action</span>
            <select
              value={action}
              onChange={(e) => {
                setAction(e.target.value);
                setOffset(0);
              }}
            >
              <option value="">All</option>
              {ACTIONS.map((a) => (
                <option key={a} value={a}>
                  {a}
                </option>
              ))}
            </select>
          </label>
        </div>
        {events.isError && <p className="error">{events.error.message}</p>}
        {events.data && events.data.items.length === 0 && <p className="empty">No events.</p>}
        {events.data && events.data.items.length > 0 && (
          <div className="table-wrap">
            <table className="table audit">
              <thead>
                <tr>
                  <th scope="col">When</th>
                  <th scope="col">Who</th>
                  <th scope="col">Action</th>
                  <th scope="col">Outcome</th>
                  <th scope="col">Details</th>
                </tr>
              </thead>
              <tbody>
                {events.data.items.map((e) => (
                  <tr key={e.id}>
                    <td className="nowrap">{formatDateTime(e.at)}</td>
                    <td>{e.actor_email ?? <span className="muted">system</span>}</td>
                    <td>
                      <code>{e.action}</code>
                    </td>
                    <td>
                      <span className={`outcome outcome-${e.outcome}`}>{e.outcome}</span>
                    </td>
                    <td className="detail">
                      {e.detail && Object.keys(e.detail).length > 0 ? (
                        <details>
                          <summary className="truncate">{summarize(e.detail)}</summary>
                          <pre>{JSON.stringify(e.detail, null, 2)}</pre>
                          {e.ip && <div className="muted small">IP {e.ip}</div>}
                          {e.request_id && (
                            <div className="muted small">Request {e.request_id}</div>
                          )}
                        </details>
                      ) : (
                        <span className="muted">–</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {total > PAGE_SIZE && (
          <div className="pager">
            <button
              type="button"
              className="btn btn-ghost"
              disabled={offset === 0}
              onClick={() => {
                setOffset(Math.max(0, offset - PAGE_SIZE));
              }}
            >
              Newer
            </button>
            <span className="muted">
              {offset + 1}–{Math.min(offset + PAGE_SIZE, total)} of {total}
            </span>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={offset + PAGE_SIZE >= total}
              onClick={() => {
                setOffset(offset + PAGE_SIZE);
              }}
            >
              Older
            </button>
          </div>
        )}
      </section>
    </div>
  );
}

function summarize(detail: Record<string, unknown>): string {
  for (const key of ['question', 'query', 'filename', 'email']) {
    const v = detail[key];
    if (typeof v === 'string') return v;
  }
  return Object.keys(detail).join(', ');
}
