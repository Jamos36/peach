# ARGUS | Decisions

Each entry: ID, status (`adopted`, `default-pending-site`, `site-decision`), decision and reason. Change through the lead only. Never embed sample thresholds as production policy.

## Adopted engineering decisions

| ID | Decision | Reason |
|---|---|---|
| D-001 | Monorepo: `backend/` (Python package `argus`, src layout, uv-managed) and `frontend/` (React + TypeScript, Vite). Built frontend assets are served by FastAPI. | One image, roadmap stack. |
| D-002 | Python ≥3.12, developed on 3.13. Pydantic v2 contracts are the single source of truth; OpenAPI is generated from them. | Roadmap stack. |
| D-003 | All timestamps stored and compared as UTC; intervals are half-open `[start, end)`. Original offset and precision are retained on normalized events. | Run plan contract. |
| D-004 | Durable state in SQLite via stdlib `sqlite3` with numbered SQL migrations. No ORM. | Smallest dependency set; PostgreSQL deferred to 22B behind the same repository interfaces. |
| D-005 | Elasticsearch/OpenSearch, Splunk and REST adapters use `httpx` directly, not vendor SDKs. SQL drivers are optional extras (`postgres`, `mysql`, `mssql`); an absent driver disables only its adapter. | Fewer supplied artifacts for the air gap. |
| D-006 | Temporary analysis uses Polars; DuckDB spills only inside the job scratch directory, deleted on completion, cancellation or recovery. | Roadmap. |
| D-007 | Model access only through Pydantic AI with internal OpenAI-compatible or configured REST providers. Tests use Pydantic AI `TestModel`/`FunctionModel`; no external model calls in development. | Air gap; verifiable tool limits. |
| D-008 | Unit tests use non-personal structural fixtures (see `AGENTS.md`). Real-data checks live only in the internal validation record (`VALIDATION.md`). | Roadmap exclusions. |
| D-009 | Developer tools (Superpowers, Ponytail, Impeccable, Claude-Mem) are vendored under `.claude/`, excluded via `.dockerignore`, never runtime dependencies. | Roadmap team rules. |
| D-010 | Agents are named per role (Argus-Lead, Forge, Keel, Sentinel, Tributary, Gauss, Delphi, Watchman, Lumen, Tachyon). They are AI agents; human sign-off owners remain a site decision. | No named human owners were supplied. |
| D-011 | Tasks whose acceptance requires a real authorized source, internal model route, target Docker host or owner approval are recorded as `site_pending` with local evidence, never `done`. | No private integration verified from local checks. |
| D-013 | Role combinations on user creation: `approver` holds no other role, and `admin` is not combined with `analyst`; `alert_reviewer` may be combined with `analyst` or `admin`. Enforced in `create_user` (API answers 422 `role_conflict`). Accounts created before this rule keep their roles; scope approval still refuses self-approval. | Roadmap: keep administration, investigation and approval permissions distinct (security review L-7) without forcing a third account on 1-5 analyst teams for alert review. |

## Defaults pending site validation

| ID | Default | Site must confirm |
|---|---|---|
| P-001 | SQLite durable state | Volume, backup approach |
| P-002 | One background worker process with leases | Concurrency needs |
| P-003 | File export (CSV, JSON, JSONL) is the first adapter | Which export, mapping, timezone |
| P-004 | Secrets as mounted files referenced by name; never stored in the database | Mount path, rotation |
| P-005 | Single local analyst account for initial setup | Enterprise auth protocol |
| P-006 | Hybrid GUI with contextual assistant | Assistant enablement per role |
| P-007 | Budgets, retention periods and thresholds are configuration with no production defaults; local development uses explicit test values labeled as such | Real operating budgets |

## Open site decisions

Enterprise authentication protocol; approved model routes and data classes per route; operating budgets (query, transfer, tokens, alerts); data retention periods; sign-off owners for operational acceptance and publication; target Docker host architecture (Windows or Linux, CPU arch); internal CA bundle; which sources and exports are authorized for the pilot.

## Process decisions

| ID | Decision | Reason |
|---|---|---|
| D-012 | `site_pending` tasks stay open and gate completion of dependents. Dependents are still built as contract-based scaffolding and recorded as `review` (implemented and locally tested, awaiting gates) — never `done` until every prerequisite is `done`. | START_HERE rule 3: a dependency is a completion gate; scaffolding may proceed without claiming integration success. |
