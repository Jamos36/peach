// Limited rule rollout (15C). Types mirror backend/src/argus/rules/rollout.py and backend/src/argus/api/rollout_routes.py.
// Every count is the server's; suppressed matches are counters by reason, never queued alerts.

import { request } from "./client";

const enc = encodeURIComponent;

export interface Activation {
  activation_id: string;
  rule_id: string;
  revision: number;
  approval_id: number;
  daily_ceiling: number;
  state: "active" | "paused" | "deactivated";
  pause_reason: string | null;
  paused_at: string | null;
  paused_by: string | null;
  pauses: number;
  activated_by: string;
  activated_at: string;
  rolled_back_from: string | null;
  ended_at: string | null;
  ended_by: string | null;
  end_reason: string | null;
}

export interface RolloutScope {
  case_ids: string[];
  subject_refs: string[];
  max_alerts_per_day: number;
}

export interface RuleRollout {
  rule_id: string;
  name: string;
  activation: Activation;
  scope: RolloutScope | null;
  created_today: number;
  suppressed_today: Record<string, number>;
  suppressed_total: number;
}

export interface OperationalWarning {
  warning_id: number;
  code: string;
  rule_id: string | null;
  revision: number | null;
  activation_id: string | null;
  detail: Record<string, number | string | null>;
  created_at: string;
  acknowledged_at: string | null;
  acknowledged_by: string | null;
}

export interface GlobalControl {
  paused: boolean;
  reason: string | null;
  changed_by: string | null;
  changed_at: string | null;
}

export interface RolloutOverview {
  production_enabled: boolean;
  global_ceiling: number | null;
  global_control: GlobalControl;
  created_today: number;
  rules: RuleRollout[];
  warnings: OperationalWarning[];
}

export const rollout = {
  overview: (signal?: AbortSignal) => request<RolloutOverview>("GET", "/rollout", { signal }),
  pause: (ruleId: string, reason: string) =>
    request<Activation>("POST", `/rollout/rules/${enc(ruleId)}/pause`, { body: { reason } }),
  resume: (ruleId: string) => request<Activation>("POST", `/rollout/rules/${enc(ruleId)}/resume`),
  pauseAll: (reason: string) => request<GlobalControl>("POST", "/rollout/pause", { body: { reason } }),
  resumeAll: () => request<GlobalControl>("POST", "/rollout/resume"),
  acknowledge: (warningId: number) => request<void>("POST", `/rollout/warnings/${warningId}/acknowledge`),
};
