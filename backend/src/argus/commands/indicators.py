"""Possible-obfuscation indicators. Each is a reason for review with a fixed-template explanation that never
quotes record content. Base64 runs are decoded only to measure whether they decode to text; the decoded bytes
are discarded immediately and never stored, returned or passed anywhere."""

import base64
import binascii
import re

from .model import CommandConfig, Indicator, IndicatorCode

_DECODER = re.compile(r"(?i)frombase64string|\bbase64\s+(?:-d|-D|--decode)\b|certutil(?:\.exe)?\s+[-/]decode|"
                      r"\batob\s*\(|b64decode|\[convert\]::")
_ESCAPE = re.compile(r"(?<=[A-Za-z0-9])[\^`](?=[A-Za-z0-9])")
# One hit per joined fragment: 'a'+'b', each {n} placeholder of a format string used with -f, each -join.
_CONCAT = re.compile(r"(['\"])[^'\"\r\n]{0,64}\1\s*\+\s*(?=['\"])|\{\d+\}(?=(?:\{\d+\})*['\"]\s*-f\b)|-join\b")
_CHARCODE = re.compile(r"(?i)\[char\]\s*\d+|\bchrw?\s*\(\s*\d+\s*\)|fromcharcode|(?:\b\d{2,3}\s*,\s*){7,}\d{2,3}\b")
_ENVSUB = re.compile(r"%\w+:~-?\d+(?:,-?\d+)?%|%\w+:[^%=\s]+=[^%\s]*%|\$\{\w+:-?\d+(?::-?\d+)?\}|"
                     r"(?i:\$env:\w+\[\s*\d+)")
_WORD = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z]{6,}(?![A-Za-z0-9+/=_-])")
_RUN_CASE = re.compile(r"[A-Z]+|[a-z]+")


def _b64_runs(n: int) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{{{n},}}={{0,2}}(?![A-Za-z0-9+/=])")


def decodes_as(value: str) -> str:
    """'UTF-16LE text', 'text', 'non-text bytes' or 'not valid base64'. Decoded bytes are not kept."""
    v = value.strip()
    try:
        raw = base64.b64decode(v + "=" * (-len(v) % 4), validate=True)
    except (binascii.Error, ValueError):
        return "not valid base64"
    for enc, label in (("utf-16-le", "UTF-16LE text"), ("utf-8", "text")):
        if enc == "utf-16-le" and len(raw) % 2:
            continue
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if text and sum(32 <= ord(c) < 127 or c in "\r\n\t" for c in text) >= 0.9 * len(text):
            return label
    return "non-text bytes"


def encoded_command(via: str, value: str) -> Indicator:
    return Indicator(code=IndicatorCode.encoded_command,
                     reason=f"{via} argument of {len(value)} characters; decodes as {decodes_as(value)}")


def _mixed(run: str) -> bool:
    return any(c.isupper() for c in run) and any(c.islower() for c in run)


def _odd_case(word: str) -> bool:
    runs = _RUN_CASE.findall(word)
    return len(runs) >= 5 and len(word) / len(runs) <= 1.5


def text_indicators(text: str, full_len: int, cfg: CommandConfig) -> list[Indicator]:
    """Indicators measurable on the raw (in-memory, unredacted) text. `full_len` is the length before bounding."""
    out: list[Indicator] = []

    def add(code: IndicatorCode, reason: str) -> None:
        out.append(Indicator(code=code, reason=reason))

    runs = [m.group(0) for m in _b64_runs(cfg.min_base64_chars).finditer(text) if _mixed(m.group(0))]
    decoded = [decodes_as(r) for r in runs]
    valid = [d for d in decoded if d != "not valid base64"]
    if valid:
        texty = sum(d != "non-text bytes" for d in valid)
        add(IndicatorCode.base64_like, f"{len(valid)} base64-like run(s) of at least {cfg.min_base64_chars} "
                                       f"characters; {texty} decode to printable text")
    if n := len(_DECODER.findall(text)):
        add(IndicatorCode.decode_reference, f"{n} reference(s) to a decoding routine or tool")
    if (n := len(_ESCAPE.findall(text))) >= cfg.min_obfuscation_hits:
        add(IndicatorCode.escape_insertion, f"{n} caret or backtick escape(s) inside words")
    if (n := len(_CONCAT.findall(text))) >= cfg.min_obfuscation_hits:
        add(IndicatorCode.string_concatenation, f"{n} string concatenation, join or format-reorder fragment(s)")
    if (n := len(_CHARCODE.findall(text))) >= cfg.min_obfuscation_hits:
        add(IndicatorCode.char_codes, f"{n} character-code construction(s)")
    if n := sum(_odd_case(w) for w in _WORD.findall(text)):
        add(IndicatorCode.unusual_casing, f"{n} word(s) with alternating letter case")
    if full_len >= cfg.long_command_chars:
        add(IndicatorCode.long_command_line, f"text length {full_len} at or above {cfg.long_command_chars}")
    if n := len(_ENVSUB.findall(text)):
        add(IndicatorCode.env_substring, f"{n} environment variable substring or substitution(s)")
    return out
