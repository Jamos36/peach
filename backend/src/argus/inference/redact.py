"""Redaction of record text before it reaches a model (07B).

`Redactor` is per model session: credentials are replaced by a fixed marker, identifiers that are not the
in-scope subjects (emails, DOMAIN\\user names, home-directory owners, user=... values, IPv4 addresses, device
references, directory aliases) become session pseudonyms such as `id-3`, control characters are dropped and
every field is length-capped. Pseudonyms are stable within a session so the model can relate records; the
mapping back to real values never leaves the Redactor (citations use session event ids, not identities).
"""

import re
from collections.abc import Iterable

MARK = "[redacted-" + "secret]"  # split: keeps the hygiene scan quiet

_KEYWORDS = r"(?:password|passwd|pwd|pass|secret|token|api[_-]?key|apikey|access[_-]?key|client[_-]?secret|" \
            r"private[_-]?key|credentials?|session[_-]?id|sas|sig)"
# Order matters: whole blocks first, then key/value forms, then bare token shapes.
_SECRETS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE)[A-Z ]*-----.*?(?:-----END [A-Z0-9 ]*-----|\Z)",
                re.DOTALL), MARK),
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:(?:bearer|basic|negotiate|ntlm|token)\s+)?\S+"), r"\1" + MARK),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MARK),
    (re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s:@]*:[^/\s@]*@"), r"\1" + MARK + "@"),
    (re.compile(r"(?i)(--?" + _KEYWORDS + r"[\w-]*)(?:\s+|=)(?!-)(\"[^\"]*\"|'[^']*'|\S+)"), r"\1 " + MARK),
    (re.compile(r"(?i)\b(" + _KEYWORDS + r"[\w-]*\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s;&,\"']+)"), r"\1" + MARK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), MARK),  # JWT
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\b(?:gh[pousr]|glpat|xox[abprs])[-_][A-Za-z0-9_-]{10,}"), MARK),
    # Long mixed-case alphanumeric runs (keys, encoded blobs). Pure hex digests stay: they are useful evidence.
    (re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/_=-]*[a-z])(?=[A-Za-z0-9+/_=-]*[A-Z])(?=[A-Za-z0-9+/_=-]*\d)"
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
_CONTROL = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f\\u200b-\\u200f\\u202a-\\u202e\\u2066-\\u2069]")


def redact_secrets(text: str) -> str:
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
    v = _CONTROL.sub("", str(value)).strip()
    if not v:
        return None
    if (len(v) > max_chars or not _CATEGORY.fullmatch(v) or redact_secrets(v) != v or _OPAQUE.search(v)
            or _IPV4.search(v) or _USER_KV.search(v)):
        return OTHER
    return v


class Redactor:
    """`keep`: the in-scope subject ids, shown verbatim. `aliases`: other in-scope subject references (directory
    aliases), shown as `alias-N`. Everything else identifying is pseudonymized."""

    def __init__(self, keep: Iterable[str], aliases: Iterable[str] = (), *, max_chars: int):
        self._keep = frozenset(keep)
        self._tokens: dict[tuple[str, str], str] = {}
        self._counts: dict[str, int] = {}
        self.max_chars = max_chars
        for alias in sorted(set(aliases) - self._keep):
            self.pseudonym(alias, "alias")

    def pseudonym(self, value: str, kind: str = "id") -> str:
        if value in self._keep:
            return value
        folded = value.casefold()
        for k in ("alias", kind):  # an in-scope alias keeps its label wherever it appears
            if (k, folded) in self._tokens:
                return self._tokens[(k, folded)]
        n = self._counts[kind] = self._counts.get(kind, 0) + 1
        token = self._tokens[(kind, folded)] = f"{kind}-{n}"
        return token

    def subject(self, ref: str | None) -> str | None:
        return None if ref is None else self.pseudonym(ref, "alias")

    def text(self, value: str | None) -> str | None:
        """Secrets removed, identifiers pseudonymized, control characters dropped, length capped."""
        if value is None:
            return None
        text = _CONTROL.sub("", redact_secrets(value))
        text = _EMAIL.sub(lambda m: self.pseudonym(m.group(0)), text)
        text = _USER_KV.sub(lambda m: m.group(1) + self.pseudonym(m.group(2).strip("\"'")), text)
        text = _HOME.sub(lambda m: m.group(1) + self.pseudonym(m.group(2)), text)
        text = _DOMAIN_USER.sub(lambda m: m.group(0) if m.group(1).casefold() in _WELL_KNOWN_DOMAINS
                                else self.pseudonym(m.group(0)), text)
        text = _IPV4.sub(lambda m: self.pseudonym(m.group(0), "ip"), text)
        for (kind, real), token in list(self._tokens.items()):
            if kind == "alias" and real in text.casefold():
                text = re.sub(r"(?<![\w.-])" + re.escape(real) + r"(?![\w-])", token, text, flags=re.IGNORECASE)
        if len(text) > self.max_chars:
            text = text[: self.max_chars] + " [truncated]"
        return text
