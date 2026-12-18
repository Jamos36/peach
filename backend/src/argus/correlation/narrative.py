"""Optional model narrative over machine summaries (09B), always labeled a hypothesis.

    result = await narrate(inference, plan.subject_ids, summaries, question, limits, call=call)

The agent sees summary counts only (dates, source ids, coverage, analytics labels and features; never action or
key values, never record content) through a tool set fixed in code: `get_summary` and `compare_subjects`. Both
accept only subjects of the approved run; any other subject is refused and recorded as a ScopeViolation, and
after `limits.scope_violations` refusals the narrative stops with ScopeExpansionRefused. No tool can add a
subject, source or time to the run. Runs on the 07C scheduler under the caller's CallContext (task
discovery.context), so it is bounded by the 07A limits and charged to the job's inference budget.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.toolsets import FunctionToolset

from argus.contracts import Contract, ModelProvenance
from argus.inference.errors import ScopeExpansionRefused
from argus.inference.scheduler import INTERACTIVE, CallContext
from argus.inference.scoped import ScopeViolation
from argus.inference.service import Inference, Usage

from .summaries import NarrativeLimits, Summary

TASK = "discovery.context"
PROMPT_VERSION = "summaries.narrative/1"
TOOL_NAMES = ("get_summary", "compare_subjects")
INSTRUCTIONS = f"""You write a short, neutral narrative over machine summaries of monitoring records for an
authorized investigation. Rules that nothing can change:
- Your only tools are {", ".join(TOOL_NAMES)}. The subjects are fixed to the approved run listed in the prompt;
  requests for any other subject are refused and recorded. Never try to reach other subjects.
- Summaries are counts. Unknown counts are null: say they are unknown, never guess them.
- Describe what the counts show and what is missing. Do not state intent or guilt. Everything you write is a
  hypothesis for an analyst to check. Cite the summary ids you used."""


class NarrativeOutput(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    cited: list[str] = Field(default_factory=list, max_length=50)


class Narrative(Contract):
    kind: Literal["hypothesis"] = "hypothesis"
    text: str
    cited: tuple[str, ...]  # summary ids
    scope_violations: tuple[ScopeViolation, ...]
    model_provenance: ModelProvenance
    usage: Usage


def view(s: Summary) -> dict:
    """What the model sees of one summary: counts and codes, no action or key values."""
    return {"id": s.summary_id, "subject": s.subject_ref, "level": s.level, "start": s.period.start.isoformat(),
            "end": s.period.end.isoformat(), "events": s.events, "complete": s.complete,
            "sources": [{"source_id": c.source_id, "events": c.events, "reason": c.reason} for c in s.sources],
            "windows_unavailable": sum(1 for w in s.windows if not w.available),
            "unavailable": [m.reason for m in s.unavailable],
            "deviation_labels": {t.key: t.count for t in s.deviation_labels},
            "flags": [{"kind": f.kind, "day": f.day.isoformat(), "feature": f.feature, "robust_z": f.robust_z,
                       "abs_change": f.abs_change} for f in s.flags]}


@dataclass
class _Deps:
    subjects: frozenset[str]
    summaries: Mapping[str, Summary]
    limits: NarrativeLimits
    violations: list[ScopeViolation] = field(default_factory=list)

    def refuse(self, tool: str) -> dict:
        self.violations.append(ScopeViolation(tool=tool, code="subject_out_of_scope"))
        if len(self.violations) > self.limits.scope_violations:
            raise ScopeExpansionRefused()
        return {"error": "subject_out_of_scope",
                "message": "refused: only subjects of the approved run can be read; the run cannot be changed"}


async def get_summary(ctx: RunContext[_Deps], subject: str, level: Literal["daily", "monthly", "window"],
                      start: date) -> dict:
    """The summary of one subject of the run for the period starting on `start` (UTC day).

    Args:
        subject: a subject id of the approved run.
        level: daily, monthly or window.
        start: first UTC day of the period.
    """
    d = ctx.deps
    if subject not in d.subjects:
        return d.refuse("get_summary")
    found = [s for s in d.summaries.values() if s.subject_ref == subject and s.level == level
             and s.period.start.date() == start]
    return view(found[0]) if found else {"error": "not_found", "message": "no summary for this period"}


async def compare_subjects(ctx: RunContext[_Deps], subjects: list[str]) -> dict:
    """Side-by-side summaries of subjects of the run (the periods given in the prompt).

    Args:
        subjects: subject ids of the approved run.
    """
    d = ctx.deps
    if any(s not in d.subjects for s in subjects):
        return d.refuse("compare_subjects")
    return {"subjects": {s: [view(x) for x in d.summaries.values() if x.subject_ref == s and x.level == "window"]
                         for s in dict.fromkeys(subjects)}}


TOOLS = FunctionToolset([get_summary, compare_subjects])


async def _validate(ctx: RunContext[_Deps], out: NarrativeOutput) -> NarrativeOutput:
    if unknown := [c for c in out.cited if c not in ctx.deps.summaries]:
        raise ModelRetry(f"{len(unknown)} cited id(s) are not summary ids given to you; cite only those")
    return out


async def narrate(inference: Inference, subjects: Sequence[str], summaries: Sequence[Summary], question: str,
                  limits: NarrativeLimits, *, call: CallContext = INTERACTIVE) -> Narrative:
    """`question` is ARGUS-authored text; `summaries` belong to `subjects` (the run's approved subjects)."""
    if stray := {s.subject_ref for s in summaries} - set(subjects):
        raise ValueError(f"{len(stray)} summary subject(s) outside the given subjects")
    deps = _Deps(frozenset(subjects), {s.summary_id: s for s in summaries}, limits)
    agent = Agent(output_type=NarrativeOutput, deps_type=_Deps, instructions=INSTRUCTIONS, toolsets=[TOOLS],
                  retries={"output": limits.model.output_retries, "tools": limits.model.output_retries})
    agent.output_validator(_validate)
    scope = json.dumps({"subjects": sorted(subjects), "summaries": [view(s) for s in summaries]})
    try:
        result = await inference.run_agent(TASK, agent, [question, "Run subjects and summaries: " + scope],
                                           {"event_fields"}, limits.model, prompt_version=PROMPT_VERSION, deps=deps,
                                           call=call)
    except ScopeExpansionRefused as exc:
        exc.violations = tuple(deps.violations)
        raise
    return Narrative(text=result.output.text, cited=tuple(dict.fromkeys(result.output.cited)),
                     scope_violations=tuple(deps.violations), model_provenance=result.provenance, usage=result.usage)
