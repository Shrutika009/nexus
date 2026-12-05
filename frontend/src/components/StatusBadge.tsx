import type { DocumentStatus } from '../api/types';
import { ACTIVE_STATUSES } from '../api/types';

const LABEL: Record<DocumentStatus, string> = {
  pending: 'Queued',
  parsing: 'Parsing',
  embedding: 'Embedding',
  ready: 'Ready',
  failed: 'Failed',
};

export function StatusBadge({ status }: { status: DocumentStatus }) {
  const active = ACTIVE_STATUSES.includes(status);
  return (
    <span className={`badge badge-${status}`}>
      {active && <span className="spinner" aria-hidden="true" />}
      {LABEL[status]}
    </span>
  );
}
