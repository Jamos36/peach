"""00C: public checkout hygiene. Offending samples are assembled at runtime into tmp_path so this
file never trips the scanner itself; nothing is written into the repository."""

import shutil
import subprocess
from pathlib import Path

import pytest

from argus.evaluation import hygiene

REPO_ROOT = Path(__file__).resolve().parents[3]
ALLOWLIST = Path(__file__).with_name("allowlist.txt")


def rules(tmp_path: Path, files: dict[str, str]) -> set[str]:
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return {f.rule for f in hygiene.scan(tmp_path)}


def test_repository_checkout_is_clean():
    findings = hygiene.scan(REPO_ROOT, ALLOWLIST)
    assert not findings, "\n".join(map(str, findings))


def test_allowlist_entries_are_well_formed():
    hygiene.load_allowlist(ALLOWLIST)  # raises on entries without path:rule:reason


J = "".join  # assemble samples so literals in this file stay inert

CONTENT_CASES = {
    "secret.private_key": J(["-----BEGIN RSA ", "PRIVATE KEY-----"]),
    "secret.aws_access_key": J(["AKIA", "Q" * 16]),
    "secret.github_token": J(["ghp", "_", "a" * 36]),
    "secret.slack_token": J(["xox", "b-", "1234567890-abcdef"]),
    "secret.bearer_token": J(["Authorization: Bear", "er ", "abcDEF0123456789abcdef.xyz"]),
    "secret.assignment": J(["pass", "word = '", "s3cr3tValue!", "'"]),
    "secret.connection_string": J(["postgres", "://svc:", "hunter22", "@db.internal/argus"]),
    "pii.email": J(["subj-a", "@", "corp.internal.net"]),
    "pii.phone": J(["call ", "555", "-867-", "5309"]),
    "pii.ssn": J(["id ", "123", "-45-", "6789"]),
    "pii.ipv4": J(["host ", "10.", "1.2.3"]),
}


@pytest.mark.parametrize("rule", sorted(CONTENT_CASES))
def test_content_rule_fires(tmp_path, rule):
    assert rule in rules(tmp_path, {"notes.md": CONTENT_CASES[rule] + "\n"})


@pytest.mark.parametrize(
    "rel",
    [
        "exports/events.csv", "a.jsonl", "a.parquet", "a.xlsx", "a.sqlite", "a.db", "a.duckdb",
        "a.pcap", "a.evtx", "app.log",
    ],
)
def test_data_file_fires(tmp_path, rel):
    assert "data.export_file" in rules(tmp_path, {rel: "x\n"})


@pytest.mark.parametrize(
    ("rel", "rule"),
    [
        (".claude-mem/state.txt", "memory.claude_mem"),
        ("notes.mem", "memory.claude_mem"),
        ("chroma/index.bin", "memory.claude_mem"),
        ("observations-1.db", "memory.claude_mem"),
        (".claude/settings.local.json", "memory.local_settings"),
        ("session-transcript.jsonl", "memory.transcript"),
        (".env", "secret.env_file"),
        ("backend/.env.prod", "secret.env_file"),
        ("tls/server.pem", "secret.key_file"),
        ("capture.har", "query.har"),
        ("query_results.json", "query.result_file"),
        ("splunk-search-results.txt", "query.result_file"),
        ("response_2.json", "query.result_file"),
    ],
)
def test_path_rule_fires(tmp_path, rel, rule):
    assert rule in rules(tmp_path, {rel: "x\n"})


def test_synthetic_generators_fire(tmp_path):
    found = rules(
        tmp_path,
        {
            "gen.py": J(["from fa", "ker import Faker\n"]),
            "gen.ts": J(["import { faker } from '@fa", "ker-js/faker'\n"]),
            "pyproject.toml": J(["dependencies = [\"mim", "esis>=1\"]\n"]),
        },
    )
    assert {"synthetic.import", "synthetic.dependency"} <= found
    assert {f.path for f in hygiene.scan(tmp_path)} == {"gen.py", "gen.ts", "pyproject.toml"}


def test_clean_content_passes(tmp_path):
    clean = "\n".join(
        [
            "Co-Authored-By: Claude <" + "noreply" + "@anthropic.com>",
            "contact " + "ops" + "@example.org or " + "x" + "@site.example",
            "bind 127.0.0.1 and 0.0.0.0, docs host 192.0.2.10, 198.51.100.7, 203.0.113.9",
            "version 1.2.3.400 date 2026-12-17 ts 2026-12-17T10:00:00Z",
            "password = '" + "changeme" + "'  api_key = \"${API_KEY}\"",
            "url = postgres://argus@localhost/argus",
            "subjects: subj-a, src-1, res-1",
        ]
    )
    assert rules(tmp_path, {"README.md": clean, "src/mod.py": "import polars\n"}) == set()


def test_vendored_skills_only_get_secret_scan(tmp_path):
    pii = J(["someone", "@", "vendor.io ", "10.", "0.0.1"])
    assert rules(tmp_path, {".claude/skills/x/SKILL.md": pii}) == set()
    secret = J(["ghp", "_", "b" * 36])
    assert rules(tmp_path, {".claude/licenses/L.txt": secret}) == {"secret.github_token"}


def test_findings_never_include_secret_value(tmp_path, capsys):
    value = J(["s3cr3t", "Value!"])
    (tmp_path / "cfg.py").write_text(f"api_key = '{value}'\n", encoding="utf-8")
    assert hygiene.main([str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert "cfg.py:1:secret.assignment" in out.out
    assert value not in out.out + out.err


def test_allowlist_suppresses_by_path_and_rule(tmp_path):
    (tmp_path / "a.csv").write_text("x\n", encoding="utf-8")
    allow = tmp_path / "allow.txt"
    allow.write_text("a.csv:data.export_file:structural header only, reviewed\n", encoding="utf-8")
    assert hygiene.scan(tmp_path, allow) == []
    allow.write_text("a.csv:data.export_file:\n", encoding="utf-8")
    with pytest.raises(ValueError):
        hygiene.scan(tmp_path, allow)


def test_binary_and_oversize_files_skip_content_scan(tmp_path, monkeypatch):
    secret = J(["ghp", "_", "c" * 36]).encode()
    (tmp_path / "blob.bin").write_bytes(b"\0" + secret)
    monkeypatch.setattr(hygiene, "MAX_BYTES", 10)
    (tmp_path / "big.txt").write_bytes(secret)
    assert hygiene.scan(tmp_path) == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_listing_respects_gitignore(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "rows.csv").write_text("x\n", encoding="utf-8")
    (tmp_path / "kept.csv").write_text("x\n", encoding="utf-8")
    assert [str(f) for f in hygiene.scan(tmp_path)] == ["kept.csv:0:data.export_file"]


@pytest.mark.parametrize("line", ["a." * 32768, "a+" * 32768, "1." * 32768, "x-" * 32768, "a+b://" * 10922,
                                  "a%" * 32768], ids=range(6))
def test_scan_text_is_linear_on_adversarial_lines(line):
    """M4: no super-linear backtracking on long lines (the pilot scans API output)."""
    import time
    start = time.perf_counter()
    hygiene.scan_text("x.txt", line)
    assert time.perf_counter() - start < 0.5
