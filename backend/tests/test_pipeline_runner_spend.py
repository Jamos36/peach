"""Per-source spend of the single-source runner (browser e2e finding): reconciliation, the budgets tab and the
budget stop read `source<i>_queries` / `source<i>_transfer_bytes`, which only the aggregate-first planner wrote,
so a single-source run showed queries "unknown" while its progress counted source requests, and its per-source
budgets were not enforced. Both runners now count one query per page fetch that contacts the source and the
transferred page bytes under the same keys, and refuse a call once a per-source budget is spent.
Structural fixtures only."""

from datetime import timedelta

from _worker_support import T0, Clock, job, make_db, queued_job, settings

from argus.contracts import Budgets, CoverageRecord, CoverageState, NormalizedEvent, Page, PageCounts
from argus.db import ts
from argus.pipeline import KIND, SourceBinding, run
from argus.worker import Runner, Worker

PROV = {"adapter": "fake", "adapter_version": "0", "retrieved_at": T0.isoformat()}


def ev(day: int, hour: int) -> NormalizedEvent:
    return NormalizedEvent.model_validate({
        "source_id": "src-1", "timestamp": (T0 + timedelta(days=day, hours=hour)).isoformat(),
        "timestamp_precision": "microsecond", "subject_ref": "subj-a", "resource": "res-1", "action": "act-1",
        "mapping_version": "map-1:1", "provenance": PROV})


class Paged:
    """Two events per page; every page but the last names a next cursor (as real adapters do)."""

    def __init__(self, events):
        self.events, self.fetches = events, 0

    async def stream_pages(self, request):
        rows = [e for e in self.events if request.interval.contains(e.timestamp)]
        chunks = [rows[i:i + 2] for i in range(0, len(rows), 2)] or [[]]
        for n, chunk in enumerate(chunks):
            self.fetches += 1
            last = n == len(chunks) - 1
            yield Page(events=tuple(chunk), counts=PageCounts(returned=len(chunk)), next_cursor=None if last else f"c{n}",
                       coverage=(CoverageRecord(source_id="src-1", subject_ref="subj-a", interval=request.interval,
                                                stage="retrieval", state=CoverageState.examined),) if last else (),
                       truncated=False, resumable=True)

    async def cancel(self, run_id):
        pass


EVENTS = [ev(0, h) for h in (1, 2, 3)] + [ev(1, 4)]  # day 0: two pages, every other day one page


def _go(tmp_path, budgets: Budgets | None = None):
    s = settings(tmp_path, scratch_quota_bytes=10_000_000, scratch_total_bytes=20_000_000,
                 pipeline_memory_bytes=50_000_000, pipeline_batch_rows=2)
    db = make_db(s)
    job_id = queued_job(db, kind=KIND)
    if budgets is not None:  # a raise-only revision, as PATCH /investigations/{id}/budgets writes it
        with db.transaction() as conn:
            conn.execute("INSERT INTO budget_revisions (job_id, revision, budgets_json, actor, reason, created_at) "
                         "VALUES (?, 1, ?, 'user-a', 'reason-a', ?)", (job_id, budgets.model_dump_json(), ts(T0)))
    adapter = Paged(EVENTS)
    w = Worker(s, db, runners={}, clock=Clock())
    assert w.startup()
    w.runners = {KIND: Runner(run=lambda ctx: run(ctx, s, lambda c, src: SourceBinding(adapter, ("subj-a",),
                                                                                       ("resource", "action"))))}
    w.run_once()
    with db.transaction() as conn:
        usage = dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (job_id,)).fetchall())
    return job(db, job_id), usage, adapter


def test_single_source_run_records_per_source_queries_and_transfer(tmp_path):
    row, usage, adapter = _go(tmp_path)
    assert row["state"] == "complete"
    assert adapter.fetches == 6  # 5 day windows, day 0 has two pages
    assert usage["source0_queries"] == 6 and usage["source_requests"] == 5
    assert usage["source0_transfer_bytes"] > 0


def test_single_source_run_stops_at_the_per_source_query_budget(tmp_path):
    row, usage, adapter = _go(tmp_path, Budgets(max_queries_per_source=3))
    assert (row["state"], row["error_code"]) == ("partial", "budget_exhausted")
    assert usage["source0_queries"] == 3 and adapter.fetches == 3  # no source call beyond the budget
    assert row["windows_committed"] == 2  # days 0 (two pages) and 1; day 2 is refused before any call


def test_single_source_run_stops_at_the_per_source_transfer_budget(tmp_path):
    row, usage, adapter = _go(tmp_path, Budgets(max_transfer_bytes_per_source=1))
    # the first page spends the budget; the second page of day 0 is refused before its call, nothing is committed
    assert (row["state"], row["error_code"], row["windows_committed"]) == ("paused", "budget_exhausted", 0)
    assert usage["source0_queries"] == 1 and adapter.fetches == 1 and usage["source0_transfer_bytes"] > 1
