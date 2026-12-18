"""Alert gate for command evidence (11B). Used by alerts (15A/15B) before any alert is raised from command evidence.

Encoded content and obfuscation flags are reasons for review, never a basis for an operational alert: a parsed
command or capture whose only basis is its own indicators (encoding, base64, escape insertion, concatenation, char
codes, casing, length, environment substrings) may not alert. An alert needs an independent basis supplied by the
caller (for example a validated rule match or an analyst decision), named in `basis`.
"""

from collections.abc import Iterable

from .model import IndicatorCode, ParsedCapture, ParsedCommand

INDICATOR_ONLY = "encoding_or_obfuscation_only"
_FLAG_CODES = frozenset(c.value for c in IndicatorCode)


def may_alert(parsed: ParsedCommand | ParsedCapture, basis: Iterable[str] = ()) -> bool:
    """False unless `basis` names at least one reason that is not one of the parsed record's indicator flags.
    Indicator codes given as basis (any case) do not count, nor do blank strings."""
    flags = _FLAG_CODES | {i.code.value for i in parsed.indicators}
    return any(b.strip() and b.strip().lower() not in flags for b in basis)


def alert_block(parsed: ParsedCommand | ParsedCapture, basis: Iterable[str] = ()) -> str | None:
    """`INDICATOR_ONLY` when `may_alert` refuses, else None (for audit and UI reasons)."""
    return None if may_alert(parsed, basis) else INDICATOR_ONLY
