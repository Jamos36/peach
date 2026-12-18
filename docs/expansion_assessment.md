# ARGUS | Enterprise expansion assessment (22A–22C)

**Status:** assessment only. START_HERE asks to "assess 22A–C" and to keep optional infrastructure off unless justified. The roadmap gates every expansion on measured demand. No pilot measurements exist yet, so no expansion is justified today, and none has been built.

## 22A · Measure the pilot (Performance)

| Item | State |
|---|---|
| Measurement tooling | Built: 19A per-run limits vs actual peaks, stage p50/p95, throughput, `/performance/compare`; 18A pilot harness records perf summaries; `docs/perf/measurement.md` holds the capacity report template with measured, limit and projected figures in separate tables. |
| Measured pilot (up to the ~1,000-subject population, 1–5 analysts) | **Not run.** Needs authorized sources, real budgets and the site pilot (18A). |
| Up to 20 analysts | **Not run.** Requires authorized concurrent sessions. |
| Projection of larger demand | **Not possible yet.** Projections must be derived from measured runs and labelled as projections; the template forbids mixing them with measurements. |

Next step: run the 18A pilot and the 19A short-versus-five-year comparison on site; fill the capacity template with source-owner limits, GPU budgets, queue delay and bottleneck estimates.

## 22B · Scale-out (Core)

The roadmap says "**if measurements justify expansion**", add PostgreSQL state, distributed leases, partitioned jobs and optional external workers behind existing contracts.

Decision: **not implemented; not justified.** There is no measurement showing the single SQLite database or the single leased worker is a bottleneck. The design keeps the expansion seams in place so the change stays local when it is justified:

- Durable state goes through `argus.db` with numbered SQL migrations and no ORM (D-004). A PostgreSQL backend would replace `Database` and port the migrations; SQL is mostly portable, and SQLite triggers used for invariants would need PostgreSQL equivalents.
- The worker already uses database leases with a per-process instance id, lease expiry and recovery (01D), and job windows commit atomically with idempotent checkpoints. These are the primitives distributed leases and partitioned jobs need.
- The single-container edition must be preserved (roadmap); any scale-out stays optional.

Trigger to revisit: measured worker queue delay or SQLite write contention exceeding a site-set target during the pilot, recorded in the 22A capacity report.

## 22C · Staged cohorts toward 100,000 subjects (Lead)

Decision: **planning deferred; no organization-wide capability added.** Conditions before any cohort expansion:

1. 21A acceptance and site validation complete (currently locally accepted only; see `docs/validation/release_acceptance.md`).
2. A measured 22A report for the current population, with source-owner limits and GPU budgets.
3. Each cohort step has measured capacity, traceable evaluations (18B/18C records) and a rollback plan.
4. Untested scale is recorded as unverified. No synthetic load, no default organization-wide sweep (roadmap and AGENTS.md exclusions); all-employee analysis stays opt-in and scoped.

Optional items named in 22C, each evaluated independently only after the conditions above:

| Item | Current position |
|---|---|
| Scheduled discovery | Not built. Discovery runs inside analyst-launched investigations only. A schedule would create automated analysis of people without an analyst decision; it needs an owner decision and a scope model for recurring runs. |
| Isolated encoder training | Not built. No embedding client exists (08B semantic retrieval reports unavailable); training needs approved data classes, isolation and evaluation on genuinely unseen families (18C). |
| Alternative orchestrators | Not justified. The single leased worker meets the target of 1–5 analysts; revisit only with 22A evidence. |
