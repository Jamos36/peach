"""15A x 11B: encoded or obfuscated command content alone never raises an alert. The alert service checks the basis
and every parsed command among the evidence against argus.commands.policy (may_alert / alert_block); the route
re-reads the evidence's launches at the source and parses them in memory. Reuses the 11B structural fixture."""

import pytest
from test_commands_review_api import API, ENC, PARSE, T0, env  # noqa: F401 - env is the 11B fixture

from argus.alerts import store as alert_store
from argus.commands.model import LaunchRecord
from argus.commands.parse import parse_launch
from argus.registry import ModuleRegistry

ENC_ROW = {"source_id": "src-1", "raw_locator": "row:3"}  # powershell -EncodedCommand
PLAIN_ROW = {"source_id": "src-1", "raw_locator": "row:2"}  # cmd.exe /c echo


@pytest.fixture
def alerts_env(env):  # noqa: F811
    settings = env.s.model_copy(update={"enabled_modules": env.s.enabled_modules | {"alerts"}})
    env.app.state.registry = ModuleRegistry.resolve(settings=settings)
    return env


def raise_alert(e, refs, **kw):
    return e.c.post(f"{API}/alerts", json={"job_id": e.job, "evidence": refs, "reason": "reason-1", **kw},
                    headers=e.h["user-a"])


def alert_rows(e) -> int:
    with e.app.state.db.transaction() as conn:
        return conn.execute("SELECT count(*) FROM alerts").fetchone()[0]


def test_indicator_flags_alone_are_refused_as_a_basis(alerts_env):
    for basis in (["encoded_command"], ["Base64_Like", "encoded_command"]):
        for refs in ([ENC_ROW], [PLAIN_ROW]):
            r = raise_alert(alerts_env, refs, basis=basis)
            assert r.status_code == 422 and r.json()["code"] == "encoding_or_obfuscation_only", r.json()
    assert alert_rows(alerts_env) == 0
    with alerts_env.app.state.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM audit WHERE action = 'alert.create' "
                            "AND outcome = 'encoding_or_obfuscation_only'").fetchone()[0] == 4


def test_parsed_commands_in_the_evidence_go_through_the_policy(alerts_env, monkeypatch):
    seen = []
    real = alert_store.alert_block

    def spy(parsed, basis=()):
        seen.append(({i.code.value for i in parsed.indicators}, tuple(basis)))
        return real(parsed, basis)

    monkeypatch.setattr(alert_store, "alert_block", spy)
    r = raise_alert(alerts_env, [ENC_ROW, PLAIN_ROW])  # default basis: the analyst's explicit decision
    assert r.status_code == 201, r.json()
    assert len(seen) == 2 and "encoded_command" in seen[0][0] and seen[0][1] == ("analyst_decision",)
    seen.clear()
    r = raise_alert(alerts_env, [ENC_ROW], basis=["encoded_command", "rule-ref-1"])  # an independent basis
    assert r.status_code == 201 and len(seen) == 1
    alerts_env.app.state.commands_config = None  # command review unset: nothing parsed, basis rule still applies
    seen.clear()
    assert raise_alert(alerts_env, [ENC_ROW]).status_code == 201 and seen == []
    assert raise_alert(alerts_env, [ENC_ROW], basis=["encoded_command"]).json()["code"] == \
        "encoding_or_obfuscation_only"


def test_service_refuses_a_command_without_independent_basis(alerts_env):
    parsed = parse_launch(LaunchRecord(record_id="src-1:ev-2", image="powershell.exe", command_line=ENC, start=T0),
                          PARSE)
    assert alert_store.command_block((), [parsed]) == "encoding_or_obfuscation_only"
    assert alert_store.command_block(("encoded_command",), [parsed]) == "encoding_or_obfuscation_only"
    assert alert_store.command_block(("analyst_decision",), [parsed]) is None
    assert alert_store.command_block((), []) is None
