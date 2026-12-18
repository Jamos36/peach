// The signed-in user's workspace (02C), loaded once per session from the server. Nothing here is cached in
// browser storage except the theme choice (an allowlisted UI preference).

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { workspaceApi, type Bookmark, type Preferences, type SavedView, type Workspace } from "./api";
import { applyTheme } from "./theme";

export type WorkspaceLoad = { state: "loading" } | { state: "ok"; value: Workspace } | { state: "error"; error: unknown };

interface Ctx {
  load: WorkspaceLoad;
  reload: () => void;
  /** Save layout, theme or active views; resolves with the server's copy. */
  savePreferences: (patch: Partial<Preferences>) => Promise<void>;
  addView: (v: SavedView) => void;
  dropView: (id: string) => void;
  addBookmark: (b: Bookmark) => void;
  dropBookmark: (id: string) => void;
}

const noop = () => undefined;
const WorkspaceContext = createContext<Ctx>({
  load: { state: "loading" }, reload: noop, savePreferences: async () => undefined,
  addView: noop, dropView: noop, addBookmark: noop, dropBookmark: noop,
});

export function useWorkspace(): Ctx {
  return useContext(WorkspaceContext);
}

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const [load, setLoad] = useState<WorkspaceLoad>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  const reload = useCallback(() => setAttempt((a) => a + 1), []);

  useEffect(() => {
    const ctrl = new AbortController();
    workspaceApi.get(ctrl.signal).then(
      (value) => {
        setLoad({ state: "ok", value });
        applyTheme(value.theme);
      },
      (error: unknown) => { if (!ctrl.signal.aborted) setLoad({ state: "error", error }); },
    );
    return () => ctrl.abort();
  }, [attempt]);

  const edit = useCallback((fn: (w: Workspace) => Workspace) => {
    setLoad((l) => (l.state === "ok" ? { state: "ok", value: fn(l.value) } : l));
  }, []);

  const savePreferences = useCallback(async (patch: Partial<Preferences>) => {
    if (load.state !== "ok") throw new Error("workspace not loaded");
    const w = load.value;
    const next = await workspaceApi.savePreferences({
      layout: patch.layout ?? w.layout, theme: patch.theme ?? w.theme, active_views: patch.active_views ?? w.active_views,
    });
    setLoad({ state: "ok", value: next });
  }, [load]);

  const value = useMemo<Ctx>(() => ({
    load, reload, savePreferences,
    addView: (v) => edit((w) => ({ ...w, views: [...w.views, v] })),
    dropView: (id) => edit((w) => ({ ...w, views: w.views.filter((v) => v.view_id !== id) })),
    addBookmark: (b) => edit((w) => ({ ...w, bookmarks: [...w.bookmarks, b] })),
    dropBookmark: (id) => edit((w) => ({ ...w, bookmarks: w.bookmarks.filter((b) => b.bookmark_id !== id) })),
  }), [load, reload, savePreferences, edit]);

  return <WorkspaceContext.Provider value={value}>{children}</WorkspaceContext.Provider>;
}
