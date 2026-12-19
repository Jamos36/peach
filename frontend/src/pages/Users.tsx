// Account administration (21B, admin.users): list accounts (never secrets), create, change roles under D-013,
// one-time password reset, disable/enable and end sessions. The server enforces every rule and audits each change.
import { useState, type FormEvent } from "react";
import { api, describeError, type Account, type Role } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, ErrorText, Page } from "../components/ui";

const ROLES: { id: Role; label: string }[] = [
  { id: "admin", label: "Admin" },
  { id: "analyst", label: "Analyst" },
  { id: "alert_reviewer", label: "Alert reviewer" },
  { id: "approver", label: "Approver" },
];

const EXPLAIN: Record<string, string> = {
  role_conflict: "Role combination not allowed: an approver holds no other role, and admin and analyst are separate accounts.",
  last_admin: "The last active admin keeps the admin role and stays enabled.",
  cannot_disable_self: "You cannot disable your own account.",
  username_taken: "That username already exists.",
};

type Err = ReturnType<typeof describeError>;

function Problem({ error }: { error: Err | null }) {
  if (!error) return null;
  return (
    <p className="error-text" role="alert">
      {EXPLAIN[error.code] ?? <ErrorText error={error} />}
    </p>
  );
}

function RolePicker({ name, value, onChange }: { name: string; value: Role[]; onChange: (roles: Role[]) => void }) {
  return (
    <fieldset className="field">
      <legend>Roles for {name}</legend>
      {ROLES.map((r) => (
        <label key={r.id} className="checkbox">
          <input type="checkbox" checked={value.includes(r.id)}
                 onChange={(e) => onChange(e.target.checked ? [...value, r.id] : value.filter((x) => x !== r.id))} />{" "}
          {r.label}
        </label>
      ))}
    </fieldset>
  );
}

function useAction(onDone: () => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Err | null>(null);
  const [note, setNote] = useState<string | null>(null);
  async function run(fn: () => Promise<unknown>, done: string) {
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      await fn();
      setNote(done);
      onDone();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }
  return { busy, error, note, run };
}

function Manage({ account: a, onChanged }: { account: Account; onChanged: () => void }) {
  const [roles, setRoles] = useState<Role[]>(a.roles);
  const [password, setPassword] = useState("");
  const act = useAction(onChanged);
  const pwId = `pw-${a.user_id}`;
  return (
    <details>
      <summary>Manage {a.username}</summary>
      <div className="panel form">
        <form onSubmit={(e: FormEvent) => { e.preventDefault(); act.run(() => api.setUserRoles(a.user_id, roles), "Roles saved."); }}>
          <RolePicker name={a.username} value={roles} onChange={setRoles} />
          <button type="submit" className="button" disabled={act.busy || roles.length === 0}>Save roles</button>
        </form>
        <form onSubmit={(e: FormEvent) => {
          e.preventDefault();
          const value = password;
          setPassword("");
          act.run(() => api.resetPassword(a.user_id, value), "One-time password set. The user must change it at the next sign-in.");
        }}>
          <div className="field">
            <label htmlFor={pwId}>One-time password for {a.username} (12 characters or more)</label>
            <input id={pwId} type="password" autoComplete="new-password" minLength={12} maxLength={256} required
                   value={password} onChange={(e) => setPassword(e.target.value)} />
          </div>
          <button type="submit" className="button" disabled={act.busy}>Reset password</button>
        </form>
        <div className="form-actions">
          {a.disabled
            ? <button type="button" className="button" disabled={act.busy}
                      onClick={() => act.run(() => api.enableUser(a.user_id), "Account enabled.")}>Enable {a.username}</button>
            : <button type="button" className="button" disabled={act.busy}
                      onClick={() => act.run(() => api.disableUser(a.user_id), "Account disabled; its sessions ended.")}>Disable {a.username}</button>}
          <button type="button" className="button" disabled={act.busy}
                  onClick={() => act.run(() => api.revokeSessions(a.user_id), "Sessions ended.")}>End sessions of {a.username}</button>
        </div>
        {act.note && <p role="status">{act.note}</p>}
        <Problem error={act.error} />
      </div>
    </details>
  );
}

function NewAccount({ onCreated }: { onCreated: () => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [roles, setRoles] = useState<Role[]>([]);
  // Cleared after a creation so the next account never inherits the previous one's username or roles.
  const act = useAction(() => {
    setUsername("");
    setRoles([]);
    onCreated();
  });
  return (
    <form className="panel form" onSubmit={(e: FormEvent) => {
      e.preventDefault();
      const value = password;
      setPassword("");
      act.run(() => api.createUser(username, value, roles), "Account created.");
    }}>
      <h2>New account</h2>
      <div className="field">
        <label htmlFor="new-user">Username</label>
        <input id="new-user" required maxLength={64} pattern="[A-Za-z0-9_.\-]+" value={username}
               onChange={(e) => setUsername(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="new-pass">Initial password (12 characters or more)</label>
        <input id="new-pass" type="password" autoComplete="new-password" minLength={12} maxLength={256} required
               value={password} onChange={(e) => setPassword(e.target.value)} />
      </div>
      <RolePicker name="the new account" value={roles} onChange={setRoles} />
      <button type="submit" className="button button-primary" disabled={act.busy || roles.length === 0}>Create account</button>
      {act.note && <p role="status">{act.note}</p>}
      <Problem error={act.error} />
    </form>
  );
}

export function Users() {
  const [accounts, reload] = useLoad(api.users);
  const columns: Column<Account>[] = [
    { key: "username", header: "Username", value: (a) => a.username },
    { key: "roles", header: "Roles", value: (a) => a.roles.join(", ") },
    { key: "status", header: "Status", value: (a) => (a.disabled ? "disabled" : "active"),
      render: (a) => (
        <>
          {a.disabled ? <Chip tone="off">Disabled</Chip> : <Chip tone="ok">Active</Chip>}{" "}
          {a.must_change_password && <Chip tone="warn">Must change password</Chip>}
        </>
      ) },
    { key: "sessions", header: "Active sessions", value: (a) => a.active_sessions, numeric: true },
    { key: "manage", header: "Manage", value: () => null,
      render: (a) => <Manage key={`${a.user_id}-${a.roles.join()}-${a.disabled}`} account={a} onChanged={reload} /> },
  ];
  return (
    <Page title="Users">
      <p className="lede">
        Local accounts. Role changes apply on the user's next request; disabling an account or resetting its password
        ends its sessions at once. Passwords are never shown.
      </p>
      <Result load={accounts} retry={reload}>
        {(rows) => (
          <DataTable caption="Accounts" columns={columns} rows={rows} rowKey={(a) => a.user_id}
                     empty={<p>No accounts yet. Create one below.</p>} />
        )}
      </Result>
      <NewAccount onCreated={reload} />
    </Page>
  );
}

/** Shown instead of the application after an admin password reset, until the user chooses a new password. */
export function ChangePassword({ onDone }: { onDone: () => void }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Err | null>(null);
  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.changePassword(current, next);
      onDone();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setCurrent("");
      setNext("");
      setBusy(false);
    }
  }
  return (
    <Page title="Choose a new password">
      <p className="lede">An admin set a one-time password for this account. Choose your own to continue.</p>
      <form className="panel form narrow" onSubmit={submit}>
        <div className="field">
          <label htmlFor="pw-current">One-time password</label>
          <input id="pw-current" type="password" autoComplete="current-password" required value={current}
                 onChange={(e) => setCurrent(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="pw-new">New password (12 characters or more)</label>
          <input id="pw-new" type="password" autoComplete="new-password" minLength={12} maxLength={256} required
                 value={next} onChange={(e) => setNext(e.target.value)} />
        </div>
        {error && (
          <p className="error-text" role="alert">
            {error.code === "invalid_credentials" ? "The one-time password is incorrect."
              : error.code === "password_unchanged" ? "Choose a password different from the one-time password."
              : <ErrorText error={error} />}
          </p>
        )}
        <div className="form-actions">
          <button type="submit" className="button button-primary" disabled={busy}>Save password</button>
        </div>
      </form>
    </Page>
  );
}
