// Browser storage policy (02C). The browser keeps UI preferences only: short enumerated values under the keys
// below. Record content, event payloads, filters and ids never go to localStorage, sessionStorage or IndexedDB;
// saved views and bookmarks live server-side and are rechecked there before use. At startup every key outside the
// allowlist (or holding anything but an allowed value) is removed, so nothing stored by an older build, another
// tool on this origin or a tampered profile can come back as data.

export type PrefKey = "argus.nav.collapsed" | "argus.newInvestigation.mode" | "argus.theme";

const RULES: Record<PrefKey, RegExp> = {
  "argus.nav.collapsed": /^[01]$/,
  "argus.newInvestigation.mode": /^(quick|guided)$/,
  "argus.theme": /^(system|light|dark|high_contrast)$/,
};

export const STORAGE_ALLOWLIST: readonly string[] = Object.keys(RULES);

export function isAllowedEntry(key: string, value: string | null): boolean {
  const rule = (RULES as Record<string, RegExp | undefined>)[key];
  return rule !== undefined && value !== null && rule.test(value);
}

function stores(): Storage[] {
  const out: Storage[] = [];
  for (const get of [() => window.localStorage, () => window.sessionStorage]) {
    try {
      const s = get();
      if (s) out.push(s);
    } catch {
      /* storage disabled by the browser */
    }
  }
  return out;
}

/** Remove every entry that is not an allowlisted UI preference. Returns the removed keys (for tests and logs). */
export function enforceStoragePolicy(): string[] {
  const removed: string[] = [];
  for (const s of stores()) {
    const keys = Array.from({ length: s.length }, (_, i) => s.key(i)).filter((k): k is string => k !== null);
    for (const k of keys) {
      // sessionStorage holds nothing at all; localStorage only the allowlisted preferences
      if (s === window.sessionStorage || !isAllowedEntry(k, s.getItem(k))) {
        s.removeItem(k);
        removed.push(k);
      }
    }
  }
  // ARGUS never uses IndexedDB: any database on this origin is dropped.
  try {
    const idb = window.indexedDB as (IDBFactory & { databases?: () => Promise<{ name?: string }[]> }) | undefined;
    idb?.databases?.().then((dbs) => dbs.forEach((d) => d.name && idb.deleteDatabase(d.name)), () => undefined);
  } catch {
    /* unavailable */
  }
  return removed;
}

export function readPref(key: PrefKey): string | null {
  try {
    const v = window.localStorage.getItem(key);
    return isAllowedEntry(key, v) ? v : null;
  } catch {
    return null;
  }
}

/** Store an allowlisted preference. Anything else is refused and never written. */
export function writePref(key: PrefKey, value: string): boolean {
  if (!isAllowedEntry(key, value)) return false;
  try {
    window.localStorage.setItem(key, value);
    return true;
  } catch {
    return false; // storage unavailable: the preference lasts for this page only
  }
}
