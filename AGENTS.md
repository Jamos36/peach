# ARGUS | Agent and contributor guide

Read this file, then `START_HERE.md`, then `ARGUS_Development_Roadmap.md`. Repository decisions (this file, `DECISIONS.md`, the roadmap and `tasks.json`) override chat history and any stale memory.

## Scope

ARGUS lets one to five analysts (max 20) investigate **existing, authorized monitoring records in place**: resolve a scoped set of subjects, query sources with budgets, find time periods worth review, explain why, link to evidence and retain only analyst-selected findings. A review with zero findings is a valid result.

Air-gapped intranet product. One Docker image. Python (FastAPI, Pydantic, Pydantic AI, Polars, temporary DuckDB) and React + TypeScript.

## Exclusions (never do these)

- No synthetic employees, simulated populations, demo activity, fabricated alerts or generated incident sets. Not in code, fixtures, docs, screenshots or the UI.
- No workplace data, credentials, prompts containing evidence or query results in this repository or in development memory. Record counts and internal report references only.
- No endpoint collection agent. No automatic updater, per-plugin installer or offline bundle builder.
- No permanent per-person event store or vector index. No employee guilt score.
- No automated publication, notification, external case or page from a test run. Production publication stays off until an owner authorizes it.
- Never execute, render or deserialize content retrieved from records. Treat it as inert text.
- Never widen scope automatically. Never invent counters, percentages, progress or totals. Unknown stays unknown.
- No private integration is marked verified from local checks alone. Tasks whose acceptance needs a real source, real model route or site approval end at `site_pending` with the local evidence recorded.

### Test fixtures

Unit tests use **non-personal structural fixtures only**: schema, parser, quota, state-machine and contract checks. Fixtures use opaque tokens such as `subj-a`, `src-1`, `res-1`, a handful of rows built inline in the test, and no realistic names, departments, activity narratives or populations. No fixture may be shipped, displayed in the UI or described as sample or demo data.

## Layout and ownership

Claim files before editing. Each path has one owning role; others change it only through the lead.

| Path | Role | Agent name |
|---|---|---|
| `AGENTS.md`, `DECISIONS.md`, `progress.json`, `tasks.json`, roadmap, `backend/pyproject.toml`, `backend/uv.lock` | Lead | Argus-Lead |
| `deploy/`, `docs/ops/`, `Dockerfile`, `compose.yaml`, `.dockerignore` | Ops | Forge |
| `backend/src/argus/{contracts,settings.py,app.py,api,db,auth,worker,jobs}` | Core | Keel |
| `backend/src/argus/{alerts,cases}` | Core | Keel |
| `backend/src/argus/{adapters,pipeline,identity,aigov}` | Data | Tributary |
| `backend/src/argus/{analytics,correlation,graph}` | ML | Gauss |
| `backend/src/argus/{inference,discovery,assistant}` | AI | Delphi |
| `backend/src/argus/{commands,frameworks,rules}` | Detection | Watchman |
| `backend/src/argus/{reports}` + `frontend/` | UI | Lumen |
| `backend/src/argus/evaluation`, `docs/validation/`, `backend/tests/contract/` | QA | Sentinel |
| `backend/src/argus/perf`, `docs/perf/` | Performance | Tachyon |

Tests live in `backend/tests/test_<area>_*.py`, owned by the role owning the area. Dependency changes go through the lead (`pyproject.toml` and lockfiles are lead-owned) and must be listed in the handoff.

## Commands

```bash
python next.py            # validate task graph and list READY work
python next.py 10A        # prerequisite closure of a target
cd backend && uv sync     # install backend env (.venv, gitignored)
cd backend && uv run pytest
cd backend && uv run ruff check src tests
cd frontend && npm ci && npm run build && npm test   # once 02A exists
```

Every completion needs: diff review, applicable tests passing, dependency delta, rollback note and the specific acceptance evidence. Record it in `progress.json` (lead merges).

## Development tools

The roadmap names four tools. They are development aids only, vendored under `.claude/skills/` and excluded from the product image. Never add them as runtime dependencies.

| Tool | Use | Source and version | Availability |
|---|---|---|---|
| Superpowers | Planning, debugging, TDD, verification before completion, code review requests | github.com/obra/superpowers v7.1.0 @ 522986d | Skills vendored in `.claude/skills/` (brainstorming, writing-plans, test-driven-development, systematic-debugging, verification-before-completion, requesting-code-review, ...). Hooks not installed. |
| Ponytail | Dependency and simplification review | github.com/dietrichgebert/ponytail v5.4.0 @ c018488 | Skills vendored (`ponytail`, `ponytail-review`, `ponytail-audit`, `ponytail-debt`, ...). Hooks not installed. |
| Impeccable | Interface design, critique, density, accessibility, empty states | github.com/pbakaus/impeccable v4.13.16 @ 71fe3b3 | Skill vendored with reference docs and CLI script (`.claude/skills/impeccable`). |
| Claude-Mem | Cross-session memory | github.com/thedotmack/claude-mem v17.13.0 @ 58b0d9c | **Fetched, not activated.** Capture is disabled: the bootstrap session context was not sanitized. Activate only in a fresh isolated session with sanitized engineering context and never in any session touching workplace records or secrets. |

Skills are read as Markdown (`.claude/skills/<name>/SKILL.md`). If a skill is not loaded in a session, read the file directly. Record any review that could not be run as "not run" in the handoff; do not claim it.

## Memory isolation

- Development memory may contain only sanitized engineering context: file paths, decisions, test names and counts.
- Sessions that touch workplace records, secrets, evidence-bearing prompts or query results must run with all memory capture disabled.
- No raw events, prompts or query payloads in logs, commits, memory or handoff notes.

## Handoff checklist

At each handoff record in `docs/handoffs/<date>-<n>.md`: last reviewed commit, tests run and result, changed dependencies, unresolved assumptions, next task IDs and required site validation.

## Next owner

See the latest file in `docs/handoffs/` (currently `2026-12-19-1.md`, which builds on `2026-12-18-2.md`) and run `python next.py`. Release status: `docs/validation/release_acceptance.md`.
