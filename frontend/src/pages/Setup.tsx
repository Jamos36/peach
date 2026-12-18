import { useState, type FormEvent } from "react";
import { Link } from "react-router";
import { api, describeError } from "../api/client";
import { ErrorText, Page } from "../components/ui";

const MIN_PASSWORD = 12; // backend NewPassword min_length
const TOKEN_COMMAND = "docker compose exec argus cat /var/argus/state/setup-token";

/** Shown while the server answers `setup_required`: create the first administrator from the server host. */
export function SetupRequired({ onDone }: { onDone: () => void }) {
  const [token, setToken] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const [created, setCreated] = useState<string | null>(null);

  const mismatch = confirm.length > 0 && confirm !== password;

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (password.length < MIN_PASSWORD || password !== confirm) return;
    setBusy(true);
    setError(null);
    try {
      setCreated((await api.setupAdmin(username, password, token.trim())).username);
    } catch (err) {
      const d = describeError(err);
      if (d.code === "already_configured") return onDone();
      setError(d);
    } finally {
      setPassword("");
      setConfirm("");
      setBusy(false);
    }
  }

  if (created)
    return (
      <Page title="Administrator created">
        <section className="panel">
          <p>The administrator account <strong>{created}</strong> exists. Sign in with it to configure sources and settings.</p>
          <p><button type="button" className="button button-primary" onClick={onDone}>Continue to sign in</button></p>
        </section>
      </Page>
    );

  const remote = error?.code === "setup_local_only";
  return (
    <Page title="Setup required">
      <section className="panel">
        <p>This ARGUS server has no administrator yet. Until one exists it answers only setup and health requests.</p>
        {remote ? (
          <div className="callout" role="alert">
            <h2>This browser cannot create the first administrator</h2>
            <p>
              The server accepts the first administrator only from the local operator, so remote browsers are
              refused (<code className="error-code">setup_local_only</code>).
            </p>
            <ol className="numbered">
              <li>Open ARGUS in a browser running on the server host itself, or run setup inside the container.</li>
              <li>If the operator connects through a port mapping, Ops can list that host-side address in <code>ARGUS_SETUP_CLIENTS</code> and restart ARGUS.</li>
              <li>Create the administrator there, then sign in here.</li>
            </ol>
            <p><button type="button" className="button" onClick={onDone}>Check again</button></p>
          </div>
        ) : (
          <form className="form narrow" onSubmit={submit}>
            <h2>Create the first administrator</h2>
            <p className="muted">Works only from a browser on the server host.</p>
            <div className="field">
              <label htmlFor="setup-token">Setup token</label>
              <input id="setup-token" autoComplete="off" spellCheck={false} required maxLength={200}
                     aria-describedby="setup-token-hint" value={token} onChange={(e) => setToken(e.target.value)} />
              <span id="setup-token-hint" className="hint">
                The server writes a one-time token when it starts without an administrator. Read it on the server
                with <code>{TOKEN_COMMAND}</code> (or from <code>setup-token</code> in the state directory). It is
                deleted once the administrator exists; restarting the server writes a new one.
              </span>
            </div>
            <div className="field">
              <label htmlFor="setup-user">Username</label>
              <input id="setup-user" autoComplete="username" required pattern="[A-Za-z0-9_.\-]+" maxLength={64}
                     aria-describedby="setup-user-hint" value={username} onChange={(e) => setUsername(e.target.value)} />
              <span id="setup-user-hint" className="hint">Letters, digits, dot, dash and underscore.</span>
            </div>
            <div className="field">
              <label htmlFor="setup-pass">Password</label>
              <input id="setup-pass" type="password" autoComplete="new-password" required minLength={MIN_PASSWORD}
                     maxLength={256} aria-describedby="setup-pass-hint" value={password}
                     onChange={(e) => setPassword(e.target.value)} />
              <span id="setup-pass-hint" className="hint">At least {MIN_PASSWORD} characters.</span>
            </div>
            <div className="field">
              <label htmlFor="setup-confirm">Confirm password</label>
              <input id="setup-confirm" type="password" autoComplete="new-password" required value={confirm}
                     aria-invalid={mismatch || undefined} aria-describedby={mismatch ? "setup-confirm-err" : undefined}
                     onChange={(e) => setConfirm(e.target.value)} />
              {mismatch && <span id="setup-confirm-err" className="error-text">Passwords do not match.</span>}
            </div>
            {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
            <div className="form-actions">
              <button type="submit" className="button button-primary" disabled={busy}>
                {busy ? "Creating…" : "Create administrator"}
              </button>
            </div>
          </form>
        )}
      </section>
    </Page>
  );
}

/** /setup once the server no longer requires first-run setup. */
export function SetupStatus() {
  return (
    <Page title="Setup">
      <section className="panel">
        <p>The server does not report pending first-run setup.</p>
        <ul className="plain-list">
          <li><Link to="/setup/sources">Sources</Link></li>
          <li><Link to="/setup/secrets">Secret references</Link></li>
          <li><Link to="/setup/models">Models</Link></li>
          <li><Link to="/settings/modules">Modules</Link></li>
          <li><Link to="/setup/retention">Retention</Link></li>
          <li><Link to="/diagnostics">Diagnostics</Link></li>
        </ul>
      </section>
    </Page>
  );
}
