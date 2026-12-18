"""08B sequence mining (rare ordered action n-grams relative to the subject's own mined days, bounded day
selection, live mining through the frozen scope storing tokens, counts and references only) and optional semantic
retrieval (unavailable without an approved embedding route; job-scoped in-memory index). Structural fixtures
only: opaque tokens and a handful of inline rows."""

import pickle
import sqlite3
from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest
from test_discovery_api import API, CONFIG, TOKEN, db_text, make_env
from test_discovery_policy import day_windows, set_plan

from argus.contracts import AnalysisMode, EventRef
from argus.db import Database
from argus.discovery.coverage import CoverageConfig
from argus.discovery.semantic import EMBEDDING_TASK, IndexFull, JobIndex, availability
from argus.discovery.sequences import SequenceConfig, mine, select_days
from argus.inference.config import ModelProvider

D0 = date(2026, 1, 1)
SEQ = SequenceConfig(n_min=2, n_max=3, max_gap_seconds=3600, rare_max_support=1, min_history_days=3, max_rare=10,
                     refs_per_sequence=2, max_days=10, max_events_per_day=50, source_timeout_seconds=5)


def frame(rows) -> pl.DataFrame:
    """rows: (subject, day, minute, action)."""
    return pl.DataFrame(
        [(s, datetime(2026, 1, 1, 9, tzinfo=UTC) + timedelta(days=d, minutes=m), "src-1", a, f"eid-{i}", None)
         for i, (s, d, m, a) in enumerate(rows)],
        schema={"subject": pl.String(), "ts_utc": pl.Datetime("us", "UTC"), "source_id": pl.String(),
                "action": pl.String(), "source_event_id": pl.String(), "raw_locator": pl.String()}, orient="row")


def routine(subject: str, days) -> list:
    return [(subject, d, m, a) for d in days for m, a in ((0, "act-a"), (1, "act-b"), (2, "act-c"))]


def test_rare_ngrams_are_relative_to_the_subjects_own_history():
    rows = routine("subj-a", range(4)) + [("subj-a", 4, 0, "act-a"), ("subj-a", 4, 1, "act-x"),
                                           ("subj-a", 4, 2, "act-c")]
    (a,) = mine(frame(rows), {"subj-a": [D0 + timedelta(days=d) for d in range(5)]}, SEQ)
    assert a.status == "mined" and a.days == 5 and a.events == 15
    rare = {r.tokens: r for r in a.rare}
    assert set(rare) == {("act-a", "act-x"), ("act-x", "act-c"), ("act-a", "act-x", "act-c")}
    assert rare[("act-a", "act-x")].support_days == 1 and rare[("act-a", "act-x")].days == (D0 + timedelta(days=4),)
    assert rare[("act-a", "act-x")].refs == (EventRef(source_id="src-1", source_event_id="eid-12"),
                                             EventRef(source_id="src-1", source_event_id="eid-13"))
    assert a.distinct == 6 and a.ngrams == 5 * 3  # per day: two bigrams and one trigram


def test_limited_history_calls_nothing_rare_and_days_without_events_count():
    (b,) = mine(frame(routine("subj-b", [0])), {"subj-b": [D0]}, SEQ)
    assert b.status == "limited_history" and b.rare == () and b.distinct == 3
    quiet = {"subj-b": [D0 + timedelta(days=d) for d in range(3)]}  # two covered days without events
    (b,) = mine(frame(routine("subj-b", [0])), quiet, SEQ)
    assert b.status == "mined" and b.days == 3 and len(b.rare) == 3


def test_sessions_break_on_long_gaps_and_null_actions_are_tokens():
    rows = [("subj-a", 0, 0, "act-a"), ("subj-a", 0, 120, "act-b"), ("subj-a", 0, 121, None)]
    (a,) = mine(frame(rows), {"subj-a": [D0]}, SEQ.model_copy(update={"min_history_days": 1}))
    assert {r.tokens for r in a.rare} == {("act-b", "(none)")}


def test_rare_output_is_bounded_and_flagged():
    rows = [("subj-a", 0, i, f"act-{i}") for i in range(6)]
    (a,) = mine(frame(rows), {"subj-a": [D0]}, SEQ.model_copy(update={"min_history_days": 1, "max_rare": 2}))
    assert len(a.rare) == 2 and a.rare_total == 9 and a.rare_truncated


def test_day_selection_takes_all_when_they_fit_else_priority_then_seeded_sample():
    days = [D0 + timedelta(days=d) for d in range(6)]
    sel = select_days(days, [], "run-1", SEQ)
    assert sel.sampled is False and sel.selected == tuple(days) and sel.method == "all_eligible"
    small = SEQ.model_copy(update={"max_days": 3})
    a = select_days(days, [days[4]], "run-1", small)
    assert a.sampled and len(a.selected) == 3 and days[4] in a.selected and a.eligible == 6
    assert a == select_days(days, [days[4]], "run-1", small) and a.seed is not None


def test_config_rejects_inverted_bounds():
    with pytest.raises(ValueError):
        SequenceConfig.model_validate({**SEQ.model_dump(), "n_min": 3, "n_max": 2})


# Live mining through the API ------------------------------------------------------------------------------

def test_sequences_are_mined_live_and_store_tokens_counts_and_references_only(tmp_path):
    e = make_env(tmp_path)
    set_plan(e, AnalysisMode.deep)
    day_windows(e)
    seq = SEQ.model_copy(update={"n_max": 2, "min_history_days": 1})
    e.app.state.discovery_config = CONFIG.model_copy(update={"coverage": CoverageConfig(sequences=seq)})
    url = f"{API}/investigations/{e.job}/sequences"
    assert e.c.get(url, headers=e.h["user-a"]).json()["state"] == "not_run"
    r = e.c.post(url, headers=e.h["user-a"])
    assert r.status_code == 200, r.json()
    run = r.json()["run"]
    assert run["selection"]["eligible"] == 10 and run["selection"]["sampled"] is False
    assert {d["state"] for d in run["reads"]} == {"mined"}
    (a,) = run["subjects"]
    assert a["subject_ref"] == "subj-a" and a["events"] == 3 and a["days"] == 10
    assert [(x["tokens"], x["support_days"]) for x in a["rare"]] == [(["act-1", "act-1"], 1)]
    assert TOKEN not in db_text(e)
    assert e.c.get(url, headers=e.h["user-a"]).json()["run"] == run
    body = e.c.get(f"{API}/investigations/{e.job}/coverage-policy", headers=e.h["user-a"]).json()
    st = next(s for s in body["stages"] if s["stage"] == "sequence_mining")
    assert (st["declared"], st["eligible"], st["processed"], st["sampled"]) == (True, 10, 10, None)
    assert e.c.post(url, headers=e.h["user-b"]).status_code == 404


def test_sequences_unset_is_refused(tmp_path):
    e = make_env(tmp_path)
    r = e.c.post(f"{API}/investigations/{e.job}/sequences", headers=e.h["user-a"])
    assert r.status_code == 409 and r.json()["code"] == "sequences_unset"


# Semantic retrieval ---------------------------------------------------------------------------------------

def add_provider(conn: sqlite3.Connection, **kw) -> None:
    p = ModelProvider(id="prov-e", kind="openai_compatible", base_url="http://llm-e.internal",
                      assignments={EMBEDDING_TASK: "emb-1"}, **kw)
    conn.execute("INSERT INTO model_providers (id, config_json, updated_at) VALUES (?, ?, '')",
                 (p.id, p.model_dump_json()))


def test_semantic_retrieval_is_unavailable_without_an_approved_embedding_route(tmp_path):
    db = Database(tmp_path / "s.db")
    db.migrate()
    with db.transaction() as conn:
        assert availability(conn).model_dump() == {"state": "unavailable", "reason": "route_not_configured"}
        add_provider(conn)
        assert availability(conn).reason == "data_class_not_allowed"
        conn.execute("DELETE FROM model_providers")
        add_provider(conn, allowed_data_classes=("event_fields",))
        assert availability(conn).reason == "embedding_client_not_implemented"


def test_job_index_is_bounded_memory_only_and_cleared_on_close(tmp_path):
    a, b = EventRef(source_id="src-1", source_event_id="eid-1"), EventRef(source_id="src-1", source_event_id="eid-2")
    with JobIndex("job-1", max_items=2) as index:
        index.add(a, [1.0, 0.0])
        index.add(b, [0.6, 0.8])
        with pytest.raises(IndexFull):
            index.add(a, [0.0, 1.0])
        assert [r for r, _ in index.search([0.0, 1.0], k=2)] == [b, a]
        with pytest.raises(TypeError):
            pickle.dumps(index)
    assert len(index) == 0 and index.closed
    with pytest.raises(RuntimeError):
        index.search([1.0, 0.0], k=1)
    assert list(tmp_path.iterdir()) == []
