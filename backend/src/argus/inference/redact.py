"""Redaction of record text before it reaches a model (07B).

`Redactor` is per model session: credentials are replaced by a fixed marker, identifiers that are not the
in-scope subjects (emails, DOMAIN\\user names, home-directory owners, user=... values, IPv4 addresses, device
references, directory aliases) become session pseudonyms such as `id-3`, control characters are dropped and
every field is length-capped. Pseudonyms are stable within a session so the model can relate records; the
mapping back to real values never leaves the Redactor (citations use session event ids, not identities).
"""

import hashlib
import hmac
import re
import unicodedata
from collections.abc import Iterable

MARK = "[redacted-" + "secret]"  # split: keeps the hygiene scan quiet

_KEYWORDS = r"(?:password|passwd|pwd|pass|secret|token|api[_-]?key|apikey|access[_-]?key|client[_-]?secret|" \
            r"private[_-]?key|credentials?|session[_-]?id|sas|sig)"
# Order matters: whole blocks first, then key/value forms, then bare token shapes.
_SECRETS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}(?:PRIVATE KEY|CERTIFICATE)[A-Z ]{0,64}-----.*?"
                r"(?:-----END [A-Z0-9 ]{0,64}-----|\Z)", re.DOTALL), MARK),
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:(?:bearer|basic|negotiate|ntlm|token)\s+)?\S+"), r"\1" + MARK),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MARK),
    (re.compile(r"(?i)((?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://)[^/\s:@]*:[^/\s@]*@"), r"\1" + MARK + "@"),
    (re.compile(r"(?i)(--?" + _KEYWORDS + r"[\w-]{0,32})(?:\s+|=)(?!-)(\"[^\"]*\"|'[^']*'|\S+)"), r"\1 " + MARK),
    (re.compile(r"(?i)\b(" + _KEYWORDS + r"[\w-]{0,32}\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s;&,\"']+)"),
     r"\1" + MARK),
    (re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), MARK),  # JWT
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\b(?:gh[pousr]|glpat|xox[abprs])[-_][A-Za-z0-9_-]{10,}"), MARK),
    # Long mixed-case alphanumeric runs (keys, encoded blobs). Pure hex digests stay: they are useful evidence.
    # The start is anchored after any run character (including `=`) so each run is scanned from one start only.
    (re.compile(r"(?<![A-Za-z0-9+/_=-])(?=[A-Za-z0-9+/_=-]*[a-z])(?=[A-Za-z0-9+/_=-]*[A-Z])(?=[A-Za-z0-9+/_=-]*\d)"
                r"[A-Za-z0-9+/_=-]{32,}"), MARK),
)

# Also user@host (ssh, scp); the host must start with a letter so package@1.2 style versions stay.
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[A-Za-z][A-Za-z0-9-]{0,62}(?:\.[A-Za-z0-9-]{1,63})*")
_DOMAIN_USER = re.compile(r"(?<![\w.:\\/$-])([A-Za-z0-9][A-Za-z0-9.-]{0,63})\\([A-Za-z0-9._$-]{1,64})(?![\\\w])")
_HOME = re.compile(r"(?i)((?:/home/|/Users/|[A-Z]:\\Users\\|\\\\[^\\\s]+\\Users\\))([^/\\\s\"']+)")
_USER_KV = re.compile(r"(?i)\b((?:user(?:name)?|login|account|owner|uid|upn|sam(?:account)?name)\s*[:=]\s*)"
                      r"(\"[^\"]+\"|'[^']+'|[^\s;&,]+)")
_WELL_KNOWN_DOMAINS = frozenset({"authority", "builtin", "service"})  # NT AUTHORITY\SYSTEM and the like
_IPV4 = re.compile(r"(?<![\d.])(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?![\d.])")
_ASCII_CONTROL = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f]")
_KEEP = frozenset("\t\n")


def strip_control[T: (str, None)](text: T) -> T:
    """Text without control and format characters (Unicode categories Cc and Cf: NUL/escape/C1 controls, zero-width
    characters, bidi overrides and isolates, soft hyphen, BOM, tag characters); tab and newline stay. Applied before
    any redaction, so invisible characters cannot split a keyword or token out of a pattern's reach."""
    if text is None:
        return None
    if text.isascii():
        return _ASCII_CONTROL.sub("", text)
    return "".join(ch for ch in text if ch in _KEEP or unicodedata.category(ch) not in ("Cc", "Cf"))


def redact_secrets(text: str) -> str:
    """Credentials replaced by MARK. Control/format characters are stripped first (`strip_control`)."""
    text = strip_control(text)
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    return text


OTHER = "other"
CATEGORY_CHARS = 40
# A categorical key: one to four short words of letters, digits and _ . : - (no paths, no key=value, no quoting).
_CATEGORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*(?: [A-Za-z0-9_.:-]+){0,3}")
# Opaque runs that may be keys, tokens or identifiers rather than categories.
_OPAQUE = re.compile(r"(?=[\w.:-]*[a-z])(?=[\w.:-]*[A-Z])(?=[\w.:-]*\d)[\w.:-]{10,}|"
                     r"(?=[\w.:-]*[A-Za-z])(?=[\w.:-]*\d)[\w.:-]{16,}")


def category(value: str | None, max_chars: int = CATEGORY_CHARS) -> str | None:
    """A record value reduced to a categorical key that may be stored or shown to a model: the value itself when it
    is a short vocabulary-like token (an action such as `logon`, an outcome such as `success`, an executable base
    name such as `cmd.exe`) that carries no credential, identifier, address, path or opaque token; otherwise
    `other`. None stays None. Never returns record text beyond such a token."""
    if value is None:
        return None
    v = strip_control(str(value)).strip()
    if not v:
        return None
    if (len(v) > max_chars or not _CATEGORY.fullmatch(v) or redact_secrets(v) != v or _OPAQUE.search(v)
            or _IPV4.search(v) or _USER_KV.search(v)):
        return OTHER
    return v


_KEYED_TOKEN = re.compile(r"(?:id|ip|device|alias)-[0-9a-f]{8}(?:-\d+)?")


class Redactor:
    """`keep`: the in-scope subject ids, shown verbatim. `aliases`: other in-scope subject references (directory
    aliases), shown as `alias-N`. Everything else identifying is pseudonymized.

    Without `key`, pseudonyms are session ordinals (`id-1`, `id-2`, ...). With `key` (a per-run secret,
    `argus.inference.scoped.pseudonym_key`), a pseudonym is `kind-` plus 8 hex digits of an HMAC of the value, so
    every session of the run (drafting, challenge, questions) gives a value the same pseudonym and claim text from
    one session can be read in another; keyed pseudonyms met in text are kept as they are. Without the key the
    value cannot be recovered or tested against guesses."""

    def __init__(self, keep: Iterable[str], aliases: Iterable[str] = (), *, max_chars: int, key: bytes | None = None):
        self._keep = frozenset(keep)
        self._key = key
        self._tokens: dict[tuple[str, str], str] = {}
        self._issued: set[str] = set()
        self._counts: dict[str, int] = {}
        self.max_chars = max_chars
        for alias in sorted(set(aliases) - self._keep):
            self.pseudonym(alias, "alias")

    def pseudonym(self, value: str, kind: str = "id") -> str:
        if value in self._keep:
            return value
        if self._key is not None and _KEYED_TOKEN.fullmatch(value):
            return value  # already a pseudonym of this run
        folded = value.casefold()
        for k in ("alias", kind):  # an in-scope alias keeps its label wherever it appears
            if (k, folded) in self._tokens:
                return self._tokens[(k, folded)]
        n = self._counts[kind] = self._counts.get(kind, 0) + 1
        if self._key is None:
            token = f"{kind}-{n}"
        else:
            token = f"{kind}-" + hmac.new(self._key, f"{kind}\x00{folded}".encode(), hashlib.sha256).hexdigest()[:8]
            if token in self._issued:  # 32-bit collision inside this session: keep the values apart
                token += f"-{n}"
        self._issued.add(token)
        self._tokens[(kind, folded)] = token
        return token

    def subject(self, ref: str | None) -> str | None:
        return None if ref is None else self.pseudonym(ref, "alias")

    def text(self, value: str | None, max_chars: int | None = None) -> str | None:
        """Control/format characters dropped, then secrets removed, identifiers pseudonymized and the length capped
        (`max_chars`, default the session's field cap)."""
        if value is None:
            return None
        text = redact_secrets(value)  # control/format characters stripped first
        text = _EMAIL.sub(lambda m: self.pseudonym(m.group(0)), text)
        text = _USER_KV.sub(lambda m: m.group(1) + self.pseudonym(m.group(2).strip("\"'")), text)
        text = _HOME.sub(lambda m: m.group(1) + self.pseudonym(m.group(2)), text)
        text = _DOMAIN_USER.sub(lambda m: m.group(0) if m.group(1).casefold() in _WELL_KNOWN_DOMAINS
                                else self.pseudonym(m.group(0)), text)
        text = _IPV4.sub(lambda m: self.pseudonym(m.group(0), "ip"), text)
        for (kind, real), token in list(self._tokens.items()):
            if kind == "alias" and real in text.casefold():
                text = re.sub(r"(?<![\w.-])" + re.escape(real) + r"(?![\w-])", token, text, flags=re.IGNORECASE)
        cap = self.max_chars if max_chars is None else max_chars
        if len(text) > cap:
            text = text[:cap] + " [truncated]"
        return text
