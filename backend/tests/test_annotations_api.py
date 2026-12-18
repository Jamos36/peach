"""10B: timeline annotations. Case-scoped analyst notes on a time point or window, limited to the run's subjects,
sources and interval, author-only edit and removal, and notes never alter the run's evidence or derived data.
Structural fixtures only: reuses the 05A environment (opaque tokens, inline rows in a tmp export)."""

import test_runs_single_source as single
from test_runs_single_source import API, launch, worker

env = single.env


def _url(job, rest=""):
    return f"{API}/investigations/{job}/annotations{rest}"


def _note(e, job, user="user-a", **kw):
    body = {"text": "note-1", "start": "2026-01-02T10:00:00Z", **kw}
    return e.c.post(_url(job), json=body, headers=e.h[user])


def _snapshot(e, job):
    with e.app.state.db.transaction() as conn:
        tables = ("checkpoints", "checkpoint_subjects", "findings", "analytics_deviations", "retained_evidence")
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}, \
            e.c.get(f"{API}/investigations/{job}/timeline", headers=e.h["user-a"]).json()


def test_create_list_edit_delete_and_layer_kind(env):
    job = launch(env).json()["job_id"]
    worker(env).run_once()
    before = _snapshot(env, job)

    point = _note(env, job)
    assert point.status_code == 201, point.json()
    p = point.json()
    assert p["kind"] == "analyst_note" and p["end"] is None and p["version"] == 1
    assert p["author_name"] == "user-a" and p["subject_ref"] is None
    win = _note(env, job, text="note-2", start="2026-01-01T00:00:00Z", end="2026-01-02T00:00:00Z",
                subject_ref="subj-a", source_id="src-1").json()
    assert (win["subject_ref"], win["source_id"]) == ("subj-a", "src-1")

    listed = env.c.get(_url(job), headers=env.h["user-a"]).json()
    assert [a["text"] for a in listed["annotations"]] == ["note-2", "note-1"] and listed["total"] == 2
    # window filter: overlap with [from, to)
    only = env.c.get(_url(job, "?from=2026-01-02T05:00:00Z&to=2026-01-03T00:00:00Z"), headers=env.h["user-a"]).json()
    assert [a["text"] for a in only["annotations"]] == ["note-1"]
    by_subject = env.c.get(_url(job, "?subject=subj-a"), headers=env.h["user-a"]).json()
    assert by_subject["total"] == 2  # whole-run notes are shown with each subject

    r = env.c.patch(_url(job, f"/{p['annotation_id']}"), json={"text": "note-1b", "expected_version": 1},
                    headers=env.h["user-a"])
    assert r.status_code == 200 and (r.json()["text"], r.json()["version"]) == ("note-1b", 2)
    stale = env.c.patch(_url(job, f"/{p['annotation_id']}"), json={"text": "x", "expected_version": 1},
                        headers=env.h["user-a"])
    assert stale.status_code == 409 and stale.json()["code"] == "stale_version"

    assert env.c.delete(_url(job, f"/{p['annotation_id']}"), headers=env.h["user-a"]).status_code == 204
    assert env.c.get(_url(job), headers=env.h["user-a"]).json()["total"] == 1

    assert _snapshot(env, job) == before  # notes never alter evidence, checkpoints or derived data


def test_notes_stay_inside_the_run(env):
    job = launch(env).json()["job_id"]
    r = _note(env, job, subject_ref="subj-z")
    assert r.status_code == 422 and r.json()["code"] == "subject_not_in_run"
    assert _note(env, job, source_id="src-2").json()["code"] == "source_not_in_run"
    assert _note(env, job, start="2025-12-31T00:00:00Z").json()["code"] == "outside_run_interval"
    assert _note(env, job, start="2026-01-02T00:00:00Z", end="2026-02-01T00:00:00Z").json()["code"] == \
        "outside_run_interval"
    assert _note(env, job, end="2026-01-02T09:00:00Z").status_code == 422  # end before start
    assert _note(env, job, text="   ").status_code == 422
    assert env.c.get(_url(job), headers=env.h["user-a"]).json()["total"] == 0


def test_non_members_and_non_authors_are_refused(env):
    job = launch(env).json()["job_id"]
    aid = _note(env, job).json()["annotation_id"]
    assert env.c.get(_url(job), headers=env.h["user-b"]).status_code == 404
    assert _note(env, job, user="user-b").status_code == 404
    assert env.c.delete(_url(job, f"/{aid}"), headers=env.h["user-b"]).status_code == 404
    # a second member of the case may read but not change another analyst's note
    with env.app.state.db.transaction() as conn:
        uid = conn.execute("SELECT id FROM users WHERE username = 'user-b'").fetchone()[0]
        conn.execute("INSERT INTO case_members (case_id, user_id) VALUES (?, ?)", (env.case, uid))
    assert env.c.get(_url(job), headers=env.h["user-b"]).json()["total"] == 1
    r = env.c.patch(_url(job, f"/{aid}"), json={"text": "x", "expected_version": 1}, headers=env.h["user-b"])
    assert r.status_code == 403 and r.json()["code"] == "not_author"
    assert env.c.delete(_url(job, f"/{aid}"), headers=env.h["user-b"]).status_code == 403
