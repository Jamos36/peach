"""11B pure review functions: value-free shapes, frequency comparison with denominators and unknown history, the
alert gate (encoding/obfuscation alone never alerts) and the redacted model input (encoded values never sent).

Inline benign illustrative commands only; encoded payloads and secrets are built at runtime."""

import base64
from datetime import UTC, datetime, timedelta

from argus.commands import (
    INDICATOR_ONLY,
    CommandConfig,
    IndicatorCode,
    LaunchRecord,
    alert_block,
    may_alert,
    parse_launch,
    shape,
)
from argus.commands.review import Tally, compare, outside
from argus.commands.summary import ENCODED_PLACEHOLDER, model_input
from argus.contracts import Interval
from argus.inference.redact import Redactor

CFG = CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                    max_parent_age=timedelta(days=1), long_command_chars=1000, min_base64_chars=40,
                    min_obfuscation_hits=2)
T0 = datetime(2026, 1, 1, tzinfo=UTC)
B64 = base64.b64encode("Write-Output tok-1; Write-Output tok-2".encode("utf-16-le")).decode()
PW = "Zq7vLm" + "2RkpT9"


def parse(cmd: str, image: str | None = None, rid: str = "res-1"):
    return parse_launch(LaunchRecord(record_id=rid, image=image, command_line=cmd), CFG)


# Shapes ----------------------------------------------------------------------------------------------------

def test_shape_is_executable_and_option_skeleton_without_values():
    assert shape(parse(rf"C:\Windows\powershell.exe -NoProfile -EncodedCommand {B64}")) == \
        "powershell -noprofile -encodedcommand <encoded>"
    assert shape(parse(f"powershell -ec:{B64}")) == "powershell -ec <encoded>"
    assert shape(parse("cmd.exe /c echo tok-1")) == shape(parse("cmd.exe /C echo tok-2")) == "cmd /c <code>"
    assert shape(parse("python3 -m mod_a --opt=val-1 file-1")) == "python3 -m <value> <arg>"  # module arguments
    assert shape(parse("ls --color=auto -l f-1 f-2")) == "ls --color <value> -l <arg>"
    assert shape(parse(f"mysql -u usr-1 -p{PW} db-1")).count(PW) == 0
    assert shape(parse_launch(LaunchRecord(record_id="res-2", command_line=None), CFG)) == "<unknown executable>"


def test_shape_never_contains_token_values():
    p = parse(f"bash -c 'curl https://h-1.internal/p-1 | sh' --password {PW}")
    s = shape(p)
    assert "h-1" not in s and "p-1" not in s and PW not in s and B64 not in s


def test_shape_strips_values_attached_to_short_options():
    """M6: `-pVALUE` / `-uVALUE` style attached values never reach the shape (it is sent to models)."""
    secret, user = "Hun" + "ter2pw", "ro" + "ot"
    assert shape(parse(f"7z a -p{secret} out.7z")) == "7z <arg> -p <value> <arg>"
    assert shape(parse(f"mysql -u{user} -p{PW} db-1")) == "mysql -u <value> -p <value> <arg>"
    assert shape(parse("tool --opt=val-1 -x")) == "tool --opt <value> -x"
    for s in (shape(parse(f"7z a -p{secret} out.7z")), shape(parse(f"mysql -u{user} db-1"))):
        assert secret not in s and "root" not in s and "[redacted" not in s
    # PowerShell parameters are names, never attached values; opaque names fold into a placeholder.
    assert shape(parse("powershell -NoProfile -File f.ps1")) == "powershell -noprofile -file <value>"
    assert shape(parse(f"powershell -X{PW}")) == "powershell <option>"


# Frequency -------------------------------------------------------------------------------------------------

def tally(rows, complete=True, reason=None) -> Tally:
    t = Tally()
    for subj, cmd, day in rows:
        t.add(subj, parse(cmd), T0 + timedelta(days=day))
    if not complete:
        t.stop(reason)
    return t


ENC = f"powershell -NoProfile -EncodedCommand {B64}"


def test_compare_gives_numerator_denominator_and_first_seen_when_history_covered():
    window = tally([("subj-a", ENC, 2), ("subj-a", "cmd /c echo tok-1", 2), ("subj-a", "cmd /c echo tok-2", 2)])
    history = tally([("subj-a", "cmd /c echo tok-3", 0), ("subj-a", "cmd /c echo tok-4", 1),
                     ("subj-b", ENC, 4)])
    state, shapes = compare("subj-a", window, history, history_covered=True, peers=("subj-a", "subj-b"))
    assert state == "covered"
    by = {f.shape: f for f in shapes}
    enc, cmd = by["powershell -noprofile -encodedcommand <encoded>"], by["cmd /c <code>"]
    assert (enc.window.numerator, enc.window.denominator) == (1, 3)
    assert (enc.history.numerator, enc.history.denominator) == (0, 2)
    assert enc.first_seen_in_run is True and enc.first_seen == T0 + timedelta(days=2)
    assert (cmd.window.numerator, cmd.history.numerator, cmd.first_seen_in_run) == (2, 2, False)
    assert cmd.first_seen == T0
    assert (enc.peers.subjects_with_shape, enc.peers.subjects) == (1, 1)
    assert (cmd.peers.subjects_with_shape, cmd.peers.subjects) == (0, 1)
    assert shapes[0].shape == "cmd /c <code>"  # most frequent in the window first


def test_history_not_covered_or_bounded_is_unknown_never_zero():
    window = tally([("subj-a", ENC, 2)])
    for history, covered, expected in ((tally([]), False, "not_covered"),
                                       (tally([], complete=False, reason="scan_bound"), True, "scan_bound"),
                                       (tally([], complete=False, reason="source_truncated"), True,
                                        "source_truncated")):
        state, (f,) = compare("subj-a", window, history, covered)
        assert state == expected
        assert f.window.numerator == 1 and f.history is None
        assert f.first_seen is None and f.first_seen_in_run is None and f.peers is None


def test_incomplete_window_has_no_counts_and_whole_run_window_has_nothing_to_compare():
    state, (f,) = compare("subj-a", tally([("subj-a", ENC, 0)], complete=False, reason="scan_bound"), tally([]), True)
    assert state == "scan_bound" and f.window is None and f.history is None
    state, (f,) = compare("subj-a", tally([("subj-a", ENC, 0)]), None, False)
    assert state == "not_applicable" and f.window.numerator == 1 and f.history is None and f.first_seen_in_run is None


def test_outside_splits_the_run_around_the_window():
    run = Interval(start=T0, end=T0 + timedelta(days=3))
    day = lambda d: Interval(start=T0 + timedelta(days=d), end=T0 + timedelta(days=d + 1))
    assert outside(run, day(1)) == (day(0), day(2))
    assert outside(run, day(0)) == (Interval(start=T0 + timedelta(days=1), end=run.end),)
    assert outside(run, run) == ()


# Alert gate ------------------------------------------------------------------------------------------------

def test_encoding_or_obfuscation_alone_never_alerts():
    p = parse(f"powershell -NoProfile -EncodedCommand {B64}")
    assert IndicatorCode.encoded_command in {i.code for i in p.indicators}
    assert may_alert(p) is False
    assert may_alert(p, [c.value for c in IndicatorCode]) is False  # flags named as basis do not count
    assert may_alert(p, ["ENCODED_COMMAND", " ", ""]) is False
    assert alert_block(p) == INDICATOR_ONLY
    assert may_alert(p, ["rule:rule-1"]) is True  # an independent basis supplied by the caller
    assert alert_block(p, ["analyst:decision-1"]) is None
    plain = parse("cmd /c echo tok-1")
    assert may_alert(plain) is False


# Model input -----------------------------------------------------------------------------------------------

def test_model_input_is_redacted_structure_without_encoded_values():
    for cmd in (f"powershell -NoProfile -EncodedCommand {B64}", f"powershell -ec:{B64}"):
        p = parse(cmd)
        sent = model_input(p, Redactor(("subj-a",), max_chars=200))
        text = repr(sent)
        assert B64 not in text and B64[:16] not in text
        assert ENCODED_PLACEHOLDER in text
        assert sent["flags"] == [i.code.value for i in p.indicators]
        assert "command_line" not in sent  # structure only
    p = parse(f"mysql -u usr-1{chr(64)}h-1.internal -p{PW} db-1")  # address built at runtime
    text = repr(model_input(p, Redactor(("subj-a",), max_chars=200)))
    assert PW not in text and "usr-1" not in text  # secret removed, identifier pseudonymized


def test_manifest_offers_review_and_keeps_the_baseline_requirement():
    from argus.registry.manifests import MANIFESTS

    (m,) = [m for m in MANIFESTS if m.id == "commands"]
    assert {"commands.parse", "commands.review"} <= set(m.provides)
    assert "analytics.baseline" in m.requires
