import { useCallback, useEffect, useState, type ReactNode } from "react";
import { describeError } from "../api/client";
import { ErrorText } from "./ui";

export type Load<T> = { state: "loading" } | { state: "ok"; value: T } | { state: "error"; error: unknown };

/** Load once per `fn` identity (pass a stable function) and on reload(). */
export function useLoad<T>(fn: (signal: AbortSignal) => Promise<T>): [Load<T>, () => void] {
  const [load, setLoad] = useState<Load<T>>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const ctrl = new AbortController();
    fn(ctrl.signal).then(
      (value) => setLoad({ state: "ok", value }),
      (error: unknown) => {
        if (!ctrl.signal.aborted) setLoad({ state: "error", error });
      },
    );
    return () => ctrl.abort();
  }, [fn, attempt]);
  return [load, useCallback(() => setAttempt((a) => a + 1), [])];
}

export function Result<T>({ load, retry, children }: { load: Load<T>; retry: () => void; children: (v: T) => ReactNode }) {
  if (load.state === "loading") return <p className="muted" aria-busy="true">Checking…</p>;
  if (load.state === "error")
    return (
      <p className="error-text" role="alert">
        <ErrorText error={describeError(load.error)} />{" "}
        <button type="button" className="link-button" onClick={retry}>Retry</button>
      </p>
    );
  return <>{children(load.value)}</>;
}
