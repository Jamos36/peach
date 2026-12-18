"""Input records, configuration and immutable outputs for command parsing (11A)."""

from datetime import timedelta
from enum import StrEnum
from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveInt, field_validator

from argus.contracts import Contract, UtcDatetime


class ShellFamily(StrEnum):
    cmd = "cmd"
    powershell = "powershell"
    wsl = "wsl"
    posix_shell = "posix_shell"  # bash, sh, dash, zsh, fish, ksh, ...
    python = "python"
    node = "node"
    perl = "perl"
    ruby = "ruby"
    windows_script_host = "windows_script_host"  # wscript, cscript
    mshta = "mshta"
    unknown = "unknown"


class EvidenceKind(StrEnum):
    launch = "launch"  # a process creation record: what was started, with which arguments
    captured_text = "captured_text"  # script block / history / captured content: what text was seen


class TokenKind(StrEnum):
    executable = "executable"
    option = "option"
    value = "value"  # the value of the preceding option
    positional = "positional"
    inline = "inline"  # argument text that is itself code (after -c, /c, -Command, -e ...)


class RefKind(StrEnum):
    script_file = "script_file"
    inline_command = "inline_command"
    encoded_command = "encoded_command"
    module = "module"
    url = "url"
    stdin = "stdin"


class Truncation(StrEnum):
    source_flag = "source_flag"  # the source said the text is truncated
    known_limit = "known_limit"  # length equals a known platform/source limit
    input_bound = "input_bound"  # cut at max_chars here
    token_bound = "token_bound"  # more than max_tokens arguments
    unterminated_quote = "unterminated_quote"  # text ends inside a quote
    nesting_bound = "nesting_bound"  # inline command not parsed further (max_nesting)


class Incomplete(StrEnum):
    missing_command_line = "missing_command_line"
    missing_executable = "missing_executable"
    missing_parent = "missing_parent"  # a parent is referenced but is not among the scoped records
    no_parent_reference = "no_parent_reference"
    parent_unresolvable = "parent_unresolvable"  # parent pid without host or start times to bound the match
    ambiguous_parent = "ambiguous_parent"
    parent_name_mismatch = "parent_name_mismatch"  # linked parent's image differs from the child's parent name
    depth_bound = "depth_bound"
    cycle = "cycle"
    fragment = "fragment"  # captured text is one part of several (e.g. script block 2 of 3)
    no_process_link = "no_process_link"  # captured text not linked to a scoped launch record


class IndicatorCode(StrEnum):
    encoded_command = "encoded_command"
    base64_like = "base64_like"
    decode_reference = "decode_reference"
    escape_insertion = "escape_insertion"
    string_concatenation = "string_concatenation"
    char_codes = "char_codes"
    unusual_casing = "unusual_casing"
    long_command_line = "long_command_line"
    env_substring = "env_substring"


class CommandConfig(Contract):
    """Site configuration (P-007: bounds and thresholds have no production defaults).

    `families` adds or overrides executable base name -> family (case-insensitive, `.exe` optional).
    `extra_known_limits` adds source-specific command-line length limits to the platform ones (8191, 32767).
    """

    max_chars: PositiveInt  # per record text
    max_tokens: PositiveInt  # per command
    max_nesting: NonNegativeInt  # inline commands parsed inside inline commands
    max_lineage_depth: PositiveInt
    max_parent_age: timedelta = Field(gt=timedelta(0))  # bound for (host, pid, start) parent matches
    long_command_chars: PositiveInt
    min_base64_chars: int = Field(ge=16)
    min_obfuscation_hits: PositiveInt  # escape insertions / concatenations / char codes before flagging
    extra_known_limits: tuple[PositiveInt, ...] = ()
    families: dict[str, ShellFamily] = Field(default_factory=dict)

    @field_validator("families")
    @classmethod
    def _names(cls, v: dict[str, ShellFamily]) -> dict[str, ShellFamily]:
        if any(not k.strip() for k in v):
            raise ValueError("empty executable name in families")
        return v


class LaunchRecord(Contract):
    """One process creation record (Sysmon 1, Security 4688, EDR process start, auditd execve ...)."""

    record_id: str  # unique among the records parsed together (an event reference)
    host: str | None = None
    image: str | None = None
    command_line: str | None = None
    argv: tuple[str, ...] | None = None  # when the source gives the argument vector itself
    command_line_truncated: bool | None = None
    pid: int | None = None
    ppid: int | None = None
    process_guid: str | None = None
    parent_guid: str | None = None
    parent_image: str | None = None
    start: UtcDatetime | None = None


class CapturedText(Contract):
    """Captured script or command text (PowerShell 4104 script block, shell history, captured content)."""

    record_id: str
    capture_kind: str  # source mapping label, e.g. "script_block", "shell_history"
    text: str | None
    family: ShellFamily | None = None
    interpreter: str | None = None  # executable name/path, used when family is not given
    script_path: str | None = None
    fragment: tuple[PositiveInt, PositiveInt] | None = None  # (part, total)
    truncated: bool | None = None
    host: str | None = None
    pid: int | None = None
    process_guid: str | None = None
    time: UtcDatetime | None = None


class Token(Contract):
    text: str
    kind: TokenKind
    cut: bool = False  # this argument may be incomplete (record truncated or bounded here)


class ScriptRef(Contract):
    kind: RefKind
    value: str
    via: str | None = None  # the option that introduced it (-File, /c, -EncodedCommand, -m ...)


class Indicator(Contract):
    """A possible-obfuscation flag. A reason for review, never a verdict."""

    code: IndicatorCode
    reason: str


class Lineage(Contract):
    ancestors: tuple[str, ...]  # record ids, nearest parent first
    links: tuple[Literal["guid", "pid_time"], ...]  # how each ancestor was matched
    incomplete: tuple[Incomplete, ...] = ()


class _Parsed(Contract):
    record_id: str
    family: ShellFamily
    script_refs: tuple[ScriptRef, ...] = ()
    indicators: tuple[Indicator, ...] = ()
    truncation: tuple[Truncation, ...] = ()
    incomplete: tuple[Incomplete, ...] = ()

    @property
    def truncated(self) -> bool:
        return bool(self.truncation)


class ParsedCommand(_Parsed):
    """Launch evidence. Every text field is redacted, bounded, inert plain text."""

    evidence_kind: Literal[EvidenceKind.launch] = EvidenceKind.launch
    executable: str | None = None
    command_line: str | None = None
    tokens: tuple[Token, ...] = ()
    operators: tuple[str, ...] = ()  # pipes, separators and redirections seen outside quotes
    nested: tuple["ParsedCommand", ...] = ()  # inline commands parsed as commands (cmd /c, bash -c, wsl -e)
    lineage: Lineage | None = None


class ParsedCapture(_Parsed):
    """Captured-text evidence. Every text field is redacted, bounded, inert plain text."""

    evidence_kind: Literal[EvidenceKind.captured_text] = EvidenceKind.captured_text
    capture_kind: str
    text: str | None = None
    script_path: str | None = None
    fragment: tuple[int, int] | None = None
    process_ref: str | None = None  # record_id of the linked launch record
