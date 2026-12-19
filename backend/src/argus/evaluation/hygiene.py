"""Public checkout hygiene scan (task 00C). Pure stdlib.

Fails when a checkout contains credentials, workplace-style data files, personal data
patterns, development session memory, live query artifacts or synthetic population
generators. Findings are printed as ``path:line:rule``; matched values are never printed.

Usage: ``python -m argus.evaluation.hygiene <repo-root> [--allowlist FILE]``
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

MAX_BYTES = 1_000_000  # shortcut: larger text files are not content-scanned; raise if real sources grow
DEFAULT_ALLOWLIST = "backend/tests/contract/allowlist.txt"

# Third-party vendored dev tools: only the secret scan applies to these.
VENDORED_PREFIXES = (".claude/skills/", ".claude/licenses/")
# Directories skipped when walking a checkout without git metadata (e.g. a Docker build context).
WALK_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", "dist"}


class Finding(NamedTuple):
    path: str
    line: int  # 0 for path-level findings
    rule: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}:{self.rule}"


# --- content rules -------------------------------------------------------------------------------

SECRET_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("secret.private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("secret.aws_access_key", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b")),
    ("secret.github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("secret.slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("secret.bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{20,}=*")),
    (
        "secret.assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|client[_-]?secret)"
            r"[\"']?\s*[:=]\s*[\"']([^\"'\s<>${}]{6,})[\"']"
        ),
    ),
    ("secret.connection_string", re.compile(r"(?<![A-Za-z0-9_+.-])[a-z][a-z0-9+.-]{0,31}://[^\s:/@\"'<>]+:([^\s@/\"'<>]+)@[\w.-]+")),
]

# Values that are obviously placeholders, not credentials.
PLACEHOLDER = re.compile(r"(?i)^(?:x+|\*+|\.+|changeme|change-me|placeholder|redacted|example\w*|dummy|test\w*)$")

EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
ALLOWED_EMAILS = {"noreply@anthropic.com"}
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "example.invalid"}
ALLOWED_EMAIL_TLDS = (".example", ".invalid", ".test", ".localhost")

PHONE = re.compile(r"(?<![\w.-])(?:\+\d{1,3}[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.-])")
SSN = re.compile(r"(?<![\w-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])")
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
ALLOWED_NETS = [
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "0.0.0.0/32", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
]

SYNTHETIC_IMPORT = re.compile(
    r"^\s*(?:import|from)\s+(?:faker|mimesis)\b"
    r"|(?:require\(|from\s+|import\s+)[\"'](?:@faker-js/faker|faker|mimesis)[\"']",
    re.MULTILINE,
)
SYNTHETIC_DEP = re.compile(r"(?i)(?:^|[\"'\s/])(?:@faker-js/faker|faker|mimesis)(?=[\"'\s=<>~!\[@:,]|$)")
MANIFESTS = re.compile(r"(?:^|/)(?:pyproject\.toml|package\.json|uv\.lock|package-lock\.json|requirements[^/]*\.txt)$")
CODE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}

# --- path rules ----------------------------------------------------------------------------------

DATA_SUFFIXES = {
    ".csv", ".tsv", ".jsonl", ".ndjson", ".parquet", ".xlsx", ".xls", ".sqlite", ".sqlite3", ".db",
    ".duckdb", ".pcap", ".pcapng", ".evtx", ".log",
}
PATH_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("memory.claude_mem", re.compile(r"(?i)(?:^|/)\.?claude-mem(?:/|$)|\.mem$|(?:^|/)chroma(?:[./]|$)|(?:^|/)observations[^/]*\.db$")),
    ("memory.local_settings", re.compile(r"(?:^|/)\.claude/settings\.local\.json$")),
    ("memory.transcript", re.compile(r"(?i)(?:^|/)[^/]*transcript[^/]*\.(?:jsonl|json|txt|md)$")),
    ("secret.env_file", re.compile(r"(?:^|/)\.env(?:\.[^/]*)?$")),
    ("secret.key_file", re.compile(r"(?i)\.(?:pem|key|p12|pfx|jks|keystore)$|(?:^|/)id_(?:rsa|dsa|ecdsa|ed25519)$")),
    ("query.har", re.compile(r"(?i)\.har$")),
    (
        "query.result_file",
        re.compile(
            r"(?i)(?:^|/)[^/]*(?:query[_-]?(?:results?|output|dump)|results?[_-]dump|search[_-]results?"
            r"|(?:http[_-]?)?response[_-]?\d*\.(?:json|xml|html|txt))[^/]*$"
        ),
    ),
]


def _ip_flagged(text: str) -> bool:
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False  # not a valid address, e.g. a version string with an octet > 255
    return not any(addr in net for net in ALLOWED_NETS)


def _email_flagged(match: re.Match[str]) -> bool:
    domain = match.group(1).lower()
    return not (
        match.group(0).lower() in ALLOWED_EMAILS
        or domain in ALLOWED_EMAIL_DOMAINS
        or any(domain.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS)
        or domain.endswith(ALLOWED_EMAIL_TLDS)
    )


def scan_path(rel: str) -> list[Finding]:
    found = [Finding(rel, 0, rule) for rule, pat in PATH_RULES if pat.search(rel)]
    if Path(rel).suffix.lower() in DATA_SUFFIXES:
        found.append(Finding(rel, 0, "data.export_file"))
    return found


def scan_text(rel: str, text: str) -> list[Finding]:
    vendored = rel.startswith(VENDORED_PREFIXES)
    manifest = bool(MANIFESTS.search(rel))
    code = Path(rel).suffix.lower() in CODE_SUFFIXES
    found: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for rule, pat in SECRET_RULES:
            m = pat.search(line)
            if m and not (m.groups() and PLACEHOLDER.match(m.group(1))):
                found.append(Finding(rel, lineno, rule))
        if vendored:
            continue
        if any(_email_flagged(m) for m in EMAIL.finditer(line)):
            found.append(Finding(rel, lineno, "pii.email"))
        if PHONE.search(line):
            found.append(Finding(rel, lineno, "pii.phone"))
        if SSN.search(line):
            found.append(Finding(rel, lineno, "pii.ssn"))
        if any(_ip_flagged(m.group(0)) for m in IPV4.finditer(line)):
            found.append(Finding(rel, lineno, "pii.ipv4"))
        if code and SYNTHETIC_IMPORT.search(line):
            found.append(Finding(rel, lineno, "synthetic.import"))
        if manifest and SYNTHETIC_DEP.search(line):
            found.append(Finding(rel, lineno, "synthetic.dependency"))
    return found


def list_files(root: Path) -> list[str]:
    """Tracked plus untracked-not-ignored files; falls back to a walk without git metadata."""
    if (root / ".git").exists():
        out = subprocess.run(
            ["git", "ls-files", "-co", "--exclude-standard", "-z"],
            cwd=root, check=True, capture_output=True,
        ).stdout.decode()
        return sorted({p for p in out.split("\0") if p and (root / p).is_file()})
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in WALK_SKIP_DIRS]
        files += [Path(dirpath, f).relative_to(root).as_posix() for f in filenames]
    return sorted(files)


def load_allowlist(path: Path | None) -> set[tuple[str, str]]:
    """Lines ``path:rule:reason`` (rule may be ``*``). Blank lines and ``#`` comments ignored."""
    entries: set[tuple[str, str]] = set()
    if path is None or not path.is_file():
        return entries
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(":", 2)]
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"{path}:{n}: allowlist entries need path:rule:reason")
        entries.add((parts[0], parts[1]))
    return entries


def scan(root: Path, allowlist: Path | None = None) -> list[Finding]:
    root = root.resolve()
    allowed = load_allowlist(allowlist)
    findings: list[Finding] = []
    for rel in list_files(root):
        findings += scan_path(rel)
        full = root / rel
        if full.stat().st_size > MAX_BYTES:
            continue
        data = full.read_bytes()
        if b"\0" in data[:8192]:
            continue  # binary
        findings += scan_text(rel, data.decode("utf-8", errors="replace"))
    return [f for f in findings if (f.path, f.rule) not in allowed and (f.path, "*") not in allowed]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--allowlist", type=Path, help=f"default: <root>/{DEFAULT_ALLOWLIST}")
    args = parser.parse_args(argv)
    findings = scan(args.root, args.allowlist or args.root / DEFAULT_ALLOWLIST)
    for f in findings:
        print(f)
    print(f"hygiene: {len(findings)} finding(s)", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
