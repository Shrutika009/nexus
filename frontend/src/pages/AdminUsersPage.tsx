import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import type { SubmitEvent } from 'react';

import { createUser, listUsers, revokeSessions, updateUser } from '../api/endpoints';
import type { Role, UserOut } from '../api/types';
import { useMe } from '../auth/context';
import { formatRelative } from '../lib/format';

const ROLES: Role[] = ['viewer', 'member', 'admin'];

export function AdminUsersPage() {
  const me = useMe();
  const queryClient = useQueryClient();
  const users = useQuery({ queryKey: ['admin-users'], queryFn: () => listUsers() });
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  const done = (text: string) => {
    setNotice({ kind: 'ok', text });
    void queryClient.invalidateQueries({ queryKey: ['admin-users'] });
  };
  const failed = (err: Error) => {
    setNotice({ kind: 'error', text: err.message });
  };

  const update = useMutation({
    mutationFn: (v: { user: UserOut; body: { role?: Role; is_active?: boolean } }) =>
      updateUser(v.user.id, v.body),
    onSuccess: (u) => {
      done(`Updated ${u.email}.`);
    },
    onError: failed,
  });
  const revoke = useMutation({
    mutationFn: (u: UserOut) => revokeSessions(u.id).then(() => u),
    onSuccess: (u) => {
      done(`Signed ${u.email} out everywhere.`);
    },
    onError: failed,
  });

  return (
    <div>
      <div className="page-head">
        <h1>Users</h1>
        <p className="muted">
          People in your organization. Viewers can read and ask; members can also upload; admins can
          also manage users and read the audit log.
        </p>
      </div>
      <div className="admin-grid">
        <section className="card" aria-labelledby="users-title">
          <h2 id="users-title">
            Members <span className="muted">({users.data?.total ?? 0})</span>
          </h2>
          {notice && (
            <p className={notice.kind === 'error' ? 'error' : 'success'} role="status">
              {notice.text}
            </p>
          )}
          {users.isError && <p className="error">{users.error.message}</p>}
          {users.data && (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">Email</th>
                    <th scope="col">Role</th>
                    <th scope="col">Status</th>
                    <th scope="col">Last sign-in</th>
                    <th scope="col">
                      <span className="sr-only">Actions</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {users.data.items.map((u) => {
                    const self = u.id === me.user_id;
                    return (
                      <tr key={u.id} className={u.is_active ? '' : 'inactive'}>
                        <td>
                          {u.email} {self && <span className="muted small">(you)</span>}
                        </td>
                        <td>
                          <select
                            aria-label={`Role for ${u.email}`}
                            value={u.role}
                            disabled={self || update.isPending}
                            title={self ? 'You cannot change your own role' : undefined}
                            onChange={(e) => {
                              update.mutate({ user: u, body: { role: e.target.value as Role } });
                            }}
                          >
                            {ROLES.map((r) => (
                              <option key={r} value={r}>
                                {r}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>{u.is_active ? 'Active' : 'Deactivated'}</td>
                        <td>{u.last_login_at ? formatRelative(u.last_login_at) : 'Never'}</td>
                        <td className="actions">
                          {!self && (
                            <button
                              type="button"
                              className="btn btn-ghost"
                              disabled={update.isPending}
                              onClick={() => {
                                update.mutate({ user: u, body: { is_active: !u.is_active } });
                              }}
                            >
                              {u.is_active ? 'Deactivate' : 'Reactivate'}
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn btn-ghost"
                            disabled={revoke.isPending}
                            onClick={() => {
                              revoke.mutate(u);
                            }}
                          >
                            Sign out everywhere
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
        <NewUserForm
          onCreated={(u) => {
            done(`Added ${u.email} as ${u.role}.`);
          }}
        />
      </div>
    </div>
  );
}

function NewUserForm({ onCreated }: { onCreated: (u: UserOut) => void }) {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState<Role>('member');
  const create = useMutation({
    mutationFn: createUser,
    onSuccess: (u) => {
      setEmail('');
      setPassword('');
      onCreated(u);
    },
  });

  const submit = (e: SubmitEvent) => {
    e.preventDefault();
    create.mutate({ email, password, role });
  };

  return (
    <form className="card form" onSubmit={submit} aria-labelledby="new-user-title">
      <h2 id="new-user-title">Add a user</h2>
      <label className="field">
        <span>Email</span>
        <input
          type="email"
          required
          autoComplete="off"
          value={email}
          onChange={(e) => {
            setEmail(e.target.value);
          }}
        />
      </label>
      <label className="field">
        <span>Initial password</span>
        <input
          type="password"
          required
          minLength={12}
          autoComplete="new-password"
          value={password}
          onChange={(e) => {
            setPassword(e.target.value);
          }}
        />
        <span className="muted small">At least 12 characters. Share it with them securely.</span>
      </label>
      <label className="field">
        <span>Role</span>
        <select
          value={role}
          onChange={(e) => {
            setRole(e.target.value as Role);
          }}
        >
          {ROLES.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
      </label>
      {create.isError && (
        <p className="error" role="alert">
          {create.error.message}
        </p>
      )}
      <button type="submit" className="btn btn-primary" disabled={create.isPending}>
        {create.isPending ? 'Adding…' : 'Add user'}
      </button>
    </form>
  );
}
