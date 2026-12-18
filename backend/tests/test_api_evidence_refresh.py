"""10C: evidence refresh. A repeated retrieval of the same references states which records are unchanged, changed,
expired or gone. Fingerprints are keyed digests computed server-side; no record field value leaves in a refresh
response. Structural fixtures only (the 05A file-export environment)."""

import re

import pytest
from test_runs_single_source import API, _expire, launch
from test_runs_single_source import env as single_source_env  # noqa: F401 - fixture, used by name


@pytest.fixture
def env(single_source_env):  # noqa: F811 - the 05A file-export environment, by fixture name
    return single_source_env

HEX64 = re.compile(r"^[0-9a-f]{64}$")


def refresh(e, job_id, refs, previous=(), user="user-a"):
    return e.c.post(f"{API}/investigations/{job_id}/evidence/refresh",
                    json={"refs": refs, "previous": list(previous)}, headers=e.h[user])


def ref(locator, source="src-1"):
    return {"source_id": source, "source_event_id": None, "raw_locator": locator}


def rewrite(e, old: str, new: str):
    e.original.write_text(e.original.read_text().replace(old, new))


def test_first_retrieval_records_fingerprints_without_record_content(env):
    e = env
    job_id = launch(e).json()["job_id"]
    r = refresh(e, job_id, [ref("row:1"), ref("row:3")])
    assert r.status_code == 200, r.json()
    body = r.json()
    assert [(i["ref"]["raw_locator"], i["status"], i["state"], i["previous"]) for i in body["items"]] == [
        ("row:1", "found", "recorded", None), ("row:3", "found", "recorded", None)]
    assert all(HEX64.match(i["fingerprint"]) for i in body["items"])
    assert body["items"][0]["fingerprint"] != body["items"][1]["fingerprint"]
    text = r.text
    for value in ("res-1", "res-2", "act-1", "2026-01-01T10", "2026-01-02T09", "ev-0", "ev-2", "map-1"):
        assert value not in text  # no field value of the records, only references and digests
    assert set(body["items"][0]) == {"ref", "status", "state", "fingerprint", "previous", "reason"}


def test_repeated_retrieval_identifies_unchanged_changed_and_missing_records(env):
    e = env
    job_id = launch(e).json()["job_id"]
    first = refresh(e, job_id, [ref("row:1"), ref("row:3")]).json()["items"]
    previous = [{"ref": i["ref"], "fingerprint": i["fingerprint"]} for i in first]

    again = refresh(e, job_id, [ref("row:1"), ref("row:3")], previous).json()["items"]
    assert [i["state"] for i in again] == ["unchanged", "unchanged"]
    assert [i["fingerprint"] for i in again] == [i["fingerprint"] for i in first]

    rewrite(e, "res-2", "res-9")  # the record behind row:3 changed at the source
    changed = refresh(e, job_id, [ref("row:1"), ref("row:3")], previous).json()["items"]
    assert [i["state"] for i in changed] == ["unchanged", "changed"]
    assert changed[1]["previous"] == first[1]["fingerprint"] != changed[1]["fingerprint"]

    gone = refresh(e, job_id, [ref("row:99")], [{"ref": ref("row:99"), "fingerprint": "0" * 64}]).json()["items"]
    assert (gone[0]["status"], gone[0]["state"], gone[0]["fingerprint"]) == ("not_found", "missing", None)


def test_records_outside_the_frozen_scope_are_refused_per_reference(env):
    e = env
    job_id = launch(e).json()["job_id"]
    items = refresh(e, job_id, [ref("row:2")]).json()["items"]  # subj-b's row
    assert (items[0]["status"], items[0]["state"], items[0]["fingerprint"]) == ("unauthorized", "unauthorized", None)
    assert items[0]["reason"]  # the adapter's refusal code or outside_frozen_scope


def test_expired_scope_marks_every_reference_expired_without_a_source_call(env):
    e = env
    job_id = launch(e).json()["job_id"]
    first = refresh(e, job_id, [ref("row:1")]).json()["items"]
    _expire(e, e.scope)
    calls = len(e.spy.calls)
    items = refresh(e, job_id, [ref("row:1")], [{"ref": first[0]["ref"], "fingerprint": first[0]["fingerprint"]}]
                    ).json()["items"]
    assert (items[0]["status"], items[0]["state"], items[0]["reason"], items[0]["fingerprint"]) == (
        "expired", "expired", "scope_expired", None)
    assert items[0]["previous"] == first[0]["fingerprint"]
    assert len(e.spy.calls) == calls


def test_refusals_and_bounds(env):
    e = env
    job_id = launch(e).json()["job_id"]
    assert refresh(e, job_id, [ref("row:1")], user="user-b").status_code == 404  # not a case member
    r = refresh(e, job_id, [ref("row:1", source="src-2")])
    assert (r.status_code, r.json()["code"]) == (403, "source_out_of_scope")
    assert refresh(e, job_id, []).status_code == 422
    assert refresh(e, job_id, [ref("row:1")], [{"ref": ref("row:1"), "fingerprint": "not-a-digest"}]).status_code == 422
    assert refresh(e, job_id, [{"source_id": "src-1", "source_event_id": None, "raw_locator": None}]).status_code == 422
    assert refresh(e, job_id, [ref(f"row:{i}") for i in range(60)]).status_code == 422


def test_fingerprints_are_bound_to_the_run(env):
    e = env
    a = launch(e).json()["job_id"]
    b = launch(e, key="key-2", reason="reason-b").json()["job_id"]
    fa = refresh(e, a, [ref("row:1")]).json()["items"][0]["fingerprint"]
    fb = refresh(e, b, [ref("row:1")]).json()["items"][0]["fingerprint"]
    assert fa != fb  # a digest cannot be matched across runs
