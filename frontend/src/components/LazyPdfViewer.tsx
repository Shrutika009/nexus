import { Suspense, lazy } from 'react';

import { ErrorBoundary } from './ErrorBoundary';
import type { ViewerTarget } from './PdfViewer';

// pdf.js is most of the bundle; load it the first time a document is opened.
const PdfViewer = lazy(() => import('./PdfViewer').then((m) => ({ default: m.PdfViewer })));

export function LazyPdfViewer(props: { target: ViewerTarget; onClose: () => void }) {
  return (
    <Suspense
      fallback={
        <div className="viewer-backdrop">
          <section className="viewer" aria-busy="true">
            <p className="muted center">Opening viewer…</p>
          </section>
        </div>
      }
    >
      <ErrorBoundary
        fallback={(error) => (
          <div className="viewer-backdrop" onClick={props.onClose}>
            <section className="viewer" role="alertdialog" aria-label="Viewer error">
              <header className="viewer-head">
                <strong>{props.target.filename}</strong>
                <button type="button" className="btn" onClick={props.onClose}>
                  Close
                </button>
              </header>
              <p className="error center" role="alert">
                The document viewer failed: {error.message}
              </p>
            </section>
          </div>
        )}
      >
        <PdfViewer {...props} />
      </ErrorBoundary>
    </Suspense>
  );
}
