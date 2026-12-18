import { useState, type FormEvent } from "react";
import { api, describeError } from "../api/client";
import { ErrorText, Page } from "../components/ui";

/** Sign-in form. The password lives only in this component's state and is cleared after every attempt. */
export function Login({ onSignedIn }: { onSignedIn: () => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.login(username, password);
      onSignedIn();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setPassword("");
      setBusy(false);
    }
  }

  return (
    <Page title="Sign in">
      <form className="panel form narrow" onSubmit={submit} aria-describedby={error ? "login-error" : undefined}>
        <div className="field">
          <label htmlFor="login-user">Username</label>
          <input id="login-user" name="username" autoComplete="username" required value={username}
                 onChange={(e) => setUsername(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="login-pass">Password</label>
          <input id="login-pass" name="password" type="password" autoComplete="current-password" required
                 value={password} onChange={(e) => setPassword(e.target.value)} />
        </div>
        {error && (
          <p id="login-error" className="error-text" role="alert">
            {error.code === "invalid_credentials" ? "Username or password is incorrect." : <ErrorText error={error} />}
          </p>
        )}
        <div className="form-actions">
          <button type="submit" className="button button-primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
        </div>
      </form>
    </Page>
  );
}
