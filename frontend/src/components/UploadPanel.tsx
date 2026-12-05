import { useQueryClient } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import type { DragEvent } from 'react';

import { ApiError } from '../api/client';
import { uploadDocument } from '../api/endpoints';
import { formatBytes } from '../lib/format';

// The API's default NEXUS_MAX_UPLOAD_BYTES. The server enforces the real limit
// (413); this only saves a pointless upload of an obviously oversized file.
const MAX_BYTES = 50 * 1024 * 1024;

interface Item {
  id: number;
  name: string;
  size: number;
  progress: number;
  state: 'uploading' | 'queued' | 'duplicate' | 'error';
  message?: string;
}

export function UploadPanel() {
  const [items, setItems] = useState<Item[]>([]);
  const [dragging, setDragging] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const nextId = useRef(0);
  const queryClient = useQueryClient();

  const patch = (id: number, p: Partial<Item>) => {
    setItems((all) => all.map((it) => (it.id === id ? { ...it, ...p } : it)));
  };

  const upload = async (file: File) => {
    const id = nextId.current++;
    const base: Item = { id, name: file.name, size: file.size, progress: 0, state: 'uploading' };
    if (!file.name.toLowerCase().endsWith('.pdf') && file.type !== 'application/pdf') {
      setItems((all) => [
        { ...base, state: 'error', message: 'Only PDF files are supported' },
        ...all,
      ]);
      return;
    }
    if (file.size > MAX_BYTES) {
      setItems((all) => [
        { ...base, state: 'error', message: `Larger than ${formatBytes(MAX_BYTES)}` },
        ...all,
      ]);
      return;
    }
    setItems((all) => [base, ...all]);
    try {
      const { duplicate } = await uploadDocument(file, (f) => {
        patch(id, { progress: f });
      });
      patch(id, {
        progress: 1,
        state: duplicate ? 'duplicate' : 'queued',
        message: duplicate ? 'Already in the library' : 'Uploaded',
      });
    } catch (err) {
      patch(id, {
        state: 'error',
        message: err instanceof ApiError || err instanceof Error ? err.message : 'Upload failed',
      });
    } finally {
      void queryClient.invalidateQueries({ queryKey: ['documents'] });
    }
  };

  const onFiles = (files: FileList | null) => {
    if (!files) return;
    for (const f of Array.from(files)) void upload(f);
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    onFiles(e.dataTransfer.files);
  };

  return (
    <section className="card upload" aria-labelledby="upload-title">
      <h2 id="upload-title">Upload</h2>
      <div
        className={`dropzone${dragging ? ' dragging' : ''}`}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => {
          setDragging(false);
        }}
        onDrop={onDrop}
      >
        <p>
          Drop PDFs here or{' '}
          <button
            type="button"
            className="link"
            onClick={() => {
              input.current?.click();
            }}
          >
            choose files
          </button>
        </p>
        <p className="muted small">Up to {formatBytes(MAX_BYTES)} each. Duplicates are detected.</p>
        <input
          ref={input}
          type="file"
          accept="application/pdf,.pdf"
          multiple
          hidden
          data-testid="file-input"
          onChange={(e) => {
            onFiles(e.target.files);
            e.target.value = '';
          }}
        />
      </div>
      {items.length > 0 && (
        <ul className="upload-list" aria-live="polite">
          {items.map((it) => (
            <li key={it.id} className={`upload-item upload-${it.state}`}>
              <div className="upload-row">
                <span className="truncate" title={it.name}>
                  {it.name}
                </span>
                <span className="muted small">{formatBytes(it.size)}</span>
              </div>
              {it.state === 'uploading' ? (
                <progress value={it.progress} max={1} aria-label={`Uploading ${it.name}`} />
              ) : (
                <span className={`small ${it.state === 'error' ? 'error' : 'muted'}`}>
                  {it.message}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
