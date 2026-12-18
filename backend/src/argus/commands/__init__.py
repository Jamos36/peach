"""Command and script evidence parsing (task 11A). Pure text processing: no interpreter, shell, subprocess,
eval, deserialization or file access (enforced by tests/test_commands_safety.py).

Launch evidence (`ParsedCommand`: a process start with its arguments) and captured text (`ParsedCapture`: script
blocks, history, captured content) are separate types and are never merged. Encoded content is flagged and
measured, never decoded into the output.

Display contract for the UI (11B) and reports: every text field is inert plain text. Render it escaped, never as
HTML or Markdown, never make URLs or paths clickable automatically, never offer "run" or "decode" actions.
Outputs hold redacted command text in memory only; do not spill them to frames, scratch files or logs.
"""

from .lineage import build_lineage
from .model import (
    CapturedText,
    CommandConfig,
    EvidenceKind,
    Incomplete,
    Indicator,
    IndicatorCode,
    LaunchRecord,
    Lineage,
    ParsedCapture,
    ParsedCommand,
    RefKind,
    ScriptRef,
    ShellFamily,
    Token,
    TokenKind,
    Truncation,
)
from .parse import KNOWN_LIMITS, classify, launch_from_event, parse_capture, parse_launch, parse_records

__all__ = [
    "KNOWN_LIMITS", "CapturedText", "CommandConfig", "EvidenceKind", "Incomplete", "Indicator", "IndicatorCode",
    "LaunchRecord", "Lineage", "ParsedCapture", "ParsedCommand", "RefKind", "ScriptRef", "ShellFamily", "Token",
    "TokenKind", "Truncation", "build_lineage", "classify", "launch_from_event", "parse_capture", "parse_launch",
    "parse_records",
]
