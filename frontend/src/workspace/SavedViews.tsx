// Saved filtered views (02C). A view is stored server-side as filter values and ids. Applying one, including the
// automatic reapply when a list is reopened, always goes through the server's restore: it rechecks access to every
// referenced case and run and returns only what the user can still reach, with the reason for anything removed.
// Filters are applied only after that answer; nothing is restored from browser storage.

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ApiError, describeError } from "../api/client";
import { ErrorText } from "../components/ui";
import { compactFilters, workspaceApi, type ListName, type RestoredView, type ViewFilters } from "./api";
import { useWorkspace } from "./WorkspaceContext";

const FIELD_TEXT: Record<string, string> = { case_id: "case", job_id: "investigation" };

function removedText(r: RestoredView): string {
  if (r.removed.length === 0) return "";
  const what = r.removed.map((x) => FIELD_TEXT[x.field] ?? x.field).join(" and ");
  return ` The ${what} filter was removed: you no longer have access to it.`;
}

export function SavedViews({ list, filters, onApply }: { list: ListName; filters: ViewFilters; onApply: (f: ViewFilters) => void }) {
  const ws = useWorkspace();
  const ids = useId();
  const [chosen, setChosen] = useState("");
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const autoDone = useRef(false);
  const applyRef = useRef(onApply);
  applyRef.current = onApply;

  const w = ws.load.state === "ok" ? ws.load.value : null;
  const views = w ? w.views.filter((v) => v.list === list) : [];
  const active = w?.active_views[list];

  async function restore(id: string, reopened: boolean) {
    setBusy(true);
    setMsg(reopened ? "Rechecking access before restoring your last view…" : null);
    setError(null);
    try {
      const r = await workspaceApi.restoreView(id);
      applyRef.current(compactFilters(r.filters));
      setChosen(id);
      setMsg(`Applied saved view “${r.name}”${reopened ? " after rechecking access" : ""}.${removedText(r)}`);
      if (!reopened && w && active !== id) ws.savePreferences({ active_views: { ...w.active_views, [list]: id } }).catch(() => undefined);
    } catch (err) {
      setMsg(null);
      if (err instanceof ApiError && err.status === 404) {
        setMsg("That saved view no longer exists.");
        ws.dropView(id);
      } else setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  // A reopened list reapplies its last view only through the server recheck.
  useEffect(() => {
    if (autoDone.current || !active) return;
    autoDone.current = true;
    void restore(active, true);
  }, [active]);

  async function save(e: FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const v = await workspaceApi.createView(name.trim(), list, filters);
      ws.addView(v);
      setChosen(v.view_id);
      setName("");
      setMsg(`Saved view “${v.name}”.`);
      if (w) ws.savePreferences({ active_views: { ...w.active_views, [list]: v.view_id } }).catch(() => undefined);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    const v = views.find((x) => x.view_id === chosen);
    if (!v) return;
    setBusy(true);
    setError(null);
    try {
      await workspaceApi.deleteView(v.view_id);
      ws.dropView(v.view_id);
      setChosen("");
      setMsg(`Deleted saved view “${v.name}”.`);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  if (ws.load.state !== "ok") return null; // workspace unavailable: the list still works without saved views

  return (
    <section className="saved-views inline-form" aria-label="Saved views">
      {views.length > 0 && (
        <>
          <label htmlFor={`${ids}-view`}>Saved view</label>
          <select id={`${ids}-view`} value={chosen} onChange={(e) => setChosen(e.target.value)}>
            <option value="">Choose…</option>
            {views.map((v) => <option key={v.view_id} value={v.view_id}>{v.name}</option>)}
          </select>
          <button type="button" className="button" disabled={!chosen || busy} onClick={() => void restore(chosen, false)}>Apply view</button>
          <button type="button" className="button" disabled={!chosen || busy} onClick={() => void remove()}>Delete view</button>
        </>
      )}
      <form className="inline-form" onSubmit={save} aria-label="Save current filters">
        <label htmlFor={`${ids}-name`}>Save current filters as</label>
        <input id={`${ids}-name`} value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
        <button type="submit" className="button" disabled={!name.trim() || busy}>Save view</button>
      </form>
      <p className="saved-views-status" role="status">{msg}</p>
      {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
    </section>
  );
}
