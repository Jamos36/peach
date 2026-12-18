"""21B retention: AI governance explanations and exceptions take their own retention policy types (offered by
/settings/retention), not the findings policy. Expiry is fixed when a row is written. Structural fixtures only."""

from datetime import datetime

import test_api_aigov_history as history
from test_api_aigov import run
from test_api_aigov_history import exc_body, url

from argus.api.settings_routes import RETENTION_TYPES

env = history.env  # the 12C fixture


def _days_until(stamp: str, created: str) -> float:
    return (datetime.fromisoformat(stamp) - datetime.fromisoformat(created)).total_seconds() / 86400


def test_explanations_and_exceptions_honour_their_own_policies(env):
    assert {"aigov_explanations", "aigov_exceptions"} <= set(RETENTION_TYPES)
    with env.db.transaction() as conn:
        conn.executemany("INSERT INTO retention_policies (object_type, days) VALUES (?, ?)",
                         [("findings", 100), ("aigov_explanations", 5), ("aigov_exceptions", 7)])
    assert run(env).status_code == 200
    x = env.c.post(url(env, "/explanations"), headers=env.h["user-a"], json={
        "subject_id": "subj-a", "model_key": "cat:cat-b1", "kind": "other", "reference": "ref-1"})
    assert x.status_code == 201, x.json()
    y = env.c.post(url(env, "/exceptions"), json=exc_body(), headers=env.h["user-a"])
    assert y.status_code == 201, y.json()
    with env.db.transaction() as conn:
        expl = conn.execute("SELECT created_at, expires_at FROM aigov_explanations").fetchone()
        exc = conn.execute("SELECT requested_at, expires_at FROM aigov_exceptions").fetchone()
    assert round(_days_until(expl["expires_at"], expl["created_at"])) == 5
    assert round(_days_until(exc["expires_at"], exc["requested_at"])) == 7
