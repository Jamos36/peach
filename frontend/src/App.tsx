import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Navigate, Route, Routes } from "react-router";
import { api, ApiError, setUnauthenticatedHandler, type ModulesResponse, type User } from "./api/client";
import { Brand, Shell } from "./components/Shell";
import { ModulesContext } from "./modules";
import { AppRoutes } from "./routes";
import { Login } from "./pages/Login";
import { ChangePassword } from "./pages/Users";
import { SetupRequired } from "./pages/Setup";
import { enforceStoragePolicy } from "./workspace/storage";
import { WorkspaceProvider } from "./workspace/WorkspaceContext";
import { UserContext } from "./auth";

type Boot =
  | { state: "loading" }
  | { state: "ready"; data: ModulesResponse; user: User }
  | { state: "setup" }
  | { state: "login" }
  | { state: "password" }
  | { state: "error"; title: string; message: string };

function Frame({ children, busy }: { children: ReactNode; busy?: boolean }) {
  return (
    <div className="frame">
      <header className="frame-head"><Brand /></header>
      <main id="main" tabIndex={-1} aria-busy={busy || undefined}>{children}</main>
    </div>
  );
}

export function App() {
  const [boot, setBoot] = useState<Boot>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((a) => a + 1), []);

  // Browser storage holds allowlisted UI preferences only; anything else is removed before the app loads data.
  useEffect(() => {
    enforceStoragePolicy();
  }, []);

  // Any request answered `unauthenticated` (expired or missing session) returns to sign-in, keeping the URL.
  useEffect(() => {
    setUnauthenticatedHandler(() => setBoot({ state: "login" }));
    return () => setUnauthenticatedHandler(null);
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    setBoot({ state: "loading" });
    Promise.all([api.modules(ctrl.signal), api.me(ctrl.signal)]).then(
      ([data, user]) => setBoot({ state: "ready", data, user }),
      (err: unknown) => {
        if (ctrl.signal.aborted) return;
        if (err instanceof ApiError && err.setupRequired) setBoot({ state: "setup" });
        else if (err instanceof ApiError && err.unauthenticated) setBoot({ state: "login" });
        else if (err instanceof ApiError && err.code === "password_change_required") setBoot({ state: "password" });
        else if (err instanceof ApiError)
          setBoot({ state: "error", title: "The server rejected the module request", message: `${err.code}: ${err.message}` });
        else setBoot({ state: "error", title: "Cannot reach the ARGUS server", message: (err as Error).message });
      },
    );
    return () => ctrl.abort();
  }, [attempt]);

  const logout = useCallback(() => {
    api.logout().then(() => setBoot({ state: "login" }), () => retry());
  }, [retry]);

  if (boot.state === "loading")
    return <Frame busy><p className="muted">Loading modules from the server…</p></Frame>;

  if (boot.state === "error")
    return (
      <Frame>
        <h1>{boot.title}</h1>
        <p role="alert">{boot.message}</p>
        <p>Check that the ARGUS service is running and reachable from this browser, then retry.</p>
        <p><button type="button" className="button button-primary" onClick={retry}>Retry</button></p>
      </Frame>
    );

  if (boot.state === "login")
    return <Frame><Login onSignedIn={retry} /></Frame>;

  if (boot.state === "password")
    return <Frame><ChangePassword onDone={retry} /></Frame>;

  if (boot.state === "setup")
    return (
      <Frame>
        <Routes>
          <Route path="/setup" element={<SetupRequired onDone={retry} />} />
          <Route path="*" element={<Navigate to="/setup" replace />} />
        </Routes>
      </Frame>
    );

  return (
    <ModulesContext.Provider value={boot.data}>
      <UserContext.Provider value={boot.user}>
      <WorkspaceProvider key={boot.user.user_id}>
        <Shell user={boot.user} onLogout={logout}>
          <AppRoutes />
        </Shell>
      </WorkspaceProvider>
      </UserContext.Provider>
    </ModulesContext.Provider>
  );
}
