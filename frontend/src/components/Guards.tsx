import { Link, Outlet } from 'react-router';

import type { Role } from '../api/types';
import { hasRole, useAuth, useMe } from '../auth/context';
import { LoginPage } from '../pages/LoginPage';

/** Signed out: show sign-in in place, so the URL (e.g. a deep link) survives. */
export function RequireAuth() {
  const { state } = useAuth();
  if (state.status === 'loading') {
    return (
      <div className="splash" role="status">
        Loading…
      </div>
    );
  }
  if (state.status === 'anonymous') return <LoginPage notice={state.reason} />;
  return <Outlet />;
}

export function RequireRole({ role }: { role: Role }) {
  const me = useMe();
  if (!hasRole(me, role)) {
    return (
      <div className="card empty">
        <h1>Not available</h1>
        <p className="muted">
          This page needs the {role} role; you are a {me.role}.
        </p>
      </div>
    );
  }
  return <Outlet />;
}

export function NotFound() {
  return (
    <div className="card empty">
      <h1>Page not found</h1>
      <Link to="/ask">Go to Ask</Link>
    </div>
  );
}
