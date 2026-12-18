// Assistant context (16B): the page in view publishes what the assistant may be asked about (case, run, finding,
// time window). Ids and times only; held in memory, never in browser storage.

import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import type { Interval } from "../api/client";

export interface AssistantBase {
  caseId: string;
  jobId?: string;
  findingId?: string;
}

export interface AssistantContextValue extends AssistantBase {
  window?: Interval;
}

interface Registry {
  current: AssistantContextValue | null;
  setBase: (b: AssistantBase | null) => void;
  setWindow: (w: Interval | null) => void;
}

const Ctx = createContext<Registry | null>(null);

export function AssistantContextProvider({ children }: { children: ReactNode }) {
  const [base, setBase] = useState<AssistantBase | null>(null);
  const [window, setWindow] = useState<Interval | null>(null);
  const value = useMemo<Registry>(() => ({
    current: base ? { ...base, ...(window && base.jobId ? { window } : {}) } : null,
    setBase,
    setWindow,
  }), [base, window]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** The context the assistant answers in, or null when no case, run or finding is open. */
export function useAssistantContext(): AssistantContextValue | null {
  return useContext(Ctx)?.current ?? null;
}

/** Publish the open case / run / finding while the calling page is mounted. Outside the provider: no-op. */
export function usePublishAssistantContext(base: AssistantBase | null) {
  const setBase = useContext(Ctx)?.setBase;
  const { caseId, jobId, findingId } = base ?? { caseId: "" };
  useEffect(() => {
    if (!setBase) return;
    setBase(caseId ? { caseId, ...(jobId ? { jobId } : {}), ...(findingId ? { findingId } : {}) } : null);
    return () => setBase(null);
  }, [setBase, caseId, jobId, findingId]);
}

/** Publish the time window in view (an open evidence window of the run). */
export function usePublishAssistantWindow(window: Interval | undefined) {
  const setWindow = useContext(Ctx)?.setWindow;
  const { start, end } = window ?? { start: "", end: "" };
  useEffect(() => {
    if (!setWindow) return;
    setWindow(start && end ? { start, end } : null);
    return () => setWindow(null);
  }, [setWindow, start, end]);
}
