// Account ids shown as usernames (browser e2e finding: rule revisions, approvals and pending scopes showed raw
// ids). Names come from GET /users/names and are kept for the page session; an id the server does not name (or a
// failed lookup) stays shown as the id itself.
import { useEffect, useState } from "react";
import { api } from "../api/client";

const known = new Map<string, string>();

/** Resolves the given ids once; returns a lookup that falls back to the id. */
export function useUserNames(ids: (string | null | undefined)[]): (id: string) => string {
  const wanted = [...new Set(ids.filter((i): i is string => Boolean(i)))].sort();
  const key = wanted.join(",");
  const [, setVersion] = useState(0);
  useEffect(() => {
    const missing = wanted.filter((i) => !known.has(i));
    if (missing.length === 0) return;
    const ctrl = new AbortController();
    api.userNames(missing.slice(0, 100), ctrl.signal).then(
      (r) => {
        for (const [id, name] of Object.entries(r.names)) known.set(id, name);
        setVersion((v) => v + 1);
      },
      () => undefined, // ids stay visible as ids
    );
    return () => ctrl.abort();
  }, [key]);
  return (id: string) => known.get(id) ?? id;
}

/** Test hook: forget resolved names between renders of unrelated fixtures. */
export function clearUserNames(): void {
  known.clear();
}
