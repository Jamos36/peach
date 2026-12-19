"""09A API: expansion around an event, candidate and finding anchor read live inside the frozen scope, stored
summaries (references and metadata only) that expire with the checkpoints, links of one event, gates and bounds.
Structural fixtures only: opaque tokens, a handful of inline rows in a tmp export."""

import re

import pytest
import test_discovery_api as base
from test_correlation_links import HASH, PATH, cfg
from test_discovery_api import ANALYTICS, db_text, dev

from argus.analytics.store import store

API = "/api/v1"
ROWS = [  # ts, subject, resource; eid-N is the row index
    ("2026-01-04T10:00:00+00:00", "subj-a", "hash-0000abcd"),
    ("2026-01-04T10:05:00+00:00", "subj-a", "hash-0000abcd"),
    ("2026-01-04T10:06:00+00:00", "subj-a", "path-x"),
    ("2026-01-04T10:07:00+00:00", "subj-b", "hash-0000abcd"),  # outside the approved subjects
    ("2026-01-09T23:00:00+00:00", "subj-a", "path-y"),
]
CONFIG = cfg(keys=(HASH, PATH), clock_skew_seconds={"src-1": 0}, max_after_seconds=10 * 86400)
MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "correlation"})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "ROWS", ROWS)
    e = base.make_env(tmp_path, MODULES)
    e.app.state.correlation_config = CONFIG
    return e


def corr(e, user="user-a", **params):
    q = {"before": 3600, "after": 3600, **params}
    return e.c.get(f"{API}/investigations/{e.job}/correlation", params=q, headers=e.h[user])


def at_event(e, row=1, **params):  # file exports look records up by locator (row:N is ROWS[N - 1])
    return corr(e, anchor="event", source="src-1", locator=f"row:{row}", **params)


def test_event_anchor_links_by_key_within_scope_with_explanation(env):
    r = at_event(env)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["stored"] is False
    c = body["correlation"]
    assert c["anchor"]["kind"] == "event" and c["anchor"]["subject_id"] == "subj-a"
    assert c["counts"]["rows"] == 3  # subj-b and the day-9 row are not read: scope and window
    assert c["sources"] == [{"source_id": "src-1", "state": "complete", "reason": None, "rows": 3, "withheld": 0}]
    (chain,) = c["chains"]
    assert [o["refs"][0]["source_event_id"] for o in chain["observations"]] == ["eid-0", "eid-1"]
    (lk,) = chain["links"]
    assert lk["strength"] == "shared_strong_key" and lk["order"] == "preceded" and lk["delta_seconds"] == 300
    assert "share file hash" in lk["explanation"] and "Sources independent: no" in lk["explanation"]
    assert c["co_occurrences"] is None and not re.search(r"caus|because", r.text, re.IGNORECASE)
    again = at_event(env)
    assert again.json()["stored"] is True and again.json()["correlation"] == c
    text = db_text(env)
    assert "hash-0000abcd" not in text and "path-x" not in text  # no record content stored


def test_co_occurrence_is_context_only(env):
    c = at_event(env, co_occurrence=True).json()["correlation"]
    assert c["counts"]["links"] == 1 and len(c["co_occurrences"]) == 1
    assert "not linked" in c["co_occurrences"][0]["note"]


def test_candidate_anchor_and_window_clipped_to_the_run(env):
    store(env.db, env.job, ANALYTICS, (dev(3, 4.0),))
    cand = env.c.get(f"{API}/investigations/{env.job}/candidates", headers=env.h["user-a"]).json()
    cid = cand["candidates"][0]["candidate"]["candidate_id"]
    r = corr(env, anchor=cid, before=0, after=8 * 86400)
    assert r.status_code == 200, r.json()
    c = r.json()["correlation"]
    assert c["window_clipped"] is True and c["window"]["end"] == "2026-01-11T00:00:00Z"
    assert c["anchor"] == {"kind": "candidate", "id": cid, "subject_id": "subj-a", "refs": [],
                           "period": {"start": "2026-01-04T00:00:00Z", "end": "2026-01-05T00:00:00Z"}}
    assert c["counts"]["rows"] == 4
    # the three day-4 events are anchored (two linked); the day-9 row shares no key and is not drawn in
    assert sorted(len(ch["observations"]) for ch in c["chains"]) == [1, 2]


def test_links_of_one_event_from_stored_summaries(env):
    url = f"{API}/investigations/{env.job}/correlation/links"
    assert env.c.get(url, params={"source": "src-1", "locator": "row:2"},
                     headers=env.h["user-a"]).json()["links"] == []
    at_event(env)
    body = env.c.get(url, params={"source": "src-1", "event_id": "eid-1"}, headers=env.h["user-a"]).json()
    (view,) = body["links"]
    assert view["earlier"]["refs"][0]["source_event_id"] == "eid-0" and view["link"]["keys"][0]["rule"] == "file_hash"


def test_summaries_expire_with_the_checkpoints(env):
    at_event(env)
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
        assert conn.execute("SELECT count(*) FROM correlation_summaries").fetchone()[0] == 0
    assert at_event(env).json()["state"] == "expired"
    r = env.c.get(f"{API}/investigations/{env.job}/correlation/links", params={"source": "src-1", "event_id": "eid-1"},
                  headers=env.h["user-a"])
    assert r.json()["state"] == "expired" and r.json()["links"] == []


def test_bounds_and_scope_are_never_widened(env):
    assert at_event(env, after=11 * 86400).json()["code"] == "window_too_large"
    r = at_event(env, row=4)  # a record of an unapproved subject cannot anchor
    assert r.status_code == 409 and r.json()["detail"]["status"] == "unauthorized"  # refused by the adapter
    r = corr(env, anchor="event", source="src-9", locator="row:1")
    assert r.status_code == 422 and r.json()["code"] == "evidence_out_of_scope"
    assert corr(env, anchor="nope").json()["code"] == "invalid_anchor"
    assert corr(env, anchor="cand-0000").status_code == 404


def test_gates(env, tmp_path, monkeypatch):
    assert at_event(env, user="user-b").status_code == 404  # not a case member
    env.app.state.correlation_config = None
    assert at_event(env).json()["state"] == "config_unset"


def test_module_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "ROWS", ROWS)
    e = base.make_env(tmp_path)
    e.app.state.correlation_config = CONFIG
    assert at_event(e).status_code == 424


def test_key_digests_are_not_computable_from_the_run_id(env):
    """L4: the route digests shared keys under the run's secret key, not the visible run id."""
    import hashlib

    from argus.contracts import RunPlan
    from argus.correlation.links import run_key

    (lk,) = at_event(env).json()["correlation"]["chains"][0]["links"]
    with env.app.state.db.transaction() as conn:
        row = conn.execute("SELECT plan_json FROM jobs WHERE id = ?", (env.job,)).fetchone()
    run_id = RunPlan.model_validate_json(row["plan_json"]).run_id
    assert lk["keys"][0]["key_digest"] != hashlib.sha256(f"{run_id}|file_hash|hash-0000abcd".encode()).hexdigest()[:12]
    assert run_key(env.app.state.settings, run_id) != run_id
