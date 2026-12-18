"""Source configuration records: read-only attestation and a secret *reference* (mounted file name) only."""

import re
import sqlite3
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import Field, field_validator

from argus.contracts import Contract

_SECRET_NAME = r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$"  # same rule as Settings.read_secret
_WRITE_SCOPE = re.compile(r"\*|write|delet|admin|manage|modif|creat|updat|insert|drop|(?<![a-z])(all|full)(?![a-z])")
_SECRET_KEY = re.compile(r"pass|secret|token|credential|api_?key|private|auth|cookie")


_URL_USERINFO = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*@", re.IGNORECASE)
_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# Display-only (rendered as text, never fetched): consoles often address a record by query, e.g. ?q={raw_locator}.
_QUERY_ALLOWED = frozenset({"link_template"})


def _query_secret(key: str, url: str) -> bool:
    """True when a URL-valued option has a query that could carry a credential (query strings end up in proxy
    and server logs). Only link templates may have one, and then without secret-looking parameter names."""
    query = urlsplit(url).query
    if not query:
        return False
    if key not in _QUERY_ALLOWED:
        return True
    return any(_SECRET_KEY.search(name.lower()) for name, _ in parse_qsl(query, keep_blank_values=True))


class SourceConfig(Contract):
    """Non-secret source settings. Credentials come from `Settings.read_secret(secret_ref)` at use time."""

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    kind: str = Field(min_length=1)
    name: str = Field(min_length=1)
    read_only: Literal[True]
    secret_ref: str | None = Field(default=None, pattern=_SECRET_NAME)
    scopes: tuple[str, ...] = ()
    options: dict[str, str | int | float | bool] = Field(default_factory=dict)

    @field_validator("scopes")
    @classmethod
    def _read_scopes_only(cls, scopes: tuple[str, ...]) -> tuple[str, ...]:
        if any(_WRITE_SCOPE.search(s.lower()) for s in scopes):
            raise ValueError("source credentials must be read-only; write or administrative scope declared")
        return scopes

    @field_validator("options")
    @classmethod
    def _no_inline_secrets(cls, options: dict) -> dict:
        if any(_SECRET_KEY.search(k.lower()) for k in options):
            raise ValueError("credentials must be given as secret_ref, not inline options")
        if any(isinstance(v, str) and _URL_USERINFO.search(v) for v in options.values()):
            raise ValueError("credentials must be given as secret_ref, not embedded in a URL")
        if any(isinstance(v, str) and _URL.match(v) and _query_secret(k, v) for k, v in options.items()):
            raise ValueError("URL options take no query string (credentials belong in secret_ref)")
        return options


def save_source(conn: sqlite3.Connection, cfg: SourceConfig, now: datetime | None = None) -> None:
    from argus.db import now_utc, ts

    conn.execute("INSERT INTO sources (id, kind, config_json, secret_ref, read_only, updated_at) "
                 "VALUES (?, ?, ?, ?, 1, ?) ON CONFLICT (id) DO UPDATE SET kind = excluded.kind, "
                 "config_json = excluded.config_json, secret_ref = excluded.secret_ref, "
                 "updated_at = excluded.updated_at",
                 (cfg.id, cfg.kind, cfg.model_dump_json(), cfg.secret_ref, ts(now or now_utc())))


def get_source(conn: sqlite3.Connection, source_id: str) -> SourceConfig | None:
    row = conn.execute("SELECT config_json FROM sources WHERE id = ?", (source_id,)).fetchone()
    return SourceConfig.model_validate_json(row[0]) if row else None


def list_sources(conn: sqlite3.Connection) -> list[SourceConfig]:
    return [SourceConfig.model_validate_json(r[0]) for r in conn.execute("SELECT config_json FROM sources ORDER BY id")]
