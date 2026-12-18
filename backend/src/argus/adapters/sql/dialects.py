"""Per-dialect identifier quoting, placeholders, row limits, driver loading and read-only sessions.

Drivers are optional extras (D-005). Each is imported lazily; an absent or broken driver (e.g. pyodbc without
libodbc) disables only its dialect.
"""

import importlib
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Literal

from pydantic import Field, PositiveInt

from argus.contracts import Contract

DialectName = Literal["postgres", "mysql", "mssql"]

# One identifier part: letters, digits, underscore; no quoting characters, spaces or dots.
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class SqlOptions(Contract):
    """Non-secret connection settings from SourceConfig.options. Every bound is explicit (no defaults)."""

    host: str = Field(min_length=1, pattern=r"^[A-Za-z0-9.-]+$")
    port: PositiveInt
    database: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")
    user: str = Field(min_length=1)
    connect_timeout_seconds: PositiveInt = Field(le=300)
    statement_timeout_seconds: PositiveInt = Field(le=3600)
    # postgres only; unset: verify-full. Anything weaker than verify-ca needs the plaintext exception.
    sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] | None = None
    ca_file: str | None = None  # CA bundle for postgres/mysql server certificates; default settings.ca_bundle
    odbc_driver: str | None = Field(default=None, pattern=r"^[A-Za-z0-9 ._-]+$")  # mssql only
    encrypt: bool = True  # mssql only


VERIFIED_SSLMODES = frozenset({"verify-ca", "verify-full"})


class TlsRequired(ValueError):
    """Connection settings would not verify the server over TLS and the host has no plaintext exception."""


def ident(name: str) -> str:
    if not IDENT.match(name):
        raise ValueError("identifier must match [A-Za-z_][A-Za-z0-9_]* (max 63 chars)")
    return name


@dataclass(frozen=True)
class Dialect:
    name: str
    driver: str  # importable module name
    open_quote: str
    close_quote: str
    placeholder: str  # DB-API paramstyle marker for positional parameters
    fetch_first: bool  # True: OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY; False: LIMIT ?
    begin: str | None  # statement opening each read-only unit of work, if the driver needs one
    _connect: Callable[[ModuleType, SqlOptions, str, str | None, bool], Any]

    def quote(self, dotted: str) -> str:
        """Quote a validated identifier; "schema.view" is quoted per part."""
        return ".".join(f"{self.open_quote}{ident(p)}{self.close_quote}" for p in dotted.split("."))

    def limit(self) -> str:
        return (
            f" OFFSET 0 ROWS FETCH NEXT {self.placeholder} ROWS ONLY"
            if self.fetch_first
            else f" LIMIT {self.placeholder}"
        )

    def load_driver(self) -> ModuleType | str:
        """The driver module, or a reason it is unusable."""
        try:
            return importlib.import_module(self.driver)
        except (ImportError, OSError) as e:
            return f"{self.name} driver {self.driver} unavailable: {type(e).__name__}: {e}"

    def connect(self, driver: ModuleType, opts: SqlOptions, password: str, *, ca_file: str | None = None,
                plaintext_ok: bool = False) -> Any:
        """A connection whose transactions are read-only and whose statements time out. TLS with server
        verification (CA `ca_file`, else the driver default) unless `plaintext_ok` (host in
        egress_http_allowlist); otherwise TlsRequired."""
        return self._connect(driver, opts, password, ca_file, plaintext_ok)


def _postgres(psycopg: ModuleType, o: SqlOptions, password: str, ca_file: str | None, plaintext_ok: bool) -> Any:
    ms = o.statement_timeout_seconds * 1000
    sslmode = o.sslmode or ("prefer" if plaintext_ok else "verify-full")
    if sslmode not in VERIFIED_SSLMODES and not plaintext_ok:
        raise TlsRequired("sslmode must be verify-full or verify-ca for a host without a plaintext exception")
    tls = {"sslrootcert": ca_file} if ca_file and sslmode in VERIFIED_SSLMODES else {}
    conn = psycopg.connect(
        host=o.host,
        port=o.port,
        dbname=o.database,
        user=o.user,
        password=password,
        connect_timeout=o.connect_timeout_seconds,
        sslmode=sslmode,
        **tls,
        options=f"-c default_transaction_read_only=on -c statement_timeout={ms} -c TimeZone=UTC",
        autocommit=False,
    )
    conn.read_only = True  # every transaction begins READ ONLY
    return conn


def _mysql(pymysql: ModuleType, o: SqlOptions, password: str, ca_file: str | None, plaintext_ok: bool) -> Any:
    # A context, not pymysql's ssl dict: with no "ca" key the dict form silently skips verification.
    tls = {} if plaintext_ok else {"ssl": ssl.create_default_context(cafile=ca_file)}
    conn = pymysql.connect(
        host=o.host,
        port=o.port,
        database=o.database,
        user=o.user,
        password=password,
        connect_timeout=o.connect_timeout_seconds,
        read_timeout=o.statement_timeout_seconds,
        autocommit=False,
        **tls,
    )
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        cur.execute(f"SET SESSION max_execution_time = {o.statement_timeout_seconds * 1000}")
        cur.execute("SET SESSION time_zone = '+00:00'")
    return conn


def _odbc_value(v: str) -> str:
    return "{" + v.replace("}", "}}") + "}"


def _mssql(pyodbc: ModuleType, o: SqlOptions, password: str, ca_file: str | None, plaintext_ok: bool) -> Any:
    if not (o.encrypt or plaintext_ok):
        raise TlsRequired("encrypt must be true for a host without a plaintext exception")
    if not o.odbc_driver:
        raise ValueError("mssql needs options.odbc_driver (installed ODBC driver name)")
    conn_str = ";".join(
        [
            f"DRIVER={_odbc_value(o.odbc_driver)}",
            f"SERVER={o.host},{o.port}",
            f"DATABASE={_odbc_value(o.database)}",
            f"UID={_odbc_value(o.user)}",
            f"PWD={_odbc_value(password)}",
            "ApplicationIntent=ReadOnly",
            f"Encrypt={'yes' if o.encrypt else 'no'}",
        ]
    )
    # ApplicationIntent only routes to a readable replica; the login itself must be db_datareader only.
    conn = pyodbc.connect(conn_str, timeout=o.connect_timeout_seconds, autocommit=False, readonly=True)
    conn.timeout = o.statement_timeout_seconds
    return conn


DIALECTS: dict[str, Dialect] = {
    "postgres": Dialect("postgres", "psycopg", '"', '"', "%s", False, None, _postgres),
    "mysql": Dialect("mysql", "pymysql", "`", "`", "%s", False, "START TRANSACTION READ ONLY", _mysql),
    "mssql": Dialect("mssql", "pyodbc", "[", "]", "?", True, None, _mssql),
}


def dialect_availability() -> dict[str, str | None]:
    """Per dialect: None when its driver imports, else the reason. An absent driver disables its dialect only."""
    return {n: (r if isinstance(r := d.load_driver(), str) else None) for n, d in DIALECTS.items()}


def probe() -> tuple[bool, str | None, frozenset[str]]:
    """Registry availability probe: usable when any dialect's driver imports; broken dialects drop their
    `source.sql.<dialect>` capability."""
    broken = {n: r for n, r in dialect_availability().items() if r}
    reason = "; ".join(broken[n] for n in sorted(broken)) or None
    return len(broken) < len(DIALECTS), reason, frozenset(f"source.sql.{n}" for n in broken)
