// Command and script review (11B). Types mirror backend/src/argus/api/commands_routes.py and
// argus/commands/{model,review,summary}.py. Every string is redacted, bounded, inert plain text: render it escaped,
// never as HTML or Markdown, never as a link, never with run or decode actions. Null is unknown, never zero.

import { request, type Interval, type Notice, type SourceLink } from "./client";

const enc = encodeURIComponent;

export type ShellFamily =
  | "cmd" | "powershell" | "wsl" | "posix_shell" | "python" | "node" | "perl" | "ruby" | "windows_script_host" | "mshta" | "unknown";
export type TokenKind = "executable" | "option" | "value" | "positional" | "inline";

export interface Token { text: string; kind: TokenKind; cut: boolean }
export interface ScriptRef { kind: string; value: string; via: string | null }
export interface Indicator { code: string; reason: string }
export interface Lineage { ancestors: string[]; links: ("guid" | "pid_time")[]; incomplete: string[] }

export interface ParsedCommand {
  record_id: string;
  family: ShellFamily;
  evidence_kind: "launch";
  executable: string | null;
  command_line: string | null;
  tokens: Token[];
  operators: string[];
  script_refs: ScriptRef[];
  indicators: Indicator[];
  truncation: string[];
  incomplete: string[];
  nested: ParsedCommand[];
  lineage: Lineage | null;
}

export interface CommandRow {
  timestamp: string;
  day: string; // UTC day, the timeline link target
  subject_ref: string | null;
  device_ref: string | null;
  shape: string;
  parsed: ParsedCommand;
  link: SourceLink;
}

export type CommandsState = "available" | "expired" | "config_unset";

export interface CommandPage {
  job_id: string;
  state: CommandsState;
  reason: string | null;
  source_id: string;
  interval: Interval;
  subject: string | null;
  commands: CommandRow[];
  captures: unknown[];
  captures_state: "not_mapped";
  lineage_basis: "page";
  without_process: number;
  uncitable: number;
  withheld: number;
  next_cursor: string | null;
  truncated: boolean;
  returned: number;
  warnings: Notice[];
}

export interface Count { numerator: number; denominator: number }

export interface ShapeFrequency {
  shape: string;
  family: ShellFamily;
  window: Count | null;
  history: Count | null;
  first_seen: string | null;
  first_seen_in_run: boolean | null;
  peers: { subjects_with_shape: number; subjects: number } | null;
}

export type HistoryState = "covered" | "not_covered" | "scan_bound" | "source_truncated" | "not_applicable";

export interface FrequencyView {
  job_id: string;
  state: CommandsState;
  reason: string | null;
  source_id: string;
  subject: string | null;
  window: Interval | null;
  comparison: Interval[];
  history: HistoryState | null;
  peers: "off" | "compared" | "unknown" | "none" | null;
  scanned_events: number;
  max_scan_events: number | null;
  shapes: ShapeFrequency[];
}

export interface CommandSummary {
  label: "model_hypothesis";
  record_id: string;
  purpose_hypotheses: { purpose: string; confidence: "low" | "medium" | "high"; basis: string[] }[];
  flag_notes: { code: string; explanation: string }[];
  benign_alternatives: string[];
  uncertainty: string;
  model_provenance: { provider: string; model: string; route: string | null; prompt_version: string | null; produced_at: string };
  produced_at: string;
}

export interface SummaryView {
  state: "complete" | "unavailable" | "failed" | "busy" | "cancelled";
  reason: string | null;
  label: "model_hypothesis";
  summary: CommandSummary | null;
}

function qs(params: Record<string, string | undefined | null>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
}

export const commands = {
  /** One page read live within the run's frozen scope; nothing is stored. */
  page: (job: string, q: { subject?: string; window?: string; cursor?: string; limit?: number }, signal?: AbortSignal) =>
    request<CommandPage>("GET", `/investigations/${enc(job)}/commands${qs({ subject: q.subject, window: q.window, cursor: q.cursor, limit: q.limit ? String(q.limit) : undefined })}`, { signal }),
  frequency: (job: string, q: { subject?: string; window?: string }, signal?: AbortSignal) =>
    request<FrequencyView>("GET", `/investigations/${enc(job)}/commands/frequency${qs({ subject: q.subject, window: q.window })}`, { signal }),
  /** The server re-reads the record at the source; the client never sends command text. */
  summary: (job: string, link: SourceLink) =>
    request<SummaryView>("POST", `/investigations/${enc(job)}/commands/summary`, {
      body: { source_id: link.source_id, raw_locator: link.raw_locator, source_event_id: link.source_event_id },
    }),
};
