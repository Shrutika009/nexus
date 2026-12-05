import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { Link } from 'react-router';

import { listDocuments, retryDocument } from '../api/endpoints';
import type { DocumentOut, DocumentStatus } from '../api/types';
import { ACTIVE_STATUSES } from '../api/types';
import { hasRole, useMe } from '../auth/context';
import { LazyPdfViewer } from '../components/LazyPdfViewer';
import type { ViewerTarget } from '../components/PdfViewer';
import { StatusBadge } from '../components/StatusBadge';
import { UploadPanel } from '../components/UploadPanel';
import { formatBytes, formatRelative } from '../lib/format';

const PAGE_SIZE = 20;
const FILTERS: (DocumentStatus | undefined)[] = [
  undefined,
  'ready',
  'pending',
  'parsing',
  'embedding',
  'failed',
];

export function LibraryPage() {
  const me = useMe();
  const canWrite = hasRole(me, 'member');
  const [offset, setOffset] = useState(0);
  const [status, setStatus] = useState<DocumentStatus | undefined>(undefined);
  const [viewer, setViewer] = useState<ViewerTarget | null>(null);
  const queryClient = useQueryClient();

  const docs = useQuery({
    queryKey: ['documents', { offset, status }],
    queryFn: () => listDocuments({ limit: PAGE_SIZE, offset, status }),
    placeholderData: keepPreviousData,
    // Live status: poll only while something on screen is still being processed.
    refetchInterval: (q) =>
      q.state.data?.items.some((d) => ACTIVE_STATUSES.includes(d.status)) ? 2000 : false,
  });

  const retry = useMutation({
    mutationFn: retryDocument,
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['documents'] }),
  });

  const total = docs.data?.total ?? 0;

  return (
    <div className="library">
      <div className="page-head">
        <h1>Library</h1>
        <p className="muted">Documents in your organization. Processing status updates live.</p>
      </div>
      <div className={canWrite ? 'library-grid' : ''}>
        {canWrite && <UploadPanel />}
        <section className="card" aria-labelledby="docs-title">
          <div className="section-head">
            <h2 id="docs-title">
              Documents <span className="muted">({total})</span>
            </h2>
            <label className="inline-field">
              <span>Status</span>
              <select
                value={status ?? ''}
                onChange={(e) => {
                  setStatus((e.target.value || undefined) as DocumentStatus | undefined);
                  setOffset(0);
                }}
              >
                {FILTERS.map((f) => (
                  <option key={f ?? 'all'} value={f ?? ''}>
                    {f ?? 'All'}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {docs.isError && (
            <p className="error" role="alert">
              {docs.error.message}
            </p>
          )}
          {docs.data && docs.data.items.length === 0 && (
            <p className="empty">
              {status ? `No ${status} documents.` : 'No documents yet.'}
              {canWrite && !status && ' Upload a PDF to get started.'}
            </p>
          )}
          {docs.data && docs.data.items.length > 0 && (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">Document</th>
                    <th scope="col">Status</th>
                    <th scope="col" className="num">
                      Pages
                    </th>
                    <th scope="col" className="num">
                      Chunks
                    </th>
                    <th scope="col" className="num">
                      Size
                    </th>
                    <th scope="col">Uploaded</th>
                    <th scope="col">
                      <span className="sr-only">Actions</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {docs.data.items.map((d) => (
                    <DocRow
                      key={d.id}
                      doc={d}
                      canRetry={canWrite}
                      retrying={retry.isPending && retry.variables === d.id}
                      onRetry={() => {
                        retry.mutate(d.id);
                      }}
                      onView={() => {
                        setViewer({ documentId: d.id, filename: d.filename, page: 1 });
                      }}
                    />
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {retry.isError && (
            <p className="error" role="alert">
              Retry failed: {retry.error.message}
            </p>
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
                Previous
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
                Next
              </button>
            </div>
          )}
        </section>
      </div>
      {viewer && (
        <LazyPdfViewer
          target={viewer}
          onClose={() => {
            setViewer(null);
          }}
        />
      )}
    </div>
  );
}

function DocRow({
  doc,
  canRetry,
  retrying,
  onRetry,
  onView,
}: {
  doc: DocumentOut;
  canRetry: boolean;
  retrying: boolean;
  onRetry: () => void;
  onView: () => void;
}) {
  return (
    <tr>
      <td>
        <div className="doc-name truncate" title={doc.filename}>
          {doc.title ?? doc.filename}
        </div>
        {doc.title && <div className="muted small truncate">{doc.filename}</div>}
        {doc.status === 'failed' && doc.error && (
          <div className="error small" title={doc.error}>
            {doc.error}
          </div>
        )}
      </td>
      <td>
        <StatusBadge status={doc.status} />
      </td>
      <td className="num">{doc.page_count ?? '–'}</td>
      <td className="num">{doc.chunk_count ?? '–'}</td>
      <td className="num">{formatBytes(doc.size_bytes)}</td>
      <td title={new Date(doc.created_at).toLocaleString()}>{formatRelative(doc.created_at)}</td>
      <td className="actions">
        <button type="button" className="btn btn-ghost" onClick={onView}>
          View
        </button>
        {doc.status === 'ready' && (
          <Link className="btn btn-ghost" to={`/ask?doc=${doc.id}`}>
            Ask
          </Link>
        )}
        {doc.status === 'failed' && canRetry && (
          <button type="button" className="btn" onClick={onRetry} disabled={retrying}>
            {retrying ? 'Retrying…' : 'Retry'}
          </button>
        )}
      </td>
    </tr>
  );
}
