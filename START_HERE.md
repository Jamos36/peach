# ARGUS | Orchestrator entry point

Read ARGUS_Development_Roadmap.md before assigning work. This is a planning package. All application tasks start open. No site or endpoint is assumed accessible.

1. Run `python next.py 10A` for the first investigation path. Run `python next.py` for all eligible work. Any list of task IDs selects their prerequisite closure. Requires Python 3.9+ with no external libraries.
2. Use tasks.json as the machine-readable backlog. Assign READY work with a named owner and file boundaries. Record progress in progress.json. Keep the roadmap, task IDs and task definitions synchronized through review.
3. Each progress key is a task ID. Its object requires owner, status and note. Use claimed, blocked, review, site_pending or done. For done, add evidence with a sanitized test report path or reference. Leave planned tasks absent. A site_pending task remains open. Work on other ready branches. A dependency is a completion gate. Contract-based scaffolding can proceed separately without claiming integration success.
4. Only the lead merges progress. Keep customer records, credentials, prompts containing evidence and query results out of this directory. Record counts and internal report references only. Use the checklist in VALIDATION.md.
5. At each handoff record the last reviewed commit, tests, changed dependencies, unresolved assumptions, next task IDs and required site validation. Continue beyond the MVP through 21B and assess 22A–C. Keep optional infrastructure off unless justified.

## Continuation prompt

Read START_HERE.md and the roadmap. Validate the graph. Resume the earliest unblocked investigation milestone, inspect existing work and allocate disjoint tasks. Preserve explicit exclusions. Use the four assigned tools with the documented memory restrictions. Run checks, review implementation and update progress with evidence. Continue through the remaining gates. Report private validation gaps precisely. Never fabricate data or publish alerts during testing.
