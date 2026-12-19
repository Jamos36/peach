"""11A command parsing: families, tokenization, launch vs captured text, truncation, indicators, redaction.

Inline benign illustrative commands only; secrets are assembled at runtime so no literal sits in the repo.
"""

import base64
import json
from datetime import UTC, datetime, timedelta

import pydantic
import pytest

from argus.commands import (
    CapturedText,
    CommandConfig,
    EvidenceKind,
    Incomplete,
    IndicatorCode,
    LaunchRecord,
    ParsedCapture,
    ParsedCommand,
    RefKind,
    ShellFamily,
    TokenKind,
    Truncation,
    classify,
    launch_from_event,
    parse_capture,
    parse_launch,
    parse_records,
)
from argus.contracts import NormalizedEvent, ProcessInfo, Provenance

T0 = datetime(2026, 1, 5, 9, tzinfo=UTC)
# Explicit test values (P-007: no production defaults).
CFG = CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                    max_parent_age=timedelta(days=1), long_command_chars=1000, min_base64_chars=40,
                    min_obfuscation_hits=2)
PW = "Zq7vLm" + "2RkpT9"  # runtime-built stand-in secret
MARK = "[redacted-" + "secret]"


def launch(cmd: str | None, image: str | None = None, **kw) -> ParsedCommand:
    return parse_launch(LaunchRecord(record_id="res-1", image=image, command_line=cmd, **kw), CFG)


def texts(p: ParsedCommand) -> list[str]:
    return [t.text for t in p.tokens]


def refs(p: ParsedCommand) -> dict[RefKind, list[str]]:
    out: dict[RefKind, list[str]] = {}
    for r in p.script_refs:
        out.setdefault(r.kind, []).append(r.value)
    return out


def codes(p) -> set[IndicatorCode]:
    return {i.code for i in p.indicators}


def b64_utf16(s: str) -> str:
    return base64.b64encode(s.encode("utf-16-le")).decode()


# --- family classification ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("exe", "family"), [
    ("C:\\Windows\\System32\\cmd.exe", ShellFamily.cmd),
    ("C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\POWERSHELL.EXE", ShellFamily.powershell),
    ("pwsh", ShellFamily.powershell),
    ("C:\\Windows\\System32\\wsl.exe", ShellFamily.wsl),
    ("/usr/bin/bash", ShellFamily.posix_shell),
    ("/bin/zsh", ShellFamily.posix_shell),
    ("fish", ShellFamily.posix_shell),
    ("/usr/bin/python3.11", ShellFamily.python),
    ("pythonw.exe", ShellFamily.python),
    ("node.exe", ShellFamily.node),
    ("/usr/bin/perl", ShellFamily.perl),
    ("ruby", ShellFamily.ruby),
    ("WScript.exe", ShellFamily.windows_script_host),
    ("cscript.exe", ShellFamily.windows_script_host),
    ("mshta.exe", ShellFamily.mshta),
    ("notepad.exe", ShellFamily.unknown),
    (None, ShellFamily.unknown),
])
def test_family_from_executable(exe, family):
    assert classify(exe, CFG) is family


def test_family_mapping_extension_is_site_config():
    cfg = CFG.model_copy(update={"families": {"Tool-X.EXE": ShellFamily.python}})
    assert classify("D:\\apps\\tool-x.exe", cfg) is ShellFamily.python
    assert classify("D:\\apps\\tool-x.exe", CFG) is ShellFamily.unknown


def test_family_from_command_line_when_image_missing():
    p = launch('"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoProfile')
    assert p.family is ShellFamily.powershell
    assert p.executable == "C:\\Program Files\\PowerShell\\7\\pwsh.exe"
    assert p.tokens[0].kind is TokenKind.executable


# --- tokenization ---------------------------------------------------------------------------------------------

def test_windows_tokenization_follows_commandlinetoargvw():
    p = launch('tool.exe "b c" d\\"e "f\\\\" g\\h "i""j"', image="C:\\t\\tool.exe")
    assert texts(p) == ["tool.exe", "b c", 'd"e', "f\\", "g\\h", 'i"j']
    assert not p.truncation


def test_posix_tokenization_and_operators():
    p = launch("/usr/bin/tool 'a b' \"c \\\"d\\\"\" e\\ f > out.txt 2>&1", image="/usr/bin/tool")
    assert texts(p) == ["/usr/bin/tool", "a b", 'c "d"', "e f"]
    assert p.operators == (">", ">&")


def test_argv_from_source_is_used_verbatim():
    p = parse_launch(LaunchRecord(record_id="res-1", image="/usr/bin/bash",
                                  argv=("bash", "-c", "echo x; echo y")), CFG)
    assert refs(p)[RefKind.inline_command] == ["echo x; echo y"]
    assert [n.tokens[0].text for n in p.nested] == ["echo", "echo"]
    assert p.operators == (";",)  # operators belong to the command whose inline text holds them


# --- per-family structure -------------------------------------------------------------------------------------

def test_cmd_escaped_pipe_is_not_an_operator():
    p = launch('cmd.exe /c "echo a ^| b"', image="C:\\Windows\\System32\\cmd.exe")
    assert p.family is ShellFamily.cmd
    assert refs(p)[RefKind.inline_command] == ["echo a ^| b"]
    assert p.script_refs[0].via == "/c"
    assert p.operators == ()
    assert [texts(n) for n in p.nested] == [["echo", "a", "|", "b"]]


def test_cmd_operators_split_nested_commands():
    p = launch("cmd /c echo a | findstr a && type C:\\jobs\\run.bat > nul", image="cmd.exe")
    assert p.operators == ("|", "&&", ">")
    assert [n.tokens[0].text for n in p.nested] == ["echo", "findstr", "type"]
    assert refs(p)[RefKind.script_file] == ["C:\\jobs\\run.bat"]


def test_cmd_wrapping_encoded_powershell_is_parsed_nested():
    p = launch(f"cmd.exe /c powershell.exe -NoProfile -EncodedCommand {b64_utf16('Write-Output x')}",
               image="cmd.exe")
    assert p.nested[0].family is ShellFamily.powershell
    assert IndicatorCode.encoded_command in codes(p.nested[0])
    assert IndicatorCode.encoded_command in codes(p)  # bubbled to the launch


@pytest.mark.parametrize("flag", ["-EncodedCommand", "-enc", "-e", "-ec", "/enc", "-ENCODEDCOMMAND"])
def test_powershell_encoded_command_is_flagged_not_decoded(flag):
    blob = b64_utf16("Write-Output x")
    p = launch(f"powershell.exe -NoProfile {flag} {blob}", image="powershell.exe")
    assert RefKind.encoded_command in refs(p)
    (ind,) = [i for i in p.indicators if i.code is IndicatorCode.encoded_command]
    assert "UTF-16LE" in ind.reason
    dumped = p.model_dump_json()
    assert "Write-Output" not in dumped  # decoded content is never stored


def test_powershell_execution_policy_is_not_encoded_command():
    p = launch("powershell.exe -ExecutionPolicy Bypass -File C:\\work\\job.ps1 -Name x", image="powershell.exe")
    assert refs(p) == {RefKind.script_file: ["C:\\work\\job.ps1"]}
    assert p.script_refs[0].via == "-File"
    assert [t.kind for t in p.tokens[1:3]] == [TokenKind.option, TokenKind.value]
    assert not codes(p)


def test_powershell_command_joins_remaining_arguments():
    p = launch('powershell -NoProfile -Command "Get-Date | Out-String"', image="powershell.exe")
    assert refs(p)[RefKind.inline_command] == ["Get-Date | Out-String"]
    assert p.operators == ("|",)


def test_powershell_positional_defaults():
    assert RefKind.inline_command in refs(launch("powershell Get-Date", image="powershell.exe"))
    assert refs(launch("pwsh ./job.ps1", image="pwsh"))[RefKind.script_file] == ["./job.ps1"]


def test_bash_inline_and_script():
    p = launch("bash -lc 'echo x | tr x y'", image="/usr/bin/bash")
    assert refs(p)[RefKind.inline_command] == ["echo x | tr x y"]
    assert p.operators == ("|",) and [t.text for t in p.nested[1].tokens] == ["tr", "x", "y"]
    assert refs(launch("/bin/bash /opt/jobs/run.sh arg", image="/bin/bash"))[RefKind.script_file] == \
        ["/opt/jobs/run.sh"]
    assert RefKind.stdin in refs(launch("sh -s", image="/bin/sh"))


@pytest.mark.parametrize(("cmd", "image", "kind", "value"), [
    ("python3 /opt/jobs/task.py --flag", "/usr/bin/python3", RefKind.script_file, "/opt/jobs/task.py"),
    ('python -c "print(1)"', "python.exe", RefKind.inline_command, "print(1)"),
    ("python -Bc pass", "python.exe", RefKind.inline_command, "pass"),
    ("python -m http.server", "python", RefKind.module, "http.server"),
    ("node -e 'console.log(1)'", "/usr/bin/node", RefKind.inline_command, "console.log(1)"),
    ("node /srv/app/main.js", "/usr/bin/node", RefKind.script_file, "/srv/app/main.js"),
    ("perl -ne 'print' f.txt", "/usr/bin/perl", RefKind.inline_command, "print"),
    ("ruby -e 'puts 1'", "/usr/bin/ruby", RefKind.inline_command, "puts 1"),
    ("cscript.exe //Nologo C:\\jobs\\a.vbs x", "cscript.exe", RefKind.script_file, "C:\\jobs\\a.vbs"),
    ('mshta.exe "vbscript:Close()"', "mshta.exe", RefKind.inline_command, "vbscript:Close()"),
    ("mshta.exe C:\\apps\\ui.hta", "mshta.exe", RefKind.script_file, "C:\\apps\\ui.hta"),
])
def test_runtime_script_references(cmd, image, kind, value):
    assert refs(launch(cmd, image=image))[kind] == [value]


def test_wsl_exec_is_parsed_nested():
    p = launch('wsl.exe -d distro-1 -e bash -c "ls -la"', image="C:\\Windows\\System32\\wsl.exe")
    assert p.family is ShellFamily.wsl
    (inner,) = p.nested
    assert inner.family is ShellFamily.posix_shell
    assert refs(inner)[RefKind.inline_command] == ["ls -la"]


def test_urls_are_text_references_only():
    p = launch("tool.exe --get https://example.invalid/a.ps1", image="tool.exe")
    assert refs(p) == {RefKind.url: ["https://example.invalid/a.ps1"]}


def test_nesting_is_bounded():
    cfg = CFG.model_copy(update={"max_nesting": 1})
    p = parse_launch(LaunchRecord(record_id="res-1", image="/bin/bash",
                                  command_line="bash -c \"sh -c 'echo x'\""), cfg)
    assert p.nested[0].nested == ()
    assert Truncation.nesting_bound in p.nested[0].truncation


# --- launch evidence vs captured text --------------------------------------------------------------------------

def test_launch_and_captured_text_are_distinct_types():
    lr = LaunchRecord(record_id="res-1", image="powershell.exe", command_line="powershell -File C:\\j\\a.ps1",
                      process_guid="g-1")
    ct = CapturedText(record_id="res-2", capture_kind="script_block", text="Write-Output x",
                      family=ShellFamily.powershell, process_guid="g-1")
    launches, captures = parse_records([lr], [ct], CFG)
    (pl,), (pc,) = launches, captures
    assert isinstance(pl, ParsedCommand) and pl.evidence_kind is EvidenceKind.launch
    assert isinstance(pc, ParsedCapture) and pc.evidence_kind is EvidenceKind.captured_text
    assert pc.process_ref == "res-1"
    assert not hasattr(pc, "tokens") and not hasattr(pl, "text")
    with pytest.raises(pydantic.ValidationError):
        ParsedCommand.model_validate(pc.model_dump())


def test_captured_text_refs_indicators_and_fragments():
    text = "$a = [char]87+[char]114; . C:\\jobs\\helper.ps1; iwr https://example.invalid/x"
    pc = parse_capture(CapturedText(record_id="res-2", capture_kind="script_block", text=text,
                                    interpreter="powershell.exe", fragment=(2, 3)), CFG)
    assert pc.family is ShellFamily.powershell
    assert {(r.kind, r.value) for r in pc.script_refs} == {
        (RefKind.script_file, "C:\\jobs\\helper.ps1"), (RefKind.url, "https://example.invalid/x")}
    assert IndicatorCode.char_codes in codes(pc)
    assert Incomplete.fragment in pc.incomplete
    assert Incomplete.no_process_link in pc.incomplete


def test_captured_text_bounded_and_truncation_marked():
    pc = parse_capture(CapturedText(record_id="res-2", capture_kind="shell_history", text="echo x\n" * 1000,
                                    truncated=True), CFG)
    assert len(pc.text) <= CFG.max_chars
    assert {Truncation.input_bound, Truncation.source_flag} <= set(pc.truncation)
    assert pc.truncated


# --- truncation and incomplete records --------------------------------------------------------------------------

def test_source_truncation_flag_marks_last_token():
    p = launch("tool.exe --name abc", image="tool.exe", command_line_truncated=True)
    assert Truncation.source_flag in p.truncation and p.truncated
    assert p.tokens[-1].cut and not p.tokens[0].cut


@pytest.mark.parametrize("n", [8191, 32767])
def test_length_at_known_platform_limit(n):
    cfg = CFG.model_copy(update={"max_chars": 40000})
    p = parse_launch(LaunchRecord(record_id="res-1", image="tool.exe", command_line="tool.exe " + "a" * (n - 9)),
                     cfg)
    assert Truncation.known_limit in p.truncation


def test_site_known_limit():
    cfg = CFG.model_copy(update={"extra_known_limits": (20,)})
    p = parse_launch(LaunchRecord(record_id="res-1", image="tool.exe", command_line="tool.exe " + "a" * 11), cfg)
    assert Truncation.known_limit in p.truncation


def test_input_bound_is_marked_not_silent():
    p = launch("tool.exe " + "x " * 3000, image="tool.exe")
    assert Truncation.input_bound in p.truncation
    assert len(p.command_line) <= CFG.max_chars
    assert p.tokens[-1].cut


def test_token_bound_is_marked():
    p = launch("tool.exe " + " ".join(f"a{i}" for i in range(100)), image="tool.exe")
    assert len(p.tokens) == CFG.max_tokens
    assert Truncation.token_bound in p.truncation and p.tokens[-1].cut


def test_unterminated_quote_suggests_truncation():
    p = launch("bash -c 'echo abc", image="/bin/bash")
    assert Truncation.unterminated_quote in p.truncation
    assert p.tokens[-1].cut and p.tokens[-1].text == "echo abc"


def test_missing_command_line_and_executable():
    p = launch(None)
    assert {Incomplete.missing_command_line, Incomplete.missing_executable} <= set(p.incomplete)
    assert p.tokens == () and p.family is ShellFamily.unknown


# --- obfuscation indicators (flags with reasons, never verdicts) ----------------------------------------------

@pytest.mark.parametrize(("cmd", "image", "code"), [
    ("tool.exe --data " + base64.b64encode(b"plain words here for the illustrative payload 01").decode(),
     "tool.exe", IndicatorCode.base64_like),
    ("powershell -c \"[Convert]::FromBase64String($v)\"", "powershell.exe", IndicatorCode.decode_reference),
    ("sh -c 'base64 -d f.txt'", "/bin/sh", IndicatorCode.decode_reference),
    ("cmd /c p^o^w^e^r^s^h^e^l^l -v", "cmd.exe", IndicatorCode.escape_insertion),
    ("powershell -c \"w`r`i`t`e-output x\"", "powershell.exe", IndicatorCode.escape_insertion),
    ("powershell -c \"& ('Wri'+'te-Out'+'put') x\"", "powershell.exe", IndicatorCode.string_concatenation),
    ("powershell -c \"('{1}{0}' -f 'put','Out')\"", "powershell.exe", IndicatorCode.string_concatenation),
    ("powershell -c \"[char]87+[char]114+[char]105\"", "powershell.exe", IndicatorCode.char_codes),
    ("node -e \"String.fromCharCode(72,101,108,108,111,44,32,120)\"", "node", IndicatorCode.char_codes),
    ("PoWeRsHeLl.exe -NoProfile", None, IndicatorCode.unusual_casing),
    ("cmd /c %COMSPEC:~-7,3%", "cmd.exe", IndicatorCode.env_substring),
    ("bash -c 'echo ${HOME:0:1}'", "/bin/bash", IndicatorCode.env_substring),
    ("tool.exe " + "a " * 600, "tool.exe", IndicatorCode.long_command_line),
])
def test_each_indicator(cmd, image, code):
    p = launch(cmd, image=image)
    assert code in codes(p)
    (ind,) = [i for i in p.indicators if i.code is code]
    assert ind.reason and cmd[-12:] not in ind.reason  # reasons are fixed templates, not record content


@pytest.mark.parametrize("cmd", [
    "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\work\\GetChildItem.ps1",
    'cmd.exe /c "echo a ^| b"',
    "bash -c 'ls -la /var/log'",
    "python3 /opt/jobs/task.py --getElementById x",
    "tool.exe --hash 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
])
def test_benign_commands_raise_no_indicators(cmd):
    assert not codes(launch(cmd))


# --- redaction --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("cmd", "image"), [
    (f"tool.exe --password {PW}", "tool.exe"),
    (f"mysql -u svc -p{PW} db", "/usr/bin/mysql"),
    (f"mysqldump -p {PW} db", "/usr/bin/mysqldump"),
    (f"net use \\\\files\\share {PW} /user:dom\\svc", "net.exe"),
    (f"cmd /c \"net use Z: \\\\files\\share {PW}\"", "cmd.exe"),
    (f"powershell -c \"$s = ConvertTo-SecureString '{PW}' -AsPlainText -Force\"", "powershell.exe"),
    (f"tool.exe \"Server=db;Database=d;Password={PW};\"", "tool.exe"),
    (f"curl -u svc:{PW} https://example.invalid/", "/usr/bin/curl"),
    ("curl " + "https://svc:" + PW + "@example.invalid/", "/usr/bin/curl"),
    (f"psexec.exe \\\\host-1 -u svc -p {PW} cmd", "psexec.exe"),
])
def test_secrets_redacted_everywhere(cmd, image):
    p = launch(cmd, image=image)
    dumped = p.model_dump_json()
    assert PW not in dumped
    assert MARK in dumped


def test_captured_text_secrets_redacted():
    pc = parse_capture(CapturedText(record_id="res-2", capture_kind="script_block",
                                    text=f"$c = ConvertTo-SecureString -String \"{PW}\" -AsPlainText -Force"), CFG)
    assert PW not in pc.model_dump_json()


def test_control_and_bidi_characters_removed():
    p = launch("tool.exe a\u202eb\x07c", image="tool.exe")
    assert texts(p)[1] == "abc"
    assert "\u202e" not in p.command_line


# --- contracts -------------------------------------------------------------------------------------------------

def test_outputs_are_immutable_and_json_safe():
    p = launch(f"cmd /c powershell -enc {b64_utf16('Write-Output x')}", image="cmd.exe")
    json.dumps(p.model_dump(mode="json"))
    with pytest.raises(pydantic.ValidationError):
        p.family = ShellFamily.unknown


def test_config_has_no_defaults_for_thresholds():
    with pytest.raises(pydantic.ValidationError):
        CommandConfig()


def test_launch_from_normalized_event():
    ev = NormalizedEvent(source_id="src-1", source_event_id="e-1", timestamp=T0, timestamp_precision="second",
                         device_ref="dev-1", mapping_version="map-1",
                         provenance=Provenance(adapter="fake", adapter_version="0", retrieved_at=T0),
                         process=ProcessInfo(name="C:\\Windows\\System32\\cmd.exe", pid=20, parent_name="x.exe",
                                             parent_pid=10, command_line="cmd /c echo a",
                                             command_line_truncated=True))
    lr = launch_from_event(ev)
    assert (lr.record_id, lr.host, lr.pid, lr.ppid, lr.start) == ("src-1:e-1", "dev-1", 20, 10, T0)
    p = parse_launch(lr, CFG)
    assert p.family is ShellFamily.cmd and Truncation.source_flag in p.truncation
    assert launch_from_event(ev.model_copy(update={"process": None})) is None


@pytest.mark.parametrize("ch", ["\u200b", "\u2060", "\u00ad", "\ufeff"])
@pytest.mark.parametrize(("cmd", "image"), [
    ("tool.exe --pass{ch}word {pw} x", "tool.exe"),
    ("mysql -u svc -p{ch}{pw} db", "/usr/bin/mysql"),
    ("powershell -c \"ConvertTo-Secure{ch}String '{pw}'\"", "powershell.exe"),
])
def test_invisible_characters_cannot_hide_a_secret(ch, cmd, image):
    """M3: format characters (zero-width, soft hyphen, BOM) are stripped before secrets are looked for."""
    p = launch(cmd.format(ch=ch, pw=PW), image=image)
    dumped = p.model_dump_json()
    assert PW not in dumped and MARK in dumped and ch not in p.command_line
