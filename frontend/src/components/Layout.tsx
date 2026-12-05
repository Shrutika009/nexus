import { NavLink, Outlet } from 'react-router';

import { hasRole, useAuth, useMe } from '../auth/context';

export function Layout() {
  const me = useMe();
  const { logout } = useAuth();
  return (
    <div className="shell">
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <div className="brand" aria-label="NEXUS">
          <span className="brand-mark" aria-hidden="true" />
          NEXUS
        </div>
        <nav aria-label="Main" className="nav">
          <NavLink to="/ask">Ask</NavLink>
          <NavLink to="/library">Library</NavLink>
          {hasRole(me, 'admin') && (
            <>
              <NavLink to="/admin/users">Users</NavLink>
              <NavLink to="/admin/audit">Audit log</NavLink>
            </>
          )}
        </nav>
        <div className="account">
          <span className="account-email" title={me.email ?? ''}>
            {me.email}
          </span>
          <span className={`role role-${me.role}`}>{me.role}</span>
          <button
            type="button"
            className="btn btn-ghost"
            onClick={() => {
              void logout();
            }}
          >
            Sign out
          </button>
        </div>
      </header>
      <main id="main" className="main" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
