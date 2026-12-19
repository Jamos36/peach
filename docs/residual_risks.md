# ARGUS | Residual risks

Risks that remain after local implementation and testing. Each has an owner role and the action that closes or reduces it. "Site" means it cannot be resolved without the approved environment. Kept current at each handoff.

## Verification gaps (site)

| Risk | Owner | Action |
|---|---|---|
| No connector has been verified against a real authorized source. ES, OpenSearch, Splunk and REST are tested against API-shaped fakes; PostgreSQL and MySQL only against throwaway local servers; SQL Server not at all (no ODBC library here). | Data, QA | 04D/09C per-connector site procedures; record counts in the internal validation record. |
| The Docker image has never been built or run (sandbox cannot mount). Build, load, read-only root, uid ownership, healthcheck and egress denial are verified only at host level. | Ops | 01A/20B site steps in `docs/ops/upgrade_rollback.md`. Windows hosts entirely unverified. |
| No internal model route exercised. All model behaviour (tool calling, structured output, refusals, budgets) is tested with emulated OpenAI-compatible endpoints and Pydantic AI test models. Some servers reject strict tool definitions. | AI | 07A probe on site; approve routes and data classes per task. |
| No real-data quality evidence. Precision, missed cases and review time are unknown until 18A–18C run on authorized, adjudicated cases. | QA, ML | Run the harnesses; report unknowns as unknown. |
| ATT&CK/ATLAS imports tested only with minimal STIX-shaped bundles; ATLAS.yaml unsupported (no PyYAML). | Detection | 13A site import of the supplied snapshots. |
| Report files (PDF, DOCX, XLSX) were never opened in real office software. | UI | Open each format on site before relying on it. |

## Design risks accepted for now

| Risk | Mitigation in place | Owner |
|---|---|---|
| Heuristic redaction (`redact_secrets`, `category`) can miss secret formats or keep a sensitive short value. | Categorical keys, length caps, pseudonymised identifiers, isolation gate marker scans; model data-class gates. | AI, QA |
| Prompt injection through record content. | Fixed tool sets, delimited untrusted sections, scope-checked tools, citation re-verification, gate tests per model path. Residual: a model may still produce misleading hypotheses, which is why outputs are labelled hypotheses and claims are challenged (08C). | AI |
| Identity resolution depends on directory quality; shared or reassigned accounts stay unresolved and reduce coverage. | Unresolved reasons are reported and counted before sign-off (09C). | Data |
| File-export rejections whose timestamp cannot be read (unknown day) are still reported to every window of that source, so such a row marks every detailed day `missing_fields`; dated rejections are attributed to their UTC day. | Per-day attribution (04D follow-up); undated rows are counted by reason in `account()`. | Data |
| Undeclared retention (Splunk, REST) or covered period (file export) leaves days the source no longer holds reading as zero. | Optional `retention_days` / `covered_from`-`covered_to` in the approved definition; site procedure requires declaring them. | Data, Ops |
| Splunk mapping validation samples `field_check_rows` most recent events: a subject field renamed only recently fails older windows too (failed, never zero), and a field absent from the sample but present earlier is reported missing. | Conservative by design; tune `field_check_rows`; native `fieldsummary` at approval. | Data |
| `ru_maxrss` is a process-wide peak and the default worker shares the API process. | Labelled in reports; run `python -m argus.worker` separately for cleaner measurement. | Performance |
| Pre-guard images do not refuse a newer database. | Builds since `SchemaTooNew` refuse; `schema_check.py` before every start. | Ops |
| Login throttling and the setup loopback check rely on the client address; a misconfigured proxy (`FORWARDED_ALLOW_IPS=*`) weakens them. | Startup warning, setup token, documentation. | Core, Ops |
| Admin-to-content escalation: an admin can create accounts and assign roles, so a determined admin could create an analyst account and wait to be added to a case. | Admins read no case content; accounts an admin creates carry a one-time password the user must change; an admin may make only an existing analyst member the owner of a case (never an account of their choosing); account creation, role changes and owner assignment are audited. Membership is granted only by the case owner. A case whose analyst members have all left cannot be reassigned through the API (site recovery procedure). | Core, Ops |
| Enterprise authentication not implemented (local accounts only). | Open site decision; adapter seam documented. Account management (list, roles, reset, disable, session revocation) added in 21B follow-up. | Core |
| Two HTTP client stacks (httpx and httpx2) are installed because of upstream dependencies; Pydantic AI v3 will drop `httpx`, requiring an `httpx2` egress client. | Egress client is centralised in `argus.net`. | Core |
| One frontend test failed once during the final full run while the backend suite loaded the machine and passed in three immediate reruns; the test was not identified (possible timing sensitivity). | Re-run on failure; identify with `npx vitest run --reporter=verbose` if it recurs. | UI |
| Frontend bundle exceeds 500 kB (one chunk). | Acceptable for an intranet; code-splitting is a follow-up. | UI |

## Owner decisions still open

Production publication (D-014, D-020 ceilings), approved model routes and data classes, budgets and retention periods, sign-off owners, enterprise auth protocol, target host architecture, CA bundle, authorized sources, every site configuration file listed in `docs/ops/operator_guide.md`.
