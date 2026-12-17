# Internal pilot record
Keep the completed record inside the approved intranet. Use one record per immutable configuration.

- Build / configuration hash / run ID / reviewer / approval reference / time
- Source scopes, current retention, historical access, expected exclusions, clock offsets
- Model route, policy, prompt revision, framework snapshots, model logging and retention
- Local memory, disk, queries, tokens, concurrency, runtime and alert budgets
- Dataset eligibility and sampling basis, visible history versus requested five years
- Expected result from independent native queries or adjudicated history, recorded separately from AI input

| Check | Evidence to record | Release condition |
|---|---|---|
| Single subject | Native source count, accepted, rejected, excluded, repeated records and gaps | Every discrepancy explained |
| Pilot list | Imported, unique, resolved, eligible, completed, partial and failed subjects | No unauthorized widening or silently lost subjects |
| Coverage | Available intervals, rows processed per stage, LLM subset, unknown denominators | All incomplete analyses visibly marked |
| Evidence | Recomputed timestamps, counts, context, cited event availability | No unsupported assertion presented as verified |
| Quality | Relevant windows in top K, known incidents missed, duration overlap, analyst minutes, false positives | Reviewer sets targets before the run. Unlabeled metrics stay unknown |
| Failure | Disconnect a permitted test integration, stop the worker, cancel, recover and repeat one window | No duplicate finding, cross-case leak or false completion |
| Resource use | Peak RSS and scratch, total bytes, data-source latency, tokens and runtime | Within ceilings or paused with a checkpoint |
| Cleanup | Inspect scratch, database, logs, browser, gateway and development capture | Only approved records and metadata remain |
| Publication | Try test, unapproved, changed and over-budget versions through each entry point | Zero unauthorized notices, cases or alerts |
| Deployment | Rebuild with supplied packages only, restore prior compatible image and data | Rollback preserves authorized findings and permissions |

Record pass, fail, unavailable or pending for every check, with an owner and follow-up. No aggregate pass if a mandatory check remains unresolved. No fabricated histories or substitute monitoring services. Use non-personal schema, parser, quota and state-machine unit checks for local development.
