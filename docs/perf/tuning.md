# Performance tuning (19B)

This file lists the tuning changes, the knobs they add, the trade-offs, the decisions not to tune, and the dependency review. Every knob is unset by default. Unset keeps the untuned behavior; it is not a production recommendation. A site chooses values only after measuring with the 19A procedure (`measurement.md`). Real figures go in the internal pilot record, never in this repository.

## How equivalence is proven

Each optimization is tested against the code path it replaced, on the same small scope (`backend/tests/test_perf_tuning.py`):

- **Adapter level.** The replaced code is copied into the test as the reference. The test compares every page field: events and their evidence locators, counts, coverage, warnings and cursors. It also resumes from every cursor. For aggregates it compares buckets, coverage and notices.
- **Run level.** The test runs two planned runs (survey and exhaustive) through the real worker on an identical authorized scope, one with untuned settings and one with every knob set. It compares them with the 09C reconciliation (`argus.evaluation.reconcile.compare`), which must report zero differences on examined days and identical gaps. It also requires the committed checkpoint rows (counts and snapshot markers) and per-subject coverage rows to be equal.

The fixtures are a handful of inline rows. They prove the results are the same. They say nothing about speed at scale. The before/after evidence below is therefore given as work counts, not timings.

## Changes

| Change | Before | After | Evidence (local, tiny fixtures, not representative) |
|---|---|---|---|
| file_export paging read-ahead (`file_export_read_ahead_pages`) | Every page re-read and re-mapped the whole staged copy: O(rows × pages) per window | One scan serves up to N pages (it keeps the N·page + 1 smallest rows) | 4-page read-ahead: scans per window fall from one per page to ceil(pages / 4). Pages are identical (test `test_read_ahead_*`) |
| file_export aggregate index (`file_export_aggregate_index_rows`) | Every aggregate call (the planner makes one per day gap) re-scanned the staged copy | One scan per subject and field set builds sorted per-subject timestamps. Each aggregate is answered by bisection | Aggregate results identical for day/hour buckets, partial days, out-of-file intervals, read-bound truncation, row cap, cancel and removed copy. Whole run (two sources, 3 days): staged-copy scans 12 → 8 (survey) and 24 → 16 (exhaustive) |
| Page size separate from batch size (`pipeline_page_rows`) | The page size requested from the source was always `pipeline_batch_rows` | Page size can be set separately; frames are still converted in batches of at most `pipeline_batch_rows`. The planner's page-count check uses the page size | Tuned run (page 3, batch 2) reconciles with the untuned run (page = batch = 4) |
| Invalid-row tally vectorized (runner) | Python loop over every invalid row | One Polars `group_by(..., maintain_order=True)` per batch, then one mark per (subject, reason) | Invalid counts and per-subject states and reasons identical to the row loop, with batch boundaries (test `test_vectorized_invalid_tally_equals_the_row_loop`) |

### Trade-offs of each knob

- **`ARGUS_FILE_EXPORT_READ_AHEAD_PAGES`**
  - Memory: about N pages of normalized events (N × page rows) held at once, outside the window buffer's accounting. The window buffer still bounds frames.
  - Speed: rescans of the staged copy drop by a factor of N.
  - Cancel: checked between pages, as before.
  - When it helps: only for windows with more than one page. A sparse day is one page whatever N is.
- **`ARGUS_FILE_EXPORT_AGGREGATE_INDEX_ROWS`**
  - Memory: 8 bytes per in-scope mapped row (all intervals), per subject and field set, kept for the adapter's lifetime (one run). While it is being built the timestamps are Python integers (about 40 bytes each) up to the cap.
  - Cap: past the cap the index is dropped and every aggregate scans again, exactly as when the knob is unset. Set the cap from the staged file's measured row count and the container memory limit.
  - Failures: a staged-copy failure, a cancel or a removed copy falls back to the scan, which reports them as before.
  - What it does not reduce: snapshot markers and detailed pages still scan the copy (see below).
- **`ARGUS_PIPELINE_PAGE_ROWS`**
  - Effect: larger pages mean fewer source queries (query budgets and source-owner limits), more bytes per call and a longer time to the first page.
  - Memory: one page is held while it is converted.
  - Caps: the source's `max_page_size` still caps it. `pipeline_batch_rows` still bounds each Polars frame.

## Checked and not changed

- **Pushdown.**
  - Aggregates are already pushed down where the source can do it: SQL grouped `COUNT` per bucket, Elastic and Splunk native aggregations.
  - file_export computes aggregates locally (now indexed). REST has no aggregate.
  - Scope (subjects, interval, tenant) is already pushed into every source query.
- **Projection.**
  - Elastic and Splunk request only the source fields of the requested targets (`FieldMapping.source_fields`).
  - SQL selects every approved view column. It is deliberately not projected: `RecordMapper` validates every mapped field whatever was requested, so row rejection does not depend on the requested fields. A projected SELECT would accept rows that are rejected today (for example an invalid pid in an unrequested column), and counts would change. Projection there is a semantic decision (owner: Data), not a tuning.
  - The pipeline frame drops command-line text already (schema.py).
- **Snapshot markers on file_export.** The marker is a SHA-256 over the in-scope events of the requested interval. The planner asks for one per day gap, and each is a full scan. Indexing it would change the marker format, and markers stored by earlier runs would then read as "source changed" on resume. Left as the next candidate. It needs a site measurement showing file_export snapshot time matters, plus a versioned marker.
- **Backpressure.**
  - The runner pulls pages one at a time from the adapter's async iterator. A page is fetched only after the previous one is buffered (test `test_pages_are_pulled_one_at_a_time`).
  - The window buffer is bounded by `pipeline_memory_bytes` and spills to DuckDB inside the scratch quota.
  - The inference queue is bounded per provider (`max_concurrent`, `max_queued`; a full queue refuses).
  - The worker runs one job at a time (P-002).
  - No unbounded queue was found.
- **Concurrency.**
  - Sources and windows run one after another inside a job, and DuckDB uses one thread.
  - Parallel source fetching was not added. Source-owner limits and the per-source throttle are the binding constraint, the budget and checkpoint order depend on sequential calls, and no measurement shows idle CPU waiting on sources.
  - Reconsider with a 19A report showing `retrieval.page` dominating while CPU is idle.
- **Durable bookkeeping per source call.** A local cProfile of the pipeline and reconciliation tests (tiny fixtures, WSL development host, not representative) puts most of the wall time in SQLite transactions, not in data work:
  - `JobContext.spend`: a durable budget write plus a read-back on every page and query
  - `raise_if_cancelled`: a lease heartbeat plus a job read on every page
  - window commits

  This is by design. Budgets and cancellation must survive a crash and be honoured between pages. Batching them would change crash and resume semantics (owner: Core). Reconsider only if a 19A report from an approved run shows these costs are comparable to `retrieval.page` latency.
- **Native extensions (Rust).** Not added. No CPU hotspot has been measured at scale (AGENTS.md: native code only after profiling and parity).
  - A profile of the local pipeline tests shows parsing and pydantic model construction in the adapters. At fixture size this is not a measurement.
  - Revisit only with a 19A report from an approved run showing `normalize` or adapter CPU as the bottleneck, and with a parity test against the Python path.

## Dependency review

Method: imports in `backend/src`, the build and deploy files, `uv.lock` and `deploy/requirements-runtime.txt`, and the frontend `package.json` against `src/` and the configuration. (Ponytail audit/debt style review, run manually from the vendored skill text.)

### Backend runtime

| Dependency | Used by | Verdict |
|---|---|---|
| fastapi, starlette (via fastapi) | API (starlette imported directly in 3 modules; fastapi pins it) | keep |
| uvicorn | Dockerfile `CMD` | keep |
| pydantic, pydantic-settings | contracts, settings | keep |
| polars | pipeline, analytics | keep |
| duckdb | spill aggregation (`pipeline/buffer.py`, D-006) | keep. Polars' streaming engine could aggregate the parquet parts, but it has no equivalent of DuckDB's `memory_limit` plus `max_temp_directory_size` cap, which enforces the job's scratch quota during aggregation |
| httpx | REST/Elastic/Splunk adapters, inference clients | keep |
| pydantic-ai-slim | inference, assistant, summaries | keep |
| **`[openai]` extra of pydantic-ai-slim** | pulls `openai` and **`tiktoken`** | **change.** `tiktoken` is used only by pydantic-ai's OpenAI embeddings and realtime token counting. ARGUS uses neither (chat models only). It brings `regex`, `requests`, `urllib3` and `charset-normalizer`, and it would fetch encoding files from the internet if it were ever called, which an air-gapped host cannot do. `openai` is imported directly (`inference/clients.py`) and should be a direct dependency |
| httpx2, httpcore2, httpx2-jsfetch (via pydantic-ai-slim/openai) | the SDKs' HTTP stack | keep for now. Two HTTP stacks are installed (httpx and httpx2). Moving ARGUS code to httpx2 would drop httpx and httpcore, but it touches every adapter and the inference clients with no measured gain. Recorded as debt |
| genai-prices, griffelib, logfire-api, opentelemetry-api, pydantic-graph | required by pydantic-ai-slim | keep (not optional upstream) |

Proposed `backend/pyproject.toml` edit (lead-owned; not applied):

```diff
 dependencies = [
   ...
-  "pydantic-ai-slim[openai]>=0.4",
+  "pydantic-ai-slim>=2.82",
+  "openai>=3.67,<4",  # imported directly by argus.inference.clients; same range pydantic-ai-slim[openai] requires
   ...
 ]
```

Then run `uv lock` and regenerate `deploy/requirements-runtime.txt` and the inventory (20B). This removes five runtime packages: tiktoken, regex, requests, urllib3, charset-normalizer. Ops (Forge) would also drop the tiktoken row and the "tiktoken encoding files" optional supply item from `deploy/inventory` and `docs/ops/supply_directory_map.md`.

Checked locally: with `tiktoken`, `regex`, `requests`, `urllib3` and `charset_normalizer` blocked from import, `argus.app`, `argus.inference.clients` and `pydantic_ai.models.openai` import, and the inference, scheduler, probe and assistant tests pass.

Optional extras (`psycopg`, `pymysql`, `pyodbc`) are imported lazily by `adapters/sql/dialects.py` (D-005): keep. Dev group (`pytest`, `ruff`): keep.

### Frontend

Every dependency is used: react, react-dom, react-router (32 modules), vite, @vitejs/plugin-react, typescript, vitest, jsdom (test environment), @testing-library/react and user-event (tests). `@testing-library/dom`, `@types/react` and `@types/react-dom` are peer dependencies of `@testing-library/react` 16 and are needed for type checking. Nothing is removed.
