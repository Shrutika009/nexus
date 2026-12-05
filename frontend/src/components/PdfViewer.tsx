import 'react-pdf/dist/Page/TextLayer.css';

import { useQuery } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Document, Page, pdfjs } from 'react-pdf';

import { fetchDocumentFile } from '../api/endpoints';
import { escapeHtml, makeMatcher } from '../lib/highlight';

// Must be set in the module that renders <Document> (react-pdf's guidance).
pdfjs.GlobalWorkerOptions.workerSrc = new URL(
  'pdfjs-dist/build/pdf.worker.min.mjs',
  import.meta.url,
).toString();

// Served from our own origin (copied at build time; see vite.config.ts).
const PDF_OPTIONS = {
  standardFontDataUrl: '/pdfjs/standard_fonts/',
  cMapUrl: '/pdfjs/cmaps/',
  cMapPacked: true,
  wasmUrl: '/pdfjs/wasm/',
  // Documents are untrusted input: never let pdf.js compile code with eval.
  isEvalSupported: false,
};

export interface ViewerTarget {
  documentId: string;
  filename: string;
  page: number;
  /** Text of the cited chunk, highlighted where it appears on the page. */
  highlight?: string | undefined;
  /** Shown as the panel's subtitle, e.g. "Source [2] · Protect Software". */
  label?: string | undefined;
}

export function PdfViewer({ target, onClose }: { target: ViewerTarget; onClose: () => void }) {
  const [page, setPage] = useState(target.page);
  // A new citation (even on the same document) jumps to its page. Adjusting
  // state during render, React's pattern for state derived from props.
  const [shown, setShown] = useState(target);
  if (shown !== target) {
    setShown(target);
    setPage(target.page);
  }
  const [pages, setPages] = useState<number | null>(null);
  const [scale, setScale] = useState(1.1);
  const closeRef = useRef<HTMLButtonElement>(null);

  const file = useQuery({
    queryKey: ['document-file', target.documentId],
    queryFn: ({ signal }) => fetchDocumentFile(target.documentId, signal),
    staleTime: Infinity,
    gcTime: 5 * 60_000,
  });

  useEffect(() => {
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
    };
  }, [onClose]);

  const matches = useMemo(
    () => (target.highlight ? makeMatcher(target.highlight) : null),
    [target.highlight],
  );
  // Only highlight on the cited page(s); elsewhere the same phrases are noise.
  const highlightHere = matches && page === target.page;
  const renderText = useCallback(
    ({ str }: { str: string }) =>
      highlightHere && matches(str) ? `<mark>${escapeHtml(str)}</mark>` : escapeHtml(str),
    [highlightHere, matches],
  );

  const go = (n: number) => {
    setPage(Math.min(Math.max(1, n), pages ?? n));
  };

  return (
    <div className="viewer-backdrop" onClick={onClose}>
      <section
        className="viewer"
        role="dialog"
        aria-modal="true"
        aria-label={`${target.filename}, page ${page}`}
        onClick={(e) => {
          e.stopPropagation();
        }}
      >
        <header className="viewer-head">
          <div className="viewer-title">
            <strong>{target.filename}</strong>
            {target.label && <span className="muted">{target.label}</span>}
          </div>
          <div className="viewer-controls">
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => {
                go(page - 1);
              }}
              disabled={page <= 1}
              aria-label="Previous page"
            >
              ‹
            </button>
            <label className="page-input">
              <span className="sr-only">Page</span>
              <input
                type="number"
                min={1}
                max={pages ?? undefined}
                value={page}
                onChange={(e) => {
                  go(Number(e.target.value) || 1);
                }}
              />
              <span className="muted">/ {pages ?? '…'}</span>
            </label>
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => {
                go(page + 1);
              }}
              disabled={pages !== null && page >= pages}
              aria-label="Next page"
            >
              ›
            </button>
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => {
                setScale((s) => Math.max(0.5, s - 0.2));
              }}
              aria-label="Zoom out"
            >
              −
            </button>
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => {
                setScale((s) => Math.min(3, s + 0.2));
              }}
              aria-label="Zoom in"
            >
              +
            </button>
            <button ref={closeRef} type="button" className="btn" onClick={onClose}>
              Close
            </button>
          </div>
        </header>
        <div className="viewer-body">
          {file.isPending && <p className="muted center">Loading document…</p>}
          {file.isError && (
            <p className="error center" role="alert">
              Could not load the document: {file.error.message}
            </p>
          )}
          {file.data && (
            <Document
              file={file.data}
              options={PDF_OPTIONS}
              onLoadSuccess={({ numPages }) => {
                setPages(numPages);
              }}
              loading={<p className="muted center">Rendering…</p>}
              error={<p className="error center">This PDF could not be rendered.</p>}
            >
              <Page
                pageNumber={page}
                scale={scale}
                renderAnnotationLayer={false}
                customTextRenderer={renderText}
              />
            </Document>
          )}
        </div>
      </section>
    </div>
  );
}
