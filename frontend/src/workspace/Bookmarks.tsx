// Bookmarks (02C): an investigation, finding, alert or a time window of a run, kept server-side as ids and times
// only. Opening one asks the server first; a target the user can no longer reach (removed from the case, expired,
// deleted) is reported as no longer accessible and nothing is shown from it.

import { useState } from "react";
import { useNavigate } from "react-router";
import { ApiError, describeError } from "../api/client";
import { ErrorText } from "../components/ui";
import { workspaceApi, type Bookmark, type BookmarkKind } from "./api";
import { useWorkspace } from "./WorkspaceContext";

export const KIND_TEXT: Record<BookmarkKind, string> = {
  investigation: "Investigation", finding: "Finding", alert: "Alert", window: "Time window",
};

/** Router state carried to the target page: ids and times only. */
export interface WindowTarget {
  start: string;
  end: string;
  subject: string | null;
}

function utc(iso: string): string {
  return iso.replace("T", " ").replace(/(\.\d+)?(Z|\+00:00)$/, "") + " UTC";
}

export function windowText(b: { start: string | null; end: string | null; subject_ref: string | null }): string {
  if (!b.start || !b.end) return "";
  return `${utc(b.start)} to ${utc(b.end)}${b.subject_ref ? `, ${b.subject_ref}` : ""}`;
}

function sameTarget(b: Bookmark, kind: BookmarkKind, targetId: string, win?: WindowTarget): boolean {
  if (b.kind !== kind || b.target_id !== targetId) return false;
  if (!win) return true;
  return b.start !== null && b.end !== null && Date.parse(b.start) === Date.parse(win.start)
    && Date.parse(b.end) === Date.parse(win.end) && (b.subject_ref ?? null) === win.subject;
}

export function BookmarkButton({ kind, targetId, label, window: win }: {
  kind: BookmarkKind; targetId: string; label: string; window?: WindowTarget;
}) {
  const ws = useWorkspace();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  if (ws.load.state !== "ok") return null;
  const existing = ws.load.value.bookmarks.find((b) => sameTarget(b, kind, targetId, win));

  async function toggle() {
    setBusy(true);
    setError(null);
    try {
      if (existing) {
        await workspaceApi.deleteBookmark(existing.bookmark_id);
        ws.dropBookmark(existing.bookmark_id);
      } else {
        ws.addBookmark(await workspaceApi.createBookmark({
          kind, target_id: targetId, label, ...(win ? { start: win.start, end: win.end, subject_ref: win.subject } : {}),
        }));
      }
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  const what = kind === "window" ? "this time window" : `this ${kind}`;
  return (
    <span className="chip-row bookmark-action">
      <button type="button" className="button" aria-pressed={Boolean(existing)} disabled={busy} onClick={() => void toggle()}>
        {existing ? `Bookmarked: remove ${what}` : `Bookmark ${what}`}
      </button>
      {error && <span className="error-text" role="alert"><ErrorText error={error} /></span>}
    </span>
  );
}

export function BookmarkList() {
  const ws = useWorkspace();
  const navigate = useNavigate();
  const [state, setState] = useState<Record<string, { kind: "checking" } | { kind: "gone" } | { kind: "error"; error: ReturnType<typeof describeError> }>>({});
  if (ws.load.state !== "ok") return null;
  const marks = ws.load.value.bookmarks;
  if (marks.length === 0)
    return <p className="muted">No bookmarks yet. Use “Bookmark” on an investigation, a finding, an alert or an explorer time window.</p>;

  async function open(b: Bookmark) {
    setState((s) => ({ ...s, [b.bookmark_id]: { kind: "checking" } }));
    try {
      const t = await workspaceApi.openBookmark(b.bookmark_id);
      setState((s) => { const next = { ...s }; delete next[b.bookmark_id]; return next; });
      const id = encodeURIComponent(t.target_id);
      if (t.kind === "finding") navigate(`/findings/${id}`);
      else if (t.kind === "alert") navigate("/alerts", { state: { alertId: t.target_id } });
      else if (t.kind === "window" && t.start && t.end)
        navigate(`/investigations/${id}`, { state: { window: { start: t.start, end: t.end, subject: t.subject_ref } satisfies WindowTarget } });
      else navigate(`/investigations/${id}`);
    } catch (err) {
      setState((s) => ({ ...s, [b.bookmark_id]: err instanceof ApiError && err.status === 404 ? { kind: "gone" } : { kind: "error", error: describeError(err) } }));
    }
  }

  async function remove(b: Bookmark) {
    try {
      await workspaceApi.deleteBookmark(b.bookmark_id);
      ws.dropBookmark(b.bookmark_id);
    } catch (err) {
      setState((s) => ({ ...s, [b.bookmark_id]: { kind: "error", error: describeError(err) } }));
    }
  }

  return (
    <ul className="plain-list bookmark-list" aria-label="Bookmarks">
      {marks.map((b) => {
        const st = state[b.bookmark_id];
        return (
          <li key={b.bookmark_id}>
            <span className="chip-row">
              <button type="button" className="link-button" disabled={st?.kind === "checking"} onClick={() => void open(b)}>{b.label}</button>
              <span className="chip-note">{KIND_TEXT[b.kind]}{b.kind === "window" ? `: ${windowText(b)}` : ""}</span>
              <button type="button" className="link-button" onClick={() => void remove(b)} aria-label={`Remove bookmark ${b.label}`}>Remove</button>
            </span>
            {st?.kind === "checking" && <span className="muted" aria-busy="true"> Checking access…</span>}
            {st?.kind === "gone" && <p className="notice notice-muted" role="status">No longer accessible: you no longer have access to this {KIND_TEXT[b.kind].toLowerCase()}, or it has been removed or has expired.</p>}
            {st?.kind === "error" && <p className="error-text" role="alert"><ErrorText error={st.error} /></p>}
          </li>
        );
      })}
    </ul>
  );
}
