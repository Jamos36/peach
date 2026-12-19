"""Command review (11B): normalized command shapes and frequency comparisons over parsed, redacted launches.

Pure functions over 11A output. A shape is the executable base name plus the option skeleton without values, for
example `powershell -noprofile -encodedcommand <encoded>`: it is derived from redacted tokens only, so it never
carries a value, secret or encoded payload. Frequencies are counts of launches with numerator, denominator and the
period they were measured over; anything not measured completely stays None (unknown), never zero.
"""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import NonNegativeInt, PositiveInt

from argus.contracts import Contract, Interval
from argus.inference.redact import category

from .lineage import base_name
from .model import CommandConfig, ParsedCommand, RefKind, ShellFamily, TokenKind

ENCODED = "<encoded>"
UNKNOWN_EXECUTABLE = "<unknown executable>"
MAX_SHAPE_PARTS = 24  # executable + options/placeholders; longer skeletons end with "..."
_PLACEHOLDER = {TokenKind.value: "<value>", TokenKind.positional: "<arg>", TokenKind.inline: "<code>"}
OPTION = "<option>"
UNEXPECTED_EXECUTABLE = "<executable>"
# Families whose single-dash options are parameter names (-NoProfile), never a short flag with an attached value.
_NAMED_PARAMETERS = {ShellFamily.powershell, ShellFamily.windows_script_host, ShellFamily.mshta}
_SHORT_ATTACHED = re.compile(r"-[^-\s]..*", re.DOTALL)
_CASE_INSENSITIVE = {ShellFamily.cmd, ShellFamily.powershell, ShellFamily.windows_script_host, ShellFamily.mshta}


class ReviewConfig(Contract):
    """Site configuration for command review (P-007: no production defaults).

    `parse` bounds 11A parsing. A frequency comparison reads at most `max_scan_events` events live from the source
    (pages of `scan_page_size`); past the bound the comparison is unknown, never partial. `compare_peers` also
    counts the other subjects of the same run (scans their records too). `summary` holds the model call limits;
    None leaves the contextual summary unavailable (`summary_unset`)."""

    parse: CommandConfig
    max_scan_events: PositiveInt
    scan_page_size: PositiveInt
    compare_peers: bool = False
    summary: "SummaryConfig | None" = None


class SummaryConfig(Contract):
    requests: PositiveInt
    output_retries: NonNegativeInt
    total_tokens: PositiveInt | None
    timeout_seconds: float
    field_chars: PositiveInt  # per text field sent to the model


ReviewConfig.model_rebuild()


def shape(p: ParsedCommand) -> str:
    """Executable + option skeleton without values. Consecutive identical placeholders collapse to one.

    Shapes are shown to analysts and sent to models (framework mapping facts), so every part is a placeholder or a
    `category()` token: a value attached to a short option (`-pVALUE`, `-uVALUE`; outside the families whose
    single-dash options are parameter names) becomes `-p <value>`, and an option or executable name that is not
    vocabulary-shaped becomes `<option>` / `<executable>`."""
    case_fold = p.family in _CASE_INSENSITIVE
    encoded_via = {r.via for r in p.script_refs if r.kind is RefKind.encoded_command and r.via}
    exe = base_name(p.executable) or base_name(p.tokens[0].text if p.tokens else None)
    exe = UNKNOWN_EXECUTABLE if not exe else exe if category(exe) == exe else UNEXPECTED_EXECUTABLE
    parts = [exe]
    after_encoded = False
    for t in p.tokens[1:]:
        if t.kind is TokenKind.option:
            name, sep, _ = split_option(t.text)
            if not sep and p.family not in _NAMED_PARAMETERS and _SHORT_ATTACHED.match(name):
                name, sep = name[:2], "attached"  # -pVALUE: the value is not part of the shape
            bare = name.lstrip("-/\u2013\u2014\u2015")  # category() of the record text, before case folding
            vocabulary = bool(bare) and len(bare) < len(name) and category(bare) == bare
            parts.append(OPTION if not vocabulary else name.lower() if case_fold else name)
            after_encoded = t.text in encoded_via
            if sep:  # attached value: -ec:..., --opt=..., -pVALUE
                parts.append(ENCODED if after_encoded else "<value>")
                after_encoded = False
            continue
        part = ENCODED if after_encoded and t.kind is TokenKind.value else _PLACEHOLDER.get(t.kind, "<arg>")
        after_encoded = False
        if parts[-1] != part:
            parts.append(part)
    if len(parts) > MAX_SHAPE_PARTS:
        parts = [*parts[:MAX_SHAPE_PARTS], "..."]
    return " ".join(parts)


def split_option(text: str) -> tuple[str, str, str]:
    """`-Opt:value` / `--opt=value` -> (name, separator, value). A leading `/` (cmd switches) keeps `:` values."""
    cut = [i for i in (text.find("=", 1), text.find(":", 1)) if i > 0]
    if not cut:
        return text, "", ""
    i = min(cut)
    return text[:i], text[i], text[i + 1:]


# Frequency comparison ------------------------------------------------------------------------------------------

HistoryState = Literal["covered", "not_covered", "scan_bound", "source_truncated", "not_applicable"]


class Count(Contract):
    numerator: NonNegativeInt  # launches with this shape
    denominator: NonNegativeInt  # launches (process records) of the subject in the same period


class PeerCount(Contract):
    subjects_with_shape: NonNegativeInt  # other subjects of the run with at least one launch of this shape
    subjects: NonNegativeInt  # other subjects of the run compared (whole run interval)


class ShapeFrequency(Contract):
    shape: str
    family: ShellFamily
    window: Count | None  # None: the window read was not complete
    history: Count | None  # comparison period (run interval outside the window); None: unknown or not applicable
    first_seen: datetime | None  # earliest launch of this shape for the subject in the run, when history covered
    first_seen_in_run: bool | None  # True: no launch of this shape before the window in the covered run
    peers: PeerCount | None = None


@dataclass
class Tally:
    """Counters accumulated while scanning one period. Holds no command text: shapes are value-free skeletons."""

    complete: bool = True
    reason: HistoryState | None = None
    launches: Counter = field(default_factory=Counter)  # subject -> launches
    shapes: Counter = field(default_factory=Counter)  # (subject, shape) -> launches
    families: dict[str, ShellFamily] = field(default_factory=dict)
    first: dict[tuple[str, str], datetime] = field(default_factory=dict)

    def add(self, subject: str, p: ParsedCommand, at: datetime) -> None:
        s = shape(p)
        self.launches[subject] += 1
        self.shapes[(subject, s)] += 1
        self.families.setdefault(s, p.family)
        if (subject, s) not in self.first or at < self.first[(subject, s)]:
            self.first[(subject, s)] = at

    def stop(self, reason: HistoryState) -> None:
        self.complete, self.reason = False, reason


def compare(subject: str, window: Tally, history: Tally | None, history_covered: bool, peers: Iterable[str] = ()
            ) -> tuple[HistoryState, tuple[ShapeFrequency, ...]]:
    """Per shape of the subject's window launches: window counts, comparison-period counts and first-seen labels.
    `history` None means the window is the whole run (nothing to compare). Peers are other subjects of the run
    whose launches were read in both tallies; their counts are given only when both reads were complete."""
    if history is None:
        state: HistoryState = "not_applicable"
    elif not history.complete:
        state = history.reason or "scan_bound"
    else:
        state = "covered" if history_covered else "not_covered"
    if not window.complete and state == "covered":
        state = window.reason or "scan_bound"
    known = state == "covered" and history is not None
    peer_list = sorted(set(peers) - {subject})
    with_peers = bool(peer_list) and window.complete and (history is None or history.complete)
    out = []
    for (subj, s), n in window.shapes.items():
        if subj != subject:
            continue
        first_w = window.first[(subj, s)]
        first_h = history.first.get((subj, s)) if known else None
        peer = None
        if with_peers:
            seen = [x for x in peer_list if window.shapes[(x, s)] or (history is not None and history.shapes[(x, s)])]
            peer = PeerCount(subjects_with_shape=len(seen), subjects=len(peer_list))
        out.append(ShapeFrequency(
            shape=s, family=window.families[s],
            window=Count(numerator=n, denominator=window.launches[subj]) if window.complete else None,
            history=Count(numerator=history.shapes[(subj, s)], denominator=history.launches[subj]) if known else None,
            first_seen=(min(first_w, first_h) if first_h else first_w) if known else None,
            first_seen_in_run=(first_h is None or first_h > first_w) if known else None,
            peers=peer))
    out.sort(key=lambda f: (-(f.window.numerator if f.window else 0), f.shape))
    return state, tuple(out)


def outside(run: Interval, window: Interval) -> tuple[Interval, ...]:
    """The run interval minus the window: zero, one or two intervals."""
    parts = []
    if run.start < window.start:
        parts.append(Interval(start=run.start, end=window.start))
    if window.end < run.end:
        parts.append(Interval(start=window.end, end=run.end))
    return tuple(parts)
