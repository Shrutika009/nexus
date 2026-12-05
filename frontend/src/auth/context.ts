import { createContext, useContext } from 'react';

import type { Me, Role } from '../api/types';

export type AuthState =
  | { status: 'loading' }
  | { status: 'anonymous'; reason?: string }
  | { status: 'authenticated'; me: Me };

export interface AuthValue {
  state: AuthState;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

export const AuthContext = createContext<AuthValue | null>(null);

const RANK: Record<Role, number> = { viewer: 0, member: 1, admin: 2 };

/** Mirrors the API's role check, only to decide what to *show*. The API
 * enforces every permission itself (docs/permissions.md). */
export function hasRole(me: Me, needed: Role): boolean {
  return RANK[me.role] >= RANK[needed];
}

export function useAuth(): AuthValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>');
  return ctx;
}

/** The signed-in user; only for components rendered behind the auth guard. */
export function useMe(): Me {
  const { state } = useAuth();
  if (state.status !== 'authenticated') throw new Error('useMe outside an authenticated route');
  return state.me;
}
