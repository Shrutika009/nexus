import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import type { KeyboardEvent, SubmitEvent } from 'react';
import { useSearchParams } from 'react-router';

import { listDocuments, streamAnswer } from '../api/endpoints';
import type { SourceOut } from '../api/types';
import { AnswerView } from '../components/AnswerView';
import type { Turn } from '../components/AnswerView';
import { LazyPdfViewer } from '../components/LazyPdfViewer';
import type { ViewerTarget } from '../components/PdfViewer';
import { pageLabel } from '../lib/format';

export function AskPage() {
  const [params, setParams] = useSearchParams();
  const scoped = params.getAll('doc');
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState('');
  const [viewer, setViewer] = useState<ViewerTarget | null>(null);
  const controller = useRef<AbortController | null>(null);
  const nextId = useRef(0);
  const endRef = useRef<HTMLDivElement>(null);

  const ready = useQuery({
    queryKey: ['documents', { status: 'ready', offset: 0, picker: true }],
    queryFn: () => listDocuments({ limit: 100, offset: 0, status: 'ready' }),
  });

  const streaming = turns.at(-1)?.state === 'streaming';

  // Abort an in-flight answer when leaving the page.
  useEffect(() => () => controller.current?.abort(), []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: 'end' });
  }, [turns]);

  const update = (id: number, f: (t: Turn) => Turn) => {
    setTurns((all) => all.map((t) => (t.id === id ? f(t) : t)));
  };

  const ask = async (question: string) => {
    const id = nextId.current++;
    const ac = new AbortController();
    controller.current = ac;
    setTurns((all) => [
      ...all,
      { id, question, state: 'streaming', text: '', sources: [], degraded: null },
    ]);
    try {
      for await (const ev of streamAnswer(question, { documentIds: scoped, signal: ac.signal })) {
        switch (ev.type) {
          case 'meta':
            update(id, (t) => ({ ...t, sources: ev.sources, degraded: ev.degraded }));
            break;
          case 'delta':
            update(id, (t) => ({ ...t, text: t.text + ev.text }));
            break;
          case 'done':
            update(id, (t) => ({ ...t, state: 'done', answer: ev.answer }));
            break;
          case 'error':
            update(id, (t) => ({ ...t, state: 'error', error: ev.detail }));
            break;
        }
      }
      update(id, (t) => (t.state === 'streaming' ? { ...t, state: 'done' } : t));
    } catch (err) {
      if (ac.signal.aborted) {
        update(id, (t) => ({ ...t, state: 'cancelled' }));
      } else {
        const message = err instanceof Error ? err.message : 'Something went wrong';
        update(id, (t) => ({ ...t, state: 'error', error: message }));
      }
    }
  };

  const submit = (e?: SubmitEvent) => {
    e?.preventDefault();
    const q = draft.trim();
    if (!q || streaming) return;
    setDraft('');
    void ask(q);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      submit();
    }
  };

  const openSource = (s: SourceOut) => {
    setViewer({
      documentId: s.document_id,
      filename: s.document_title ?? s.filename,
      page: s.page_start,
      highlight: s.text,
      label: `Source [${s.index}] · ${pageLabel(s.page_start, s.page_end)}${
        s.heading_path.length ? ` · ${s.heading_path.at(-1) ?? ''}` : ''
      }`,
    });
  };

  const readyDocs = ready.data?.items ?? [];
  const scopeNames = scoped
    .map((id) => readyDocs.find((d) => d.id === id))
    .filter((d) => d !== undefined)
    .map((d) => d.title ?? d.filename);

  return (
    <div className="ask">
      <div className="conversation" aria-live="polite">
        {turns.length === 0 && (
          <div className="empty-state">
            <h1>Ask your documents</h1>
            <p className="muted">
              Answers cite numbered sources. Click a citation to open the PDF at that page, with the
              passage highlighted. If the documents don&apos;t support an answer, NEXUS says so
              instead of guessing.
            </p>
            {ready.data && readyDocs.length === 0 && (
              <p className="notice">No documents are ready yet. Upload some in the Library.</p>
            )}
          </div>
        )}
        {turns.map((t) => (
          <AnswerView key={t.id} turn={t} onCite={openSource} />
        ))}
        <div ref={endRef} />
      </div>

      <form className="composer card" onSubmit={submit}>
        <div className="scope">
          <label className="inline-field">
            <span>Search in</span>
            <select
              value={scoped.length === 1 ? scoped[0] : scoped.length > 1 ? 'multi' : ''}
              onChange={(e) => {
                const v = e.target.value;
                setParams(v && v !== 'multi' ? { doc: v } : {});
              }}
            >
              <option value="">All documents</option>
              {scoped.length > 1 && <option value="multi">{scopeNames.join(', ')}</option>}
              {readyDocs.map((d) => (
                <option key={d.id} value={d.id}>
                  {d.title ?? d.filename}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="composer-row">
          <label className="sr-only" htmlFor="question">
            Question
          </label>
          <textarea
            id="question"
            rows={2}
            placeholder="Ask a question about your documents…"
            value={draft}
            maxLength={2000}
            onChange={(e) => {
              setDraft(e.target.value);
            }}
            onKeyDown={onKeyDown}
          />
          {streaming ? (
            <button
              type="button"
              className="btn"
              onClick={() => {
                controller.current?.abort();
              }}
            >
              Stop
            </button>
          ) : (
            <button type="submit" className="btn btn-primary" disabled={!draft.trim()}>
              Ask
            </button>
          )}
        </div>
      </form>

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
