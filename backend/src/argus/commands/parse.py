"""Launch and captured-text parsing (11A). Raw text is held in memory only while parsing; every string in the
returned models has secrets redacted, control/bidi characters removed and is bounded."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from argus.contracts import NormalizedEvent
from argus.inference.redact import MARK, redact_secrets, strip_control

from . import lex
from .indicators import encoded_command, text_indicators
from .lineage import _Index, base_name
from .model import (
    CapturedText,
    CommandConfig,
    Incomplete,
    Indicator,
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

F = ShellFamily
KNOWN_LIMITS = (8191, 32767)  # cmd.exe command line; CreateProcess command line
_BUILTIN = {
    "cmd": F.cmd, "powershell": F.powershell, "powershell_ise": F.powershell, "pwsh": F.powershell, "wsl": F.wsl,
    **{n: F.posix_shell for n in ("bash", "sh", "dash", "zsh", "fish", "ksh", "mksh", "ash", "csh", "tcsh")},
    "python": F.python, "pythonw": F.python, "py": F.python, "node": F.node, "nodejs": F.node, "perl": F.perl,
    "ruby": F.ruby, "wscript": F.windows_script_host, "cscript": F.windows_script_host, "mshta": F.mshta,
}
_VERSIONED = re.compile(r"([a-z]+?)[\d.]*(?:-preview)?")
_SCRIPT_EXT = r"(?:ps1|psm1|psd1|bat|cmd|vbs|vbe|js|jse|wsf|wsh|hta|py|pyw|sh|bash|zsh|ksh|pl|rb|php|lua)"
_IS_SCRIPT = re.compile(r"(?i)\." + _SCRIPT_EXT + r"$")
_SCRIPT_IN_TEXT = re.compile(r"(?i)(?<![\w:\\/.~$-])(?:[A-Za-z]:)?[\w.\\/~$-]*[\w-]\." + _SCRIPT_EXT + r"(?![\w])")
_URL = re.compile(r"(?i)\b(?:https?|ftps?|file|smb|wss?)://[^\s\"'<>|^`]+")
_WIN_PATH = re.compile(r'^"?(?:[A-Za-z]:|\\\\)|\\|\.(?:exe|com|bat|cmd)"?$', re.IGNORECASE)
_SECURESTRING = re.compile(r"(?i)(convertto-securestring\s+(?:-string\s+)?)(\"[^\"]*\"|'[^']*'|[^\s;|)]+)")
_SECRET_OPT = re.compile(r"(?i)^(?:--?|/)(?:password|passwd|pwd|pass|secret|token|api[_-]?key|apikey|"
                         r"access[_-]?key|client[_-]?secret|private[_-]?key|credentials?)[\w-]*$")
_P_FLAG = {"mysql", "mysqldump", "mysqladmin", "mariadb", "mariadb-dump", "psexec", "psexec64", "paexec", "sshpass"}
_PS_PREFIX = "-/\u2013\u2014\u2015"  # PowerShell accepts en/em/horizontal-bar dashes as parameter prefixes
_PS_VALUE = ("executionpolicy", "windowstyle", "version", "inputformat", "outputformat", "psconsolefile",
             "configurationname", "configurationfile", "workingdirectory", "settingsfile", "custompipename")
_PS_VALUE_ALIAS = {"ep", "ex", "w", "v", "wd", "if", "of", "o"}


@dataclass(frozen=True)
class _Spec:
    inline: str
    value: str = ""
    module: str = ""
    stdin: str = ""
    inline_long: tuple[str, ...] = ()
    value_long: tuple[str, ...] = ()
    nest: bool = False


_SPECS = {
    F.posix_shell: _Spec("c", "oO", stdin="s", value_long=("--rcfile", "--init-file"), nest=True),
    F.python: _Spec("c", "WXQ", module="m"),
    F.node: _Spec("ep", "r", inline_long=("--eval", "--print"),
                  value_long=("--require", "--import", "--loader", "--experimental-loader", "--input-type")),
    F.perl: _Spec("eE", "IMm"),
    F.ruby: _Spec("e", "rIC"),
}


def classify(executable: str | None, cfg: CommandConfig) -> ShellFamily:
    """Family from the executable base name (case-insensitive, `.exe` optional); site mapping first."""
    base = base_name(executable)
    if base is None:
        return F.unknown
    site = {base_name(k): v for k, v in cfg.families.items()}
    if base in site:
        return site[base]
    if base in _BUILTIN:
        return _BUILTIN[base]
    m = _VERSIONED.fullmatch(base)
    return _BUILTIN.get(m.group(1), F.unknown) if m else F.unknown


@dataclass
class _Raw:
    family: ShellFamily
    executable: str | None
    words: list[str]
    kinds: list[TokenKind]
    refs: list[tuple[RefKind, str, str | None]] = field(default_factory=list)
    ops: list[str] = field(default_factory=list)
    indicators: list[Indicator] = field(default_factory=list)
    trunc: list[Truncation] = field(default_factory=list)
    nested: list["_Raw"] = field(default_factory=list)
    cut_tail: bool = False


class _Parser:
    def __init__(self, cfg: CommandConfig):
        self.cfg = cfg
        self.secrets: set[str] = set()

    # --- one command ------------------------------------------------------------------------------------------

    def command(self, text: str | None, argv: list[str] | None, image: str | None, depth: int, *,
                windows: bool | None = None, cut_tail: bool = False) -> _Raw:
        cfg = self.cfg
        spans: list[tuple[int, int]] | None = None
        ops: list[str] = []
        trunc: list[Truncation] = []
        rest_segments: list[list[str]] = []
        if argv is None:
            text = text or ""
            if windows is None:
                first = image or (text.split(None, 1) or [""])[0]
                windows = bool(_WIN_PATH.search(first))
            if windows:
                words, spans, open_quote = lex.split_windows(text)
            else:
                segments, ops, open_quote = lex.posix_segments(text)
                words, rest_segments = (segments[0], segments[1:]) if segments else ([], [])
            if open_quote:
                trunc.append(Truncation.unterminated_quote)
        else:
            words = list(argv)
        if len(words) > cfg.max_tokens:
            words = words[: cfg.max_tokens]
            trunc.append(Truncation.token_bound)
        exe = image or (words[0] if words else None)
        family = classify(exe, cfg)
        kinds = [TokenKind.positional if i else TokenKind.executable for i in range(len(words))]
        raw = _Raw(family, exe, words, kinds, ops=ops, trunc=trunc, cut_tail=cut_tail or bool(trunc))
        joined = text if text is not None else " ".join(words)

        def rest(i: int, skip: int = 0) -> str:
            if spans is not None and text is not None:
                return text[spans[i][0] + skip:].strip()
            return " ".join([words[i][skip:], *words[i + 1:]]).strip()

        nests = self._structure(raw, base_name(exe) or "", rest)
        nests += [("argv", seg) for seg in rest_segments]
        self._secrets(raw, base_name(exe) or "")
        raw.indicators += text_indicators(joined, len(joined), cfg)
        for m in _URL.finditer(joined):
            raw.refs.append((RefKind.url, m.group(0).rstrip(").,;"), None))
        for w, k in zip(words, raw.kinds, strict=True):
            if k in (TokenKind.positional, TokenKind.value) and not _URL.match(w) and _IS_SCRIPT.search(w):
                raw.refs.append((RefKind.script_file, w, None))
        if nests and depth >= cfg.max_nesting:
            raw.trunc.append(Truncation.nesting_bound)
        elif nests:
            self._nest(raw, nests, depth)
        return raw

    def _nest(self, raw: _Raw, nests: list, depth: int) -> None:
        jobs: list[tuple[str | None, list[str] | None, bool | None]] = []
        for kind, payload in nests:
            if kind == "cmd":
                segs, ops, open_quote = lex.cmd_segments(payload)
                jobs += [(s, None, True) for s in segs]
            elif kind == "posix":
                segs, ops, open_quote = lex.posix_segments(payload)
                jobs += [(None, s, False) for s in segs]
            else:
                ops, open_quote = [], False
                jobs.append((None, payload, None))
            raw.ops += ops
            if open_quote:
                raw.trunc.append(Truncation.unterminated_quote)
        for n, (text, argv, windows) in enumerate(jobs):
            child = self.command(text, argv, None, depth + 1, windows=windows,
                                 cut_tail=raw.cut_tail and n == len(jobs) - 1)
            raw.nested.append(child)
            raw.refs += child.refs
            raw.indicators += child.indicators
            raw.trunc += child.trunc

    # --- per-family argument structure -------------------------------------------------------------------------

    def _structure(self, raw: _Raw, base: str, rest) -> list:
        w, k, fam = raw.words, raw.kinds, raw.family
        if fam is F.cmd:
            for i in range(1, len(w)):
                if w[i][:1] == "/" and w[i][1:2].lower() in ("c", "k", "r"):
                    k[i] = TokenKind.option
                    k[i + 1:] = [TokenKind.inline] * (len(w) - i - 1)
                    code = rest(i, 2)
                    raw.refs.append((RefKind.inline_command, _unquote(code), w[i][:2]))
                    return [("cmd", code)]
                k[i] = TokenKind.option if w[i][:1] == "/" else TokenKind.positional
            return []
        if fam is F.powershell:
            return self._powershell(raw, base)
        if fam is F.wsl:
            return self._wsl(raw, rest)
        if fam in _SPECS:
            return self._runtime(raw, _SPECS[fam])
        if fam is F.windows_script_host or fam is F.mshta:
            for i in range(1, len(w)):
                if w[i].startswith("/" if fam is F.mshta else "//"):
                    k[i] = TokenKind.option
                    continue
                low = w[i].lower()
                if low.startswith(("vbscript:", "javascript:", "about:")):
                    k[i] = TokenKind.inline
                    raw.refs.append((RefKind.inline_command, w[i], None))
                elif not _URL.match(w[i]):
                    raw.refs.append((RefKind.script_file, w[i], None))
                break
            return []
        for i in range(1, len(w)):
            if w[i][:1] == "-" or (w[i][:1] == "/" and _WIN_PATH.search(raw.executable or "")):
                k[i] = TokenKind.option
        return []

    def _powershell(self, raw: _Raw, base: str) -> list:
        w, k = raw.words, raw.kinds
        i = 1
        while i < len(w):
            t = w[i]
            if len(t) > 1 and t[0] in _PS_PREFIX:
                name, _, attached = t.lstrip(_PS_PREFIX).partition(":")
                name = name.lower()
                k[i] = TokenKind.option
                if not name:
                    pass
                elif name in ("ec", "ea") or (name and ("encodedcommand".startswith(name) and name[0] == "e"
                                                     or len(name) >= 8 and "encodedarguments".startswith(name))):
                    value = attached or (w[i + 1] if i + 1 < len(w) else "")
                    if not attached and i + 1 < len(w):
                        k[i + 1] = TokenKind.value
                        i += 1
                    raw.refs.append((RefKind.encoded_command, value, t))
                    raw.indicators.append(encoded_command(t, value))
                elif len(name) >= 4 and "configurationname".startswith(name):
                    i += self._value(k, i)
                elif "command".startswith(name):
                    code = " ".join(w[i + 1:])
                    k[i + 1:] = [TokenKind.inline] * (len(w) - i - 1)
                    raw.refs.append((RefKind.stdin, "-", t) if code.strip() == "-" else
                                    (RefKind.inline_command, code, t))
                    raw.ops += lex.code_operators(code)
                    return []
                elif "file".startswith(name):
                    if i + 1 < len(w):
                        k[i + 1] = TokenKind.value
                        raw.refs.append((RefKind.script_file, w[i + 1], t))
                    return []
                elif name in _PS_VALUE_ALIAS or len(name) >= 2 and any(v.startswith(name) for v in _PS_VALUE):
                    i += self._value(k, i)
            else:
                if base.startswith("pwsh") or _IS_SCRIPT.search(t):
                    raw.refs.append((RefKind.script_file, t, None))
                else:
                    code = " ".join(w[i:])
                    k[i:] = [TokenKind.inline] * (len(w) - i)
                    raw.refs.append((RefKind.inline_command, code, None))
                    raw.ops += lex.code_operators(code)
                return []
            i += 1
        return []

    @staticmethod
    def _value(k: list[TokenKind], i: int) -> int:
        if i + 1 < len(k):
            k[i + 1] = TokenKind.value
            return 1
        return 0

    def _wsl(self, raw: _Raw, rest) -> list:
        w, k = raw.words, raw.kinds
        i = 1
        while i < len(w):
            t = w[i].lower()
            if t in ("-e", "--exec", "--") or not t.startswith("-"):
                start = i + 1 if t.startswith("-") else i
                if t.startswith("-"):
                    k[i] = TokenKind.option
                k[start:] = [TokenKind.inline] * (len(w) - start)
                if start >= len(w):
                    return []
                if t in ("-e", "--exec"):  # argv is executed as given, no shell
                    raw.refs.append((RefKind.inline_command, " ".join(w[start:]), w[i]))
                    return [("argv", w[start:])]
                code = rest(start)  # handed to the default Linux shell
                raw.refs.append((RefKind.inline_command, code, w[i] if t == "--" else None))
                return [("posix", code)]
            k[i] = TokenKind.option
            if t in ("-d", "--distribution", "-u", "--user", "--cd", "--shell-type"):
                i += self._value(k, i)
            i += 1
        return []

    def _runtime(self, raw: _Raw, spec: _Spec) -> list:
        w, k = raw.words, raw.kinds
        i, opts = 1, True
        while i < len(w):
            t = w[i]
            if opts and t == "--":
                k[i], opts = TokenKind.option, False
            elif opts and t.startswith("--") and len(t) > 2:
                name, eq, val = t.partition("=")
                k[i] = TokenKind.option
                if name in spec.inline_long:
                    if not eq and i + 1 < len(w):
                        val = w[i + 1]
                        k[i + 1] = TokenKind.inline
                    raw.refs.append((RefKind.inline_command, val, name))
                    return [("posix", val)] if spec.nest else []
                if name in spec.value_long and not eq:
                    i += self._value(k, i)
            elif opts and len(t) > 1 and (t[0] == "-" or t[0] == "+" and spec.nest):
                k[i] = TokenKind.option
                for j, ch in enumerate(t[1:], 1):
                    if ch in spec.stdin:
                        raw.refs.append((RefKind.stdin, "-", t[0] + ch))
                    if ch in spec.inline + spec.module + spec.value:
                        val = t[j + 1:]
                        if not val and i + 1 < len(w):
                            val = w[i + 1]
                            k[i + 1] = TokenKind.inline if ch in spec.inline else TokenKind.value
                            i += 1
                        if ch in spec.inline:
                            raw.refs.append((RefKind.inline_command, val, "-" + ch))
                            return [("posix", val)] if spec.nest else []
                        if ch in spec.module:
                            raw.refs.append((RefKind.module, val, "-" + ch))
                            return []
                        break
            elif t == "-":
                raw.refs.append((RefKind.stdin, "-", None))
                return []
            else:
                raw.refs.append((RefKind.script_file, t, None))
                return []
            i += 1
        return []

    # --- secrets ------------------------------------------------------------------------------------------------

    def _secrets(self, raw: _Raw, base: str) -> None:
        """Argument-position secrets the text patterns cannot see; their values are masked everywhere."""
        w, found = [strip_control(x) for x in raw.words], self.secrets  # invisible characters cannot hide an option
        net_use = base in ("net", "net1") and any(x.lower() == "use" for x in w[1:3])
        for i, t in enumerate(w[1:], 1):
            nxt = w[i + 1] if i + 1 < len(w) else None
            if nxt is not None and _SECRET_OPT.match(t) and not nxt.startswith("-"):
                found.add(nxt)
            if base in _P_FLAG and t.startswith("-p") and not t.startswith("--"):
                found.update(v for v in (t[2:] or nxt,) if v)
            if t in ("-u", "--user") and nxt and ":" in nxt:
                found.add(nxt.split(":", 1)[1])
            elif t.startswith("--user=") and ":" in t:
                found.add(t.split(":", 1)[1])
            if net_use and i > 1 and t.lower() != "use" and not t.startswith(("\\\\", "/")) and t != "*" \
                    and not re.fullmatch(r"[A-Za-z]:", t):
                found.add(t)

    def clean(self, text: str | None) -> str | None:
        if text is None:
            return None
        text = strip_control(text)  # first: control/format characters cannot split a secret or keyword
        for v in sorted((s for s in self.secrets if s), key=len, reverse=True):
            text = text.replace(v, MARK) if len(v) >= 4 else \
                re.sub(r"(?<![\w])" + re.escape(v) + r"(?![\w])", MARK, text)
        text = redact_secrets(_SECURESTRING.sub(r"\1" + MARK, text))
        return text[: self.cfg.max_chars]

    # --- output -------------------------------------------------------------------------------------------------

    def finish(self, raw: _Raw, record_id: str, *, command_line: str | None = None,
               incomplete: tuple[Incomplete, ...] = (), lineage: Lineage | None = None) -> ParsedCommand:
        c = self.clean
        n = len(raw.words)
        tokens = tuple(Token(text=c(t), kind=kd, cut=raw.cut_tail and i == n - 1)
                       for i, (t, kd) in enumerate(zip(raw.words, raw.kinds, strict=True)))
        return ParsedCommand(
            record_id=record_id, family=raw.family, executable=c(raw.executable), command_line=c(command_line),
            tokens=tokens, operators=tuple(raw.ops),
            script_refs=tuple(ScriptRef(kind=kd, value=c(v), via=c(via)) for (kd, v), via in _first(raw.refs).items()),
            indicators=_unique_codes(raw.indicators), truncation=tuple(dict.fromkeys(raw.trunc)),
            incomplete=incomplete, lineage=lineage,
            nested=tuple(self.finish(x, record_id) for x in raw.nested))


def _unquote(s: str) -> str:
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] == '"' else s


def _first(refs: list[tuple[RefKind, str, str | None]]) -> dict[tuple[RefKind, str], str | None]:
    out: dict[tuple[RefKind, str], str | None] = {}
    for kind, value, via in refs:
        out.setdefault((kind, value), via)
    return out


def _unique(items) -> tuple:
    return tuple(dict.fromkeys(items))


def _unique_codes(items: list[Indicator]) -> tuple[Indicator, ...]:
    first: dict = {}
    for i in items:
        first.setdefault(i.code, i)
    return tuple(first.values())


def _bound(text: str | None, cfg: CommandConfig, flagged: bool | None) -> tuple[str | None, list[Truncation]]:
    trunc = [Truncation.source_flag] if flagged else []
    if text is None:
        return None, trunc
    if len(text) in KNOWN_LIMITS or len(text) in cfg.extra_known_limits:
        trunc.append(Truncation.known_limit)
    if len(text) > cfg.max_chars:
        text = text[: cfg.max_chars]
        trunc.append(Truncation.input_bound)
    return text, trunc


def parse_launch(record: LaunchRecord, cfg: CommandConfig, lineage: Lineage | None = None) -> ParsedCommand:
    """One launch record -> ParsedCommand. Lineage comes from `build_lineage` / `parse_records`."""
    text, trunc = _bound(record.command_line, cfg, record.command_line_truncated)
    argv = None if record.argv is None else [a[: cfg.max_chars] for a in record.argv]
    incomplete = []
    if record.command_line is None and record.argv is None:
        incomplete.append(Incomplete.missing_command_line)
    if not record.image and not (record.argv or (record.command_line or "").strip()):
        incomplete.append(Incomplete.missing_executable)
    p = _Parser(cfg)
    raw = p.command(text if argv is None else None, argv, record.image, 0, cut_tail=bool(trunc))
    raw.trunc = trunc + raw.trunc
    raw.cut_tail = raw.cut_tail or bool(trunc)
    return p.finish(raw, record.record_id, command_line=text, incomplete=tuple(incomplete), lineage=lineage)


def parse_capture(record: CapturedText, cfg: CommandConfig, process_ref: str | None = None) -> ParsedCapture:
    """Captured text -> ParsedCapture. It is never tokenized as a launch: it is text that was seen, not a start."""
    full_len = len(record.text or "")
    text, trunc = _bound(record.text, cfg, record.truncated)
    incomplete = []
    if record.text is None:
        incomplete.append(Incomplete.missing_command_line)
    if record.fragment and record.fragment[1] > 1:
        incomplete.append(Incomplete.fragment)
    if process_ref is None:
        incomplete.append(Incomplete.no_process_link)
    refs: list[tuple[RefKind, str]] = []
    indicators: list[Indicator] = []
    if text:
        refs = [(RefKind.url, m.group(0).rstrip(").,;")) for m in _URL.finditer(text)]
        unlinked = _URL.sub(" ", text)
        refs += [(RefKind.script_file, m.group(0)) for m in _SCRIPT_IN_TEXT.finditer(unlinked)]
        indicators = text_indicators(text, full_len, cfg)
    p = _Parser(cfg)
    return ParsedCapture(
        record_id=record.record_id, family=record.family or classify(record.interpreter, cfg),
        capture_kind=p.clean(record.capture_kind) or "", text=p.clean(text), script_path=p.clean(record.script_path),
        fragment=record.fragment, process_ref=process_ref, truncation=tuple(trunc), incomplete=tuple(incomplete),
        script_refs=_unique(ScriptRef(kind=k, value=p.clean(v)) for k, v in refs), indicators=tuple(indicators))


def parse_records(launches: Sequence[LaunchRecord], captures: Sequence[CapturedText], cfg: CommandConfig,
                  ) -> tuple[tuple[ParsedCommand, ...], tuple[ParsedCapture, ...]]:
    """Scoped records -> (launch evidence, captured-text evidence), kept as separate collections. Lineage and
    capture-to-process links are resolved only among `launches`."""
    index = _Index(launches, cfg)
    parsed = tuple(parse_launch(r, cfg, index.lineage(r)) for r in launches)
    linked = []
    for c in captures:
        ref = None
        if c.process_guid or c.pid is not None:
            proc, _, _ = index.process(c.process_guid, c.host, c.pid, c.time)
            ref = proc.record_id if proc else None
        linked.append(parse_capture(c, cfg, ref))
    return parsed, tuple(linked)


def launch_from_event(event: NormalizedEvent) -> LaunchRecord | None:
    """A normalized event's process fields as a launch record (record_id = source_id:event id or locator).
    None when the event has no process or no reference to cite."""
    p, ref = event.process, event.source_event_id or event.raw_locator
    if p is None or ref is None:
        return None
    return LaunchRecord(record_id=f"{event.source_id}:{ref}", host=event.device_ref, image=p.name,
                        command_line=p.command_line, command_line_truncated=p.command_line_truncated, pid=p.pid,
                        ppid=p.parent_pid, parent_image=p.parent_name, start=event.timestamp)
