import { Navigate, createBrowserRouter } from 'react-router';
import type { RouteObject } from 'react-router';

import { RouteError } from './components/ErrorBoundary';
import { NotFound, RequireAuth, RequireRole } from './components/Guards';
import { Layout } from './components/Layout';
import { AskPage } from './pages/AskPage';
import { LibraryPage } from './pages/LibraryPage';

export const routes: RouteObject[] = [
  {
    element: <RequireAuth />,
    errorElement: <RouteError />,
    children: [
      {
        element: <Layout />,
        children: [
          { index: true, element: <Navigate to="/ask" replace /> },
          { path: 'ask', element: <AskPage /> },
          { path: 'library', element: <LibraryPage /> },
          {
            path: 'admin',
            element: <RequireRole role="admin" />,
            children: [
              {
                path: 'users',
                lazy: async () => ({
                  Component: (await import('./pages/AdminUsersPage')).AdminUsersPage,
                }),
              },
              {
                path: 'audit',
                lazy: async () => ({
                  Component: (await import('./pages/AdminAuditPage')).AdminAuditPage,
                }),
              },
            ],
          },
          { path: '*', element: <NotFound /> },
        ],
      },
    ],
  },
];

export const createRouter = () => createBrowserRouter(routes);
