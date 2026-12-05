import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';

import { tokens } from '../api/client';
import * as api from '../api/endpoints';
import { AuthContext } from './context';
import type { AuthState } from './context';

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: 'loading' });
  const queryClient = useQueryClient();

  useEffect(() => {
    const lifetime = new AbortController();
    // Resume a session after a reload: the refresh token survives in this tab.
    void (async () => {
      try {
        if (tokens.refreshToken && (await tokens.refresh())) {
          const me = await api.getMe();
          if (!lifetime.signal.aborted) setState({ status: 'authenticated', me });
          return;
        }
      } catch {
        // fall through to signed-out
      }
      if (!lifetime.signal.aborted) setState({ status: 'anonymous' });
    })();
    const off = tokens.onExpired(() => {
      queryClient.clear();
      setState({ status: 'anonymous', reason: 'Your session has ended. Please sign in again.' });
    });
    return () => {
      lifetime.abort();
      off();
    };
  }, [queryClient]);

  const login = useCallback(async (email: string, password: string) => {
    await api.login(email, password);
    setState({ status: 'authenticated', me: await api.getMe() });
  }, []);

  const logout = useCallback(async () => {
    await api.logout();
    queryClient.clear();
    setState({ status: 'anonymous' });
  }, [queryClient]);

  const value = useMemo(() => ({ state, login, logout }), [state, login, logout]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
