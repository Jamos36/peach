// Editor state for rule and workflow definitions (15D). The editor keeps typed-in values as text and turns them into
// definition JSON with the attribute types from the server's catalog; anything that does not convert is sent as
// typed, so the server reports it at its path. Validation is always the server's.

import type {
  Catalog, Condition, FactKind, FieldType, Issue, Judgment, Op, RuleDefinition, Step, StepType, TechniqueRef, Test,
  WorkflowDefinition,
} from "../../api/rules";

export interface DraftTest {
  field: string;
  op: Op;
  value: string;
}
export interface DraftFact {
  type: "fact";
  kind: FactKind;
  where: DraftTest[];
  min_count: string;
}
export interface DraftGroup {
  type: "all" | "any";
  of: DraftNode[];
}
export interface DraftNot {
  type: "not";
  of: DraftNode;
}
export type DraftNode = DraftFact | DraftGroup | DraftNot;

export interface DraftRule {
  name: string;
  description: string;
  severity_hint: RuleDefinition["severity_hint"];
  dedup_by: RuleDefinition["dedup_by"];
  cooldown_days: string;
  judgment: Judgment | null;
  techniques: TechniqueRef[]; // kept as loaded; not edited here (13C mapping)
  condition: DraftNode;
}

export const emptyFact = (kind: FactKind = "deviation"): DraftFact => ({ type: "fact", kind, where: [], min_count: "1" });
export const emptyGroup = (type: "all" | "any" = "all"): DraftGroup => ({ type, of: [emptyFact()] });

export function emptyRule(): DraftRule {
  return {
    name: "", description: "", severity_hint: "medium", dedup_by: ["subject", "day"], cooldown_days: "",
    judgment: null, techniques: [], condition: emptyGroup("all"),
  };
}

// Definition <-> draft -------------------------------------------------------------------------------------------

function valueText(v: Test["value"]): string {
  return Array.isArray(v) ? v.join(", ") : String(v);
}

function toDraft(c: Condition): DraftNode {
  if (c.type === "fact")
    return { type: "fact", kind: c.kind, min_count: String(c.min_count ?? 1),
             where: (c.where ?? []).map((t) => ({ field: t.field, op: t.op, value: valueText(t.value) })) };
  if (c.type === "not") return { type: "not", of: toDraft(c.of) };
  return { type: c.type, of: c.of.map(toDraft) };
}

export function fromDefinition(d: RuleDefinition): DraftRule {
  return {
    name: d.name, description: d.description, severity_hint: d.severity_hint, dedup_by: [...d.dedup_by],
    cooldown_days: String(d.cooldown_days), judgment: d.judgment ?? null, techniques: d.techniques ?? [],
    condition: toDraft(d.condition),
  };
}

export function fieldType(catalog: Catalog, kind: FactKind, field: string): FieldType | undefined {
  return catalog.kinds.find((k) => k.kind === kind)?.fields[field];
}

/** A whole decimal number, or the text unchanged (the server then reports the value at its path). */
function num(text: string): number | string {
  const t = text.trim();
  return /^-?\d+(\.\d+)?$/.test(t) ? Number(t) : text;
}

function typedValue(type: FieldType | undefined, op: Op, text: string): Test["value"] {
  if (type === "num") return num(text);
  if (type === "bool") return text === "true" ? true : text === "false" ? false : text;
  if (op === "in") return text.split(",").map((s) => s.trim()).filter(Boolean);
  return text.trim();
}

function toCondition(n: DraftNode, catalog: Catalog): Condition {
  if (n.type === "fact")
    return {
      type: "fact", kind: n.kind, min_count: num(n.min_count) as number,
      where: n.where.map((t) => ({ field: t.field, op: t.op, value: typedValue(fieldType(catalog, n.kind, t.field), t.op, t.value) })),
    };
  if (n.type === "not") return { type: "not", of: toCondition(n.of, catalog) };
  return { type: n.type, of: n.of.map((c) => toCondition(c, catalog)) };
}

/** Definition JSON as the server receives it. */
export function toDefinition(d: DraftRule, catalog: Catalog): RuleDefinition {
  return {
    name: d.name.trim(), description: d.description, severity_hint: d.severity_hint, dedup_by: d.dedup_by,
    cooldown_days: num(d.cooldown_days) as number, judgment: d.judgment, techniques: d.techniques,
    condition: toCondition(d.condition, catalog),
  };
}

// Tree edits (path = child positions from the root; a `not` has one child at 0) -----------------------------------

export type NodePath = number[];

function child(n: DraftNode, i: number): DraftNode {
  if (n.type === "fact") throw new Error("a fact has no children");
  return n.type === "not" ? n.of : n.of[i]!;
}

export function nodeAt(root: DraftNode, path: NodePath): DraftNode {
  return path.reduce(child, root);
}

/** A copy of `root` with the node at `path` replaced by `fn(node)`; `fn` returning null removes it from its group. */
export function updateAt(root: DraftNode, path: NodePath, fn: (n: DraftNode) => DraftNode | null): DraftNode {
  if (path.length === 0) return fn(root) ?? root;
  const [i, ...rest] = path as [number, ...number[]];
  if (root.type === "fact") return root;
  if (root.type === "not") {
    if (rest.length === 0) return { ...root, of: fn(root.of) ?? emptyFact() };
    return { ...root, of: updateAt(root.of, rest, fn) };
  }
  if (rest.length === 0) {
    const next = fn(root.of[i]!);
    const of = next === null ? root.of.filter((_, j) => j !== i) : root.of.map((c, j) => (j === i ? next : c));
    return { ...root, of };
  }
  return { ...root, of: root.of.map((c, j) => (j === i ? updateAt(c, rest, fn) : c)) };
}

/** Dotted JSON path of a node (`condition.of.1.of`), matching the server's issue paths. */
export function jsonPath(root: DraftNode, path: NodePath): string {
  let out = "condition";
  let n = root;
  for (const i of path) {
    out += n.type === "not" ? ".of" : `.of.${i}`;
    n = child(n, i);
  }
  return out;
}

// Issues --------------------------------------------------------------------------------------------------------

export function issuesAt(issues: Issue[], path: string): Issue[] {
  return issues.filter((i) => i.path === path);
}

/** Human reading of an issue path, e.g. "condition › 2nd item › test 1 › value". */
export function pathLabel(path: string): string {
  if (!path) return "definition";
  const parts = path.split(".");
  const out: string[] = [];
  for (let k = 0; k < parts.length; k++) {
    const p = parts[k]!;
    const next = parts[k + 1];
    if ((p === "of" || p === "where" || p === "steps" || p === "after" || p === "source_ids") && next !== undefined && /^\d+$/.test(next)) {
      const n = Number(next) + 1;
      out.push(p === "of" ? `item ${n}` : p === "where" ? `test ${n}` : p === "steps" ? `step ${n}` : p === "after" ? `connection ${n}` : `source ${n}`);
      k++;
    } else if (p !== "of") out.push(p.replace(/_/g, " "));
  }
  return out.join(" › ");
}

// Workflows -----------------------------------------------------------------------------------------------------

/** Fields each step type carries besides id, type and after (the server refuses any other field). */
export const STEP_FIELDS: Record<StepType, (keyof Step)[]> = {
  rule_match: ["rule_id", "revision"],
  enrich_correlation: ["source_ids", "subjects"],
  enrich_summary: ["subjects"],
  model_review: ["task", "prompt_template", "prompt_version", "route"],
  route_queue: ["queue", "assignee"],
};

export const STEP_LABEL: Record<StepType, string> = {
  rule_match: "Rule match",
  enrich_correlation: "Enrich: correlation",
  enrich_summary: "Enrich: run summary",
  model_review: "Model review",
  route_queue: "Route to review queue",
};

const STEP_DEFAULTS: Partial<Step> = { subjects: "matched", queue: "alert_review", source_ids: [], assignee: null };

export function newStep(type: StepType, id: string, after: string[] = []): Step {
  const step: Step = { id, type, after };
  for (const f of STEP_FIELDS[type]) if (f in STEP_DEFAULTS) (step as unknown as Record<string, unknown>)[f] = STEP_DEFAULTS[f];
  return step;
}

export function emptyWorkflow(): WorkflowDefinition {
  return { name: "", description: "", scope_id: "", steps: [newStep("rule_match", "match")] };
}

/** Definition JSON with each step reduced to the fields of its type. */
export function toWorkflowDefinition(d: WorkflowDefinition): WorkflowDefinition {
  return {
    name: d.name.trim(), description: d.description, scope_id: d.scope_id,
    steps: d.steps.map((s) => {
      const out: Record<string, unknown> = { id: s.id, type: s.type, after: s.after };
      for (const f of STEP_FIELDS[s.type] ?? []) if (s[f] !== undefined && s[f] !== "") out[f] = s[f];
      return out as unknown as Step;
    }),
  };
}

/** Connections as (from, to) pairs in step order, for the graph view. */
export function edges(steps: Step[]): { from: string; to: string; index: number; position: number }[] {
  return steps.flatMap((s, index) => s.after.map((from, position) => ({ from, to: s.id, index, position })));
}
