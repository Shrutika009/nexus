import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { RouterProvider, createMemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';

import type { AnswerOut, Me, SourceOut } from '../api/types';
import { routes } from '../App';
import { AuthContext } from '../auth/context';
import type { AuthValue } from '../auth/context';
import { AnswerView } from './AnswerView';
import { ErrorBoundary } from './ErrorBoundary';
import type { Turn } from './AnswerView';

const source = (index: number, page: number): SourceOut => ({
  index,
  chunk_id: `c${index}`,
  document_id: 'd1',
  filename: 'ssdf.pdf',
  document_title: 'Secure Software Development Framework',
  page_start: page,
  page_end: page,
  heading_path: ['Protect Software (PS)'],
  text: `Passage ${index}`,
});

const turn = (over: Partial<Turn>): Turn => ({
  id: 1,
  question: 'How is code protected?',
  state: 'done',
  text: '',
  sources: [source(1, 18), source(2, 19)],
  degraded: null,
  ...over,
});

const answer = (over: Partial<AnswerOut>): AnswerOut => ({
  answer: '',
  abstained: false,
  cited: [],
  sources: [source(1, 18), source(2, 19)],
  mode: 'hybrid',
  degraded: null,
  warnings: [],
  timings_ms: { ttft: 900, total: 4200 },
  ...over,
});

describe('AnswerView', () => {
  it('renders citations as buttons that open the cited source', async () => {
    const onCite = vi.fn();
    render(
      <AnswerView
        turn={turn({
          answer: answer({ answer: 'Restrict access [1] and sign code [2].', cited: [1, 2] }),
        })}
        onCite={onCite}
      />,
    );

    await userEvent.click(screen.getByRole('button', { name: /Source 2: ssdf\.pdf, p\. 19/ }));

    expect(onCite).toHaveBeenCalledWith(expect.objectContaining({ index: 2, page_start: 19 }));
    expect(screen.getByText(/First token 0\.9 s/)).toBeInTheDocument();
  });

  it('shows the final answer, not the streamed text, once done', () => {
    // The API replaces an uncited answer with an abstention after streaming.
    render(
      <AnswerView
        turn={turn({
          text: 'Probably yes.',
          answer: answer({ answer: "I don't know based on these documents.", abstained: true }),
        })}
        onCite={vi.fn()}
      />,
    );
    expect(screen.queryByText('Probably yes.')).not.toBeInTheDocument();
    expect(screen.getByText('No supported answer')).toBeInTheDocument();
  });

  it('says when retrieval degraded to keyword search', () => {
    render(
      <AnswerView
        turn={turn({ state: 'streaming', degraded: 'embedding down' })}
        onCite={vi.fn()}
      />,
    );
    expect(screen.getByText(/keyword search only/)).toBeInTheDocument();
  });
});

function renderAs(role: Me['role'], path: string) {
  const me: Me = {
    user_id: 'u',
    email: `${role}@example.com`,
    org_id: 'o',
    role,
    authenticated_by: 'access-token',
  };
  const auth: AuthValue = {
    state: { status: 'authenticated', me },
    login: vi.fn(),
    logout: vi.fn(),
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.stubGlobal(
    'fetch',
    vi.fn(() => new Promise(() => undefined)),
  ); // never resolves
  render(
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={auth}>
        <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path] })} />
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
}

describe('role-aware navigation', () => {
  it('shows admin screens only to admins', () => {
    renderAs('admin', '/ask');
    expect(screen.getByRole('link', { name: 'Audit log' })).toBeInTheDocument();
  });

  it('hides admin links from members and refuses the admin route', async () => {
    renderAs('member', '/admin/users');
    expect(await screen.findByText(/needs the admin role/)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Users' })).not.toBeInTheDocument();
  });

  it('hides upload from viewers', () => {
    renderAs('viewer', '/library');
    expect(screen.queryByRole('heading', { name: 'Upload' })).not.toBeInTheDocument();
  });
});

describe('ErrorBoundary', () => {
  it('contains a crash to its subtree', () => {
    const Boom = () => {
      throw new Error('worker failed');
    };
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    render(
      <div>
        <p>still here</p>
        <ErrorBoundary fallback={(e) => <p role="alert">{e.message}</p>}>
          <Boom />
        </ErrorBoundary>
      </div>,
    );
    expect(screen.getByRole('alert')).toHaveTextContent('worker failed');
    expect(screen.getByText('still here')).toBeInTheDocument();
    vi.restoreAllMocks();
  });
});
