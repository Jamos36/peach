# Performance measurement (19A)

What ARGUS measures for each investigation run, how, what the numbers mean, and how a site runs the five-year check and fills the 22A capacity report. Real measurements need authorized sources and approved runs. They stay in the internal pilot record (`VALIDATION.md`), never in this repository. This file describes the procedure only.

Tuning knobs, trade-offs and the dependency review (19B) are in `tuning.md`.

Code: `backend/src/argus/perf/` (`recorder.py` for recording, `report.py` for the report and comparison, `routes.py` for the API). Storage: migration `0028_perf.sql`.

## What is recorded

The worker measures every attempt of every job (`argus.perf.measured_job` around the runner). Measurement records only durations, counts, byte sizes, fixed stage names and source ids. It never records events, field values, query text or prompts. If measurement fails, the failure is logged by type name and the job's outcome does not change.

### Stage timings

Each stage keeps the following per source:

- observation count and error count (an error means the timed block raised)
- total and maximum duration
- rows and bytes, for stages that count them
- the stored durations

| Stage | What one observation is | Rows | Bytes |
|---|---|---|---|
| `retrieval.page` | one page fetch from the adapter (source latency; throttle waits excluded) | - | - |
| `retrieval.aggregate`, `retrieval.snapshot`, `retrieval.retention_floor` | one planner source call (retries are separate observations) | - | - |
| `normalize` | frame build, validation and buffering of one page | events in the page | - |
| `window.detailed`, `window.aggregate`, `window.retention` | one window end to end: scan, features and commit. A window refused by a budget check is an error observation | events (single-source runner) | - |
| `spill` | one parquet spill part written to scratch | rows spilled | bytes written |
| `spill.aggregate` | DuckDB aggregation over the spilled parts of one window | - | - |
| `analytics` | the 06A/06B analysis pass of the job | - | - |
| `discovery.review` | the 07C background review pass (its model calls are also timed below) | - | - |
| `inference.queue_wait` | time from asking the scheduler for a slot to admission | - | - |
| `inference.call` | one admitted model call, from admission to release | - | - |

Durations are stored exactly while a stage has at most 2,048 observations in an attempt. After that the stage keeps a uniform reservoir sample of 2,048 durations (Algorithm R, seeded by job, attempt and stage) and the report labels it `reservoir`. Count, total and maximum stay exact either way.

**p50 and p95** are nearest-rank percentiles over the stored durations: rank = ceil(p/100 × n), with no interpolation. Each value is an observed duration.

**Throughput:**

- `rows_per_second` is rows divided by the stage's total time.
- `per_hour` is observations per hour of stage time. For window stages this is windows per hour.
- The run-level figure is windows processed divided by the measured wall time of all attempts.

### Measured peaks (per attempt)

| Peak | Source | Meaning |
|---|---|---|
| `rss_sampled_bytes` | `/proc/self/statm`: at the start, every 0.5 s, at the end | Highest process RSS seen while the job ran |
| `rss_baseline_bytes` | `/proc/self/statm` at the start | Process RSS before the job's work |
| `process_maxrss_bytes` | `getrusage(RUSAGE_SELF).ru_maxrss` at the end | Peak RSS of the whole process since it started |
| `scratch_job_bytes` | every `JobContext.check_scratch` | Largest measured scratch use of the job, recorded before the quota decision |
| `scratch_total_bytes` | the same checks | Largest measured scratch use of all jobs |
| `frame_buffer_bytes` | `WindowBuffer.add` | Largest in-memory Polars frame buffer of one window (`estimated_size`) |

A peak that could not be read is absent from the report, never zero. On a host without `/proc` the report shows RSS as `not_measured`.

The attempt's state is written to the database every 10 s and again at the end. If the process dies, the last periodic write remains and that attempt's `ended_at` stays null.

### Caveats

- **RSS is per process, not per job.** With `ARGUS_WORKER_IN_PROCESS=true` (the default), the API and the worker share one process. Analyst requests running at the same time add to the sampled RSS. Run measurement windows with the worker as a separate process (`python -m argus.worker`, `ARGUS_WORKER_IN_PROCESS=false`) when you need job-only figures, and record which mode was used.
- **`ru_maxrss` only rises.** It is the lifetime peak of the process, which includes earlier jobs and startup. Use `rss_sampled_bytes` minus `rss_baseline_bytes` for the job's own growth. That figure is an approximation: it misses spikes shorter than the 0.5 s sampling interval between samples.
- **Transfer bytes** are the size of the normalized results received (`source<i>_transfer_bytes`, from the 04B accounting), not wire bytes. Both the planner and the single-source runner count them, and one query per source call (for a detailed scan, one per page fetch that contacts the source), through `argus.pipeline.runner.SourceSpend`. A source with no counted call reports `not_measured`.
- **Tokens** come from the 07C inference ledger. Responses without token counts are counted separately and named in the metric's note.
- **Limits:**
  - Plan budgets are the effective ones, including the latest revision.
  - Settings limits (`ARGUS_SCRATCH_QUOTA_BYTES`, `ARGUS_SCRATCH_TOTAL_BYTES`, `ARGUS_PIPELINE_MEMORY_BYTES`) are the API process's current settings.
  - The memory limit is the container cgroup limit when one is set.
  - Anything not configured shows as `unset`. Nothing is inferred.
- **Durations use the monotonic clock of the process.** Stage times overlap: a window contains its pages, normalization and spill. Do not add up stage totals.

## API

Both routes are for case members only. Anyone else gets 404, and the refusal is audited.

- `GET /api/v1/investigations/{job_id}/performance` returns:
  - `metrics`: limit and actual for each measure, with `limit_state` set/unset, `actual_state` measured/not_measured, `actual_kind` total/peak, and `within_limit` (null when either side is unknown)
  - `stages`: count, errors, p50/p95/max in ms, rows, bytes, throughput and sampling label
  - `attempts`: peaks per attempt
  - `throughput`
  - `checkpoint`: state, the worker's progress note, windows committed, total and remaining, and the remaining scope. The remaining scope is the plan interval minus committed checkpoints, per source, as half-open UTC ranges. It is null when retention has purged the checkpoints.
- `GET /api/v1/performance/compare?a=<job>&b=<job>` returns both reports and the deltas (b − a). Deltas appear only where both runs measured the value. The response includes comparability flags: same budgets, same sources, same mode, and the interval length of each run. It answers `409 not_measured` when either run has no measured attempt.

## Site procedure: short and long windows, five-year run

Run this under an approved test-mode plan, inside the approved environment, with memory capture disabled.

1. **Fix the configuration.** Record the following in the internal record: build, configuration hash, worker mode (in-process or separate), container memory limit, scratch quotas, pipeline memory and batch rows, and the plan budgets (queries and transfer bytes per source, rows, tokens, model requests, elapsed). Use the same budgets for every run in the comparison.
2. **Short window.** Launch one subject (or the approved list) over a short interval, for example 30 days, on the authorized sources. After it ends, save `GET .../performance`. Record counts and figures only, in the internal record.
3. **Long window.** Launch the same subjects, sources, mode and budgets over five years, or over the visible history if it is shorter. Record the visible history against the requested five years.
4. **Check the result.** The run has two acceptable outcomes:
   - It completes, and every metric with a set limit has `within_limit = true`.
   - It stops (partial or paused) and the report shows an accurate checkpoint. Check that:
     - `windows_committed` equals the committed windows in `/subjects`
     - `windows_remaining` is `windows_total − windows_committed` (null if the total was never measured)
     - every `remaining` range matches the worker's note and the not-committed days in `/subjects/days`

   Then resume once after raising a budget (`PATCH .../budgets`). Confirm that the resume skips committed windows and that the remaining scope shrinks.
5. **Compare.** Save `GET /performance/compare?a=<short>&b=<long>`. Record in the internal record:
   - the metric deltas and stage p50/p95
   - windows per hour
   - rows per second for `retrieval.page`, `normalize` and `window.*`
   - peak RSS, scratch and frame buffer, each against its limit
6. **Clean up.** Confirm scratch is empty after the run (`VALIDATION.md` cleanup check). Perf tables hold only names, numbers and timestamps, and are deleted with the job.

Record pass, fail, unavailable or pending for each step. A run that was not performed is `pending`, never estimated.

## 22A capacity report template

Keep measured and projected figures in separate tables. Projection is allowed only from measured inputs, and every projection names its formula and inputs. Untested scale is recorded as unverified.

### A. Measured (from performance reports and the internal record)

| Item | Value | Unit | Run / report reference | Configuration hash | Notes |
|---|---|---|---|---|---|
| Subjects in the measured run | | count | | | eligible vs. requested |
| Concurrent analysts in the session | | count | | | authorized sessions only |
| Source latency p50 / p95 (`retrieval.page`) per source | | ms | | | |
| Windows per hour (run) | | windows/h | | | |
| Rows per second (`normalize`) | | rows/s | | | |
| Peak RSS sampled / baseline / ru_maxrss | | bytes | | | worker mode |
| Peak scratch (job, total) vs. quota | | bytes | | | |
| Spill bytes | | bytes | | | |
| Tokens, model requests; `inference.queue_wait` p95 | | tokens / count / ms | | | route |
| Source queries and transfer bytes per source vs. budget | | count / bytes | | | |
| Stops: state, remaining windows, remaining ranges | | | | | |

### B. Limits (owners' figures, not measured here)

| Limit | Value | Owner / approval reference |
|---|---|---|
| Source-owner query and transfer limits per source | | |
| GPU / model route budget (tokens per minute, concurrency) | | |
| Container memory and scratch volume | | |
| Retention and analyst review capacity | | |

### C. Projected (derived; never mixed with A)

| Demand scenario | Formula and measured inputs used | Projected value | Bottleneck estimate | Confidence / unverified parts |
|---|---|---|---|---|
| N subjects × history | e.g. windows = subjects-sources × days; time = windows ÷ measured windows/h | | | |
| 20 analysts | queue delay from measured `inference.queue_wait` and route concurrency | | | |

A projected value never becomes a measured one. Re-measure before any expansion decision (22B).
