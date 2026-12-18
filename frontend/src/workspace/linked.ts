// Linked windows (02C): a second tab of this origin follows the current investigation and the explorer's time
// window and cursor over a BroadcastChannel (same-origin by design). Messages carry ids and times only; each
// window loads its data from the server under its own session and scope. The link exists only for this page
// session: its token lives in memory and in the linked tab's URL, never in storage.

import { useEffect, useRef } from "react";

export type LinkMessage =
  | { type: "open"; job_id: string }
  | { type: "view"; job_id: string; subject: string; start: number; end: number; cursor: number | null };

const ID = /^[A-Za-z0-9_.:-]{1,128}$/;
const SUBJECT_MAX = 256;
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/** Rebuild a message from its allowed fields only; anything malformed is dropped. */
export function sanitizeLink(raw: unknown): LinkMessage | null {
  if (!raw || typeof raw !== "object") return null;
  const m = raw as Record<string, unknown>;
  if (typeof m.job_id !== "string" || !ID.test(m.job_id)) return null;
  if (m.type === "open") return { type: "open", job_id: m.job_id };
  if (m.type === "view" && typeof m.subject === "string" && m.subject.length > 0 && m.subject.length <= SUBJECT_MAX
      && finite(m.start) && finite(m.end) && m.end > m.start && (m.cursor === null || finite(m.cursor)))
    return { type: "view", job_id: m.job_id, subject: m.subject, start: m.start, end: m.end, cursor: m.cursor as number | null };
  return null;
}

let token: string | null = null;
let channel: BroadcastChannel | null = null;
const listeners = new Set<(m: LinkMessage) => void>();
const changeListeners = new Set<() => void>();

const TOKEN = /^[a-f0-9]{16,64}$/;

export function linkToken(): string | null {
  return token;
}

export function linkAvailable(): boolean {
  return typeof BroadcastChannel !== "undefined";
}

/** Join (or leave, with null) a link. Called with the token from a linked tab's URL or when opening one. */
export function setLinkToken(next: string | null): void {
  if (next !== null && !TOKEN.test(next)) return;
  if (next === token) return;
  channel?.close();
  channel = null;
  token = next;
  if (token && linkAvailable()) {
    channel = new BroadcastChannel(`argus.link.${token}`);
    channel.onmessage = (ev: MessageEvent) => {
      const m = sanitizeLink(ev.data);
      if (m) listeners.forEach((fn) => fn(m));
    };
  }
  changeListeners.forEach((fn) => fn());
}

export function onLinkChange(fn: () => void): () => void {
  changeListeners.add(fn);
  return () => changeListeners.delete(fn);
}

export function postLink(m: LinkMessage): void {
  const clean = sanitizeLink(m);
  if (clean && channel) channel.postMessage(clean);
}

function newToken(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Open `path` in a new tab linked to this one. */
export function openLinkedWindow(path: string): void {
  if (!token) setLinkToken(newToken());
  const url = `${path}${path.includes("?") ? "&" : "?"}link=${token}`;
  window.open(url, "_blank", "noopener");
}

/** Receive link messages while mounted. */
export function useLinkMessages(fn: (m: LinkMessage) => void): void {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => {
    const h = (m: LinkMessage) => ref.current(m);
    listeners.add(h);
    return () => { listeners.delete(h); };
  }, []);
}
