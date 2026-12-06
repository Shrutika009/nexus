import type { AnswerOut, SourceOut } from '../api/types';
import { splitCitations } from '../lib/citations';
import { pageLabel, sectionPath } from '../lib/format';

export interface Turn {
  id: number;
  question: string;
  state: 'streaming' | 'done' | 'error' | 'cancelled';
  text: string;
  sources: SourceOut[];
  degraded: string | null;
  answer?: AnswerOut;
  error?: string;
}

export function AnswerView({ turn, onCite }: { turn: Turn; onCite: (source: SourceOut) => void }) {
  // The final payload is authoritative: an answer that cited nothing is
  // replaced by an abstention after streaming, so render `answer` once done.
  const text = turn.answer?.answer ?? turn.text;
  const sources = turn.answer?.sources ?? turn.sources;
  const cited = new Set(turn.answer?.cited ?? []);
  const segments = splitCitations(text, sources.length);
  const byIndex = new Map(sources.map((s) => [s.index, s]));
  const t = turn.answer?.timings_ms;

  return (
    <article className="turn" aria-busy={turn.state === 'streaming'}>
      <div className="question">
        <span className="sr-only">You asked: </span>
        {turn.question}
      </div>
      <div className={`answer${turn.answer?.abstained ? ' abstained' : ''}`}>
        {turn.answer?.abstained && <div className="answer-label">No supported answer</div>}
        {segments.length === 0 && turn.state === 'streaming' && (
          <span className="muted">
            {sources.length ? 'Reading the sources…' : 'Searching your documents…'}
          </span>
        )}
        <p className="answer-text">
          {segments.map((seg, i) => {
            if (seg.kind === 'text') return <span key={i}>{seg.text}</span>;
            const src = byIndex.get(seg.n);
            return (
              <button
                key={i}
                type="button"
                className="cite"
                aria-label={`Source ${seg.n}${src ? `: ${src.filename}, ${pageLabel(src.page_start, src.page_end)}` : ''}`}
                title={src ? `${src.filename} · ${pageLabel(src.page_start, src.page_end)}` : ''}
                onClick={() => {
                  if (src) onCite(src);
                }}
              >
                {seg.n}
              </button>
            );
          })}
          {turn.state === 'streaming' && segments.length > 0 && (
            <span className="caret" aria-hidden="true" />
          )}
        </p>
        {turn.state === 'error' && (
          <p className="error" role="alert">
            {turn.error}
          </p>
        )}
        {turn.state === 'cancelled' && <p className="muted small">Stopped.</p>}
        {(turn.degraded ?? turn.answer?.degraded) && (
          <p className="notice small">
            Semantic search was unavailable, so this used keyword search only.
          </p>
        )}
        {turn.answer?.warnings.map((w) => (
          <p key={w} className="muted small">
            {w}
          </p>
        ))}
      </div>
      {sources.length > 0 && (
        <details className="sources" open={turn.state !== 'streaming' && cited.size > 0}>
          <summary>
            {sources.length} source{sources.length === 1 ? '' : 's'}
            {cited.size > 0 && ` · ${cited.size} cited`}
          </summary>
          <ol className="source-list">
            {sources.map((s) => (
              <li key={s.chunk_id} className={cited.has(s.index) ? 'cited' : ''}>
                <button
                  type="button"
                  className="source"
                  onClick={() => {
                    onCite(s);
                  }}
                >
                  <span className="source-n">{s.index}</span>
                  <span className="source-body">
                    <span className="source-title">
                      {s.document_title ?? s.filename}{' '}
                      <span className="muted">· {pageLabel(s.page_start, s.page_end)}</span>
                    </span>
                    {sectionPath(s).length > 0 && (
                      <span className="muted small">{sectionPath(s).join(' › ')}</span>
                    )}
                    <span className="source-snippet">{s.text}</span>
                  </span>
                </button>
              </li>
            ))}
          </ol>
        </details>
      )}
      {t && (
        <p className="timings muted small">
          {t.ttft !== undefined && `First token ${(t.ttft / 1000).toFixed(1)} s · `}
          {t.total !== undefined && `total ${(t.total / 1000).toFixed(1)} s`}
          {turn.answer && ` · ${turn.answer.mode}`}
        </p>
      )}
    </article>
  );
}
