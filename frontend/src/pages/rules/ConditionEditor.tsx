// Visual condition tree (15D): all/any groups, negation and typed fact predicates from the server's attribute
// catalog. Each control carries the server's issues for its exact path inline (aria-invalid + described-by).

import { useId } from "react";
import type { Catalog, FactKind, FieldType, Issue, Op } from "../../api/rules";
import {
  emptyFact, emptyGroup, fieldType, issuesAt, jsonPath, nodeAt, updateAt,
  type DraftFact, type DraftNode, type DraftTest, type NodePath,
} from "./model";

const OP_LABEL: Record<Op, string> = {
  eq: "equals", ne: "does not equal", gt: "greater than", gte: "at least", lt: "less than", lte: "at most",
  abs_gte: "absolute value at least", in: "is one of", contains: "contains",
};
const KIND_LABEL: Record<FactKind, string> = {
  deviation: "Baseline deviation", change_point: "Change point", candidate: "Review candidate",
  command: "Command", aigov: "AI governance evidence", correlation_link: "Correlation link",
};

export function FieldIssues({ id, issues }: { id: string; issues: Issue[] }) {
  if (issues.length === 0) return null;
  return <span id={id} className="field-error">{issues.map((i) => i.message).join("; ")}</span>;
}

/** Props for a control whose server path is `path`. */
export function invalidProps(issues: Issue[], path: string, errId: string) {
  const here = issuesAt(issues, path);
  return { here, props: here.length ? { "aria-invalid": true as const, "aria-describedby": errId } : {} };
}

interface Ctx {
  root: DraftNode;
  onChange: (root: DraftNode) => void;
  catalog: Catalog;
  issues: Issue[];
}

export function ConditionEditor({ root, onChange, catalog, issues }: Ctx) {
  return (
    <div className="cond-tree">
      <Node ctx={{ root, onChange, catalog, issues }} path={[]} label="Condition" />
    </div>
  );
}

function Node({ ctx, path, label, onRemove }: { ctx: Ctx; path: NodePath; label: string; onRemove?: () => void }) {
  const node = nodeAt(ctx.root, path);
  const set = (fn: (n: DraftNode) => DraftNode | null) => ctx.onChange(updateAt(ctx.root, path, fn));
  const at = jsonPath(ctx.root, path);
  const errId = useId();
  const nodeIssues = issuesAt(ctx.issues, at);
  const negate = () => set((n) => ({ type: "not", of: n }));

  if (node.type === "not")
    return (
      <fieldset className="cond-node cond-not" data-path={at}>
        <legend>{label}: none of the following holds (NOT)</legend>
        <FieldIssues id={errId} issues={nodeIssues} />
        <Node ctx={ctx} path={[...path, 0]} label="Negated" />
        <div className="cond-actions">
          <button type="button" className="button" onClick={() => set((n) => (n.type === "not" ? n.of : n))}>Remove negation</button>
          {onRemove && <button type="button" className="button" onClick={onRemove}>Remove</button>}
        </div>
      </fieldset>
    );

  if (node.type === "fact") return <Fact ctx={ctx} node={node} path={path} at={at} label={label} set={set} onRemove={onRemove} negate={negate} />;

  const items = node.of;
  return (
    <fieldset className="cond-node cond-group" data-path={at}>
      <legend>{label}</legend>
      <label className="cond-inline">
        Match
        <select value={node.type} onChange={(e) => set((n) => ({ ...(n as typeof node), type: e.target.value as "all" | "any" }))}>
          <option value="all">all of (AND)</option>
          <option value="any">any of (OR)</option>
        </select>
      </label>
      <FieldIssues id={errId} issues={nodeIssues} />
      <ol className="cond-items">
        {items.map((_, i) => (
          <li key={i}>
            <Node ctx={ctx} path={[...path, i]} label={`Item ${i + 1}`}
                  onRemove={items.length > 1 ? () => ctx.onChange(updateAt(ctx.root, [...path, i], () => null)) : undefined} />
          </li>
        ))}
      </ol>
      <div className="cond-actions">
        <button type="button" className="button" onClick={() => set((n) => ({ ...(n as typeof node), of: [...items, emptyFact()] }))}>Add condition</button>
        <button type="button" className="button" onClick={() => set((n) => ({ ...(n as typeof node), of: [...items, emptyGroup(node.type === "all" ? "any" : "all")] }))}>Add group</button>
        <button type="button" className="button" onClick={negate}>Negate</button>
        {onRemove && <button type="button" className="button" onClick={onRemove}>Remove</button>}
      </div>
    </fieldset>
  );
}

function Fact({ ctx, node, path, at, label, set, onRemove, negate }: {
  ctx: Ctx; node: DraftFact; path: NodePath; at: string; label: string;
  set: (fn: (n: DraftNode) => DraftNode | null) => void; onRemove?: () => void; negate: () => void;
}) {
  const ids = { kind: useId(), count: useId(), err: useId() };
  const kindInfo = ctx.catalog.kinds.find((k) => k.kind === node.kind);
  const fields = Object.keys(kindInfo?.fields ?? {});
  const kindErr = invalidProps(ctx.issues, `${at}.kind`, `${ids.err}-kind`);
  const countErr = invalidProps(ctx.issues, `${at}.min_count`, `${ids.err}-count`);
  const update = (patch: Partial<DraftFact>) => set((n) => ({ ...(n as DraftFact), ...patch }));
  const setTest = (i: number, t: DraftTest | null) =>
    update({ where: t === null ? node.where.filter((_, j) => j !== i) : node.where.map((x, j) => (j === i ? t : x)) });
  return (
    <fieldset className="cond-node cond-fact" data-path={at}>
      <legend>{label}: fact</legend>
      <FieldIssues id={ids.err} issues={issuesAt(ctx.issues, at)} />
      <div className="cond-row">
        <span className="field">
          <label htmlFor={ids.kind}>Fact kind</label>
          <select id={ids.kind} value={node.kind} {...kindErr.props}
                  onChange={(e) => update({ kind: e.target.value as FactKind, where: [] })}>
            {ctx.catalog.kinds.map((k) => (
              <option key={k.kind} value={k.kind}>{KIND_LABEL[k.kind] ?? k.kind}{k.available ? "" : " (module unavailable)"}</option>
            ))}
          </select>
          <FieldIssues id={`${ids.err}-kind`} issues={kindErr.here} />
        </span>
        <span className="field">
          <label htmlFor={ids.count}>At least (facts per subject-day)</label>
          <input id={ids.count} type="number" min={1} step={1} inputMode="numeric" value={node.min_count} {...countErr.props}
                 onChange={(e) => update({ min_count: e.target.value })} />
          <FieldIssues id={`${ids.err}-count`} issues={countErr.here} />
        </span>
      </div>
      {node.where.length === 0 ? (
        <p className="muted cond-note">Any {KIND_LABEL[node.kind]?.toLowerCase() ?? node.kind} fact counts. Add a test to narrow it.</p>
      ) : (
        <ol className="cond-tests">
          {node.where.map((t, i) => (
            <li key={i}>
              <TestRow ctx={ctx} kind={node.kind} fields={fields} test={t} at={`${at}.where.${i}`} n={i + 1}
                       onChange={(x) => setTest(i, x)} />
            </li>
          ))}
        </ol>
      )}
      <div className="cond-actions">
        <button type="button" className="button" disabled={fields.length === 0}
                onClick={() => {
                  const field = fields[0]!;
                  const type = fieldType(ctx.catalog, node.kind, field) ?? "str";
                  update({ where: [...node.where, { field, op: ctx.catalog.operators[type][0]!, value: "" }] });
                }}>Add test</button>
        <button type="button" className="button" onClick={negate}>Negate</button>
        {path.length === 0 && (
          <button type="button" className="button" onClick={() => set((n) => ({ type: "all", of: [n] }))}>Wrap in group</button>
        )}
        {onRemove && <button type="button" className="button" onClick={onRemove}>Remove</button>}
      </div>
    </fieldset>
  );
}

function TestRow({ ctx, kind, fields, test, at, n, onChange }: {
  ctx: Ctx; kind: FactKind; fields: string[]; test: DraftTest; at: string; n: number; onChange: (t: DraftTest | null) => void;
}) {
  const ids = { field: useId(), op: useId(), value: useId(), err: useId() };
  const type: FieldType | undefined = fieldType(ctx.catalog, kind, test.field);
  const ops = type ? ctx.catalog.operators[type] : [];
  const e = {
    field: invalidProps(ctx.issues, `${at}.field`, `${ids.err}-f`),
    op: invalidProps(ctx.issues, `${at}.op`, `${ids.err}-o`),
    value: invalidProps(ctx.issues, `${at}.value`, `${ids.err}-v`),
  };
  const sources = ctx.catalog.sources;
  const valueControl = () => {
    if (type === "bool")
      return (
        <select id={ids.value} value={test.value} {...e.value.props} onChange={(ev) => onChange({ ...test, value: ev.target.value })}>
          <option value="">Choose…</option>
          <option value="true">true</option>
          <option value="false">false</option>
        </select>
      );
    if (test.field === "source" && test.op !== "in")
      return (
        <select id={ids.value} value={test.value} {...e.value.props} onChange={(ev) => onChange({ ...test, value: ev.target.value })}>
          <option value="">Choose a source…</option>
          {!sources.some((s) => s.source_id === test.value) && test.value && <option value={test.value}>{test.value} (not configured)</option>}
          {sources.map((s) => <option key={s.source_id} value={s.source_id}>{s.name} ({s.source_id})</option>)}
        </select>
      );
    return (
      <input id={ids.value} type="text" inputMode={type === "num" ? "decimal" : undefined} value={test.value} {...e.value.props}
             placeholder={test.op === "in" ? "comma-separated" : undefined}
             onChange={(ev) => onChange({ ...test, value: ev.target.value })} />
    );
  };
  return (
    <div className="cond-row cond-test" data-path={at}>
      <span className="field">
        <label htmlFor={ids.field}>Test {n}: attribute</label>
        <select id={ids.field} value={test.field} {...e.field.props}
                onChange={(ev) => {
                  const t = fieldType(ctx.catalog, kind, ev.target.value);
                  const nextOps = t ? ctx.catalog.operators[t] : [];
                  onChange({ field: ev.target.value, op: nextOps.includes(test.op) ? test.op : nextOps[0] ?? test.op, value: "" });
                }}>
          {!fields.includes(test.field) && <option value={test.field}>{test.field} (unknown)</option>}
          {fields.map((f) => <option key={f} value={f}>{f.replace(/_/g, " ")}</option>)}
        </select>
        <FieldIssues id={`${ids.err}-f`} issues={e.field.here} />
      </span>
      <span className="field">
        <label htmlFor={ids.op}>Operator</label>
        <select id={ids.op} value={test.op} {...e.op.props} onChange={(ev) => onChange({ ...test, op: ev.target.value as Op })}>
          {!ops.includes(test.op) && <option value={test.op}>{OP_LABEL[test.op] ?? test.op} (not for this attribute)</option>}
          {ops.map((o) => <option key={o} value={o}>{OP_LABEL[o]}</option>)}
        </select>
        <FieldIssues id={`${ids.err}-o`} issues={e.op.here} />
      </span>
      <span className="field">
        <label htmlFor={ids.value}>Value{type ? ` (${type === "num" ? "number" : type === "list" ? "item" : type === "bool" ? "yes/no" : "text"})` : ""}</label>
        {valueControl()}
        <FieldIssues id={`${ids.err}-v`} issues={e.value.here} />
      </span>
      <button type="button" className="button cond-remove" aria-label={`Remove test ${n}`} onClick={() => onChange(null)}>Remove</button>
    </div>
  );
}
