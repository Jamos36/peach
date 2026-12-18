import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Navigate, Route, Routes } from "react-router";
import { api, ApiError, type ModulesResponse } from "./api/client";
import { Brand, Shell } from "./components/Shell";
import { ModulesContext } from "./modules";
import { AppRoutes } from "./routes";
import { SetupRequired } from "./pages/Setup";

type Boot =
  | { state: "loading" }
  | { state: "ready"; data: ModulesResponse }
  | { state: "setup" }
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

  useEffect(() => {
    const ctrl = new AbortController();
    setBoot({ state: "loading" });
    api.modules(ctrl.signal).then(
      (data) => setBoot({ state: "ready", data }),
      (err: unknown) => {
        if (ctrl.signal.aborted) return;
        if (err instanceof ApiError && err.setupRequired) setBoot({ state: "setup" });
        else if (err instanceof ApiError)
          setBoot({ state: "error", title: "The server rejected the module request", message: `${err.code}: ${err.message}` });
        else setBoot({ state: "error", title: "Cannot reach the ARGUS server", message: (err as Error).message });
      },
    );
    return () => ctrl.abort();
  }, [attempt]);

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

  if (boot.state === "setup")
    return (
      <Frame>
        <Routes>
          <Route path="/setup" element={<SetupRequired onRetry={retry} />} />
          <Route path="*" element={<Navigate to="/setup" replace />} />
        </Routes>
      </Frame>
    );

  return (
    <ModulesContext.Provider value={boot.data}>
      <Shell>
        <AppRoutes />
      </Shell>
    </ModulesContext.Provider>
  );
}
