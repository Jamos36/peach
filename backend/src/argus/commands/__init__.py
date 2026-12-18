"""Command and script evidence parsing (task 11A). Pure text processing: no interpreter, shell, subprocess,
eval, deserialization or file access (enforced by tests/test_commands_safety.py).

Launch evidence (`ParsedCommand`: a process start with its arguments) and captured text (`ParsedCapture`: script
blocks, history, captured content) are separate types and are never merged. Encoded content is flagged and
measured, never decoded into the output.

Display contract for the UI (11B) and reports: every text field is inert plain text. Render it escaped, never as
HTML or Markdown, never make URLs or paths clickable automatically, never offer "run" or "decode" actions.
Outputs hold redacted command text in memory only; do not spill them to frames, scratch files or logs.

11B: `review` (value-free command shapes, frequency comparisons), `policy.may_alert` (encoded content or
obfuscation flags alone never alert) and `summary` (optional model hypothesis over the redacted structure; import
`argus.commands.summary` explicitly, it needs the inference module).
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
from .policy import INDICATOR_ONLY, alert_block, may_alert
from .review import ReviewConfig, ShapeFrequency, SummaryConfig, shape

__all__ = [
    "INDICATOR_ONLY",
    "KNOWN_LIMITS",
    "CapturedText",
    "CommandConfig",
    "EvidenceKind",
    "Incomplete",
    "Indicator",
    "IndicatorCode",
    "LaunchRecord",
    "Lineage",
    "ParsedCapture",
    "ParsedCommand",
    "RefKind",
    "ReviewConfig",
    "ScriptRef",
    "ShapeFrequency",
    "ShellFamily",
    "SummaryConfig",
    "Token",
    "TokenKind",
    "Truncation",
    "alert_block",
    "build_lineage",
    "classify",
    "launch_from_event",
    "may_alert",
    "parse_capture",
    "parse_launch",
    "parse_records",
    "shape",
]
