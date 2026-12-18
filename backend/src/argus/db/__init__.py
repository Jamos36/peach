"""SQLite durable state: numbered SQL migrations, connections, audit and retention.

Usage: `db = Database(settings.database_path); db.migrate()`, then `with db.transaction() as conn: ...`
(commits on success, rolls back on error). One connection per unit of work; safe across threads and processes
(WAL mode).
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path

from . import migrations
from .sources import SourceConfig, get_source, list_sources, save_source

__all__ = [
    "Database",
    "SchemaTooNew",
    "SourceConfig",
    "audit",
    "get_source",
    "list_sources",
    "now_utc",
    "purge_expired",
    "retention_expiry",
    "save_source",
    "ts",
]

# Tables whose rows carry `expires_at` and are deleted once expired (analytics rows take the checkpoints expiry).
# analytics_runs is kept: it holds only per-job status metadata, so an expired job reports "expired", not "not_run".
EXPIRING_TABLES = ("sessions", "checkpoints", "findings", "retained_evidence", "exports", "report_versions",
                   "login_throttle",
                   "analytics_deviations", "analytics_changes", "analytics_context", "alerts",
                   "aigov_explanations", "aigov_exceptions")


def now_utc() -> datetime:
    return datetime.now(UTC)


def ts(dt: datetime) -> str:
    """Canonical stored timestamp: fixed-width UTC ISO-8601, so text order equals time order."""
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _migrations() -> list[tuple[int, str]]:
    scripts = sorted(p for p in files(migrations).iterdir() if p.name.endswith(".sql"))
    found = [(int(p.name.split("_", 1)[0]), p.read_text(encoding="utf-8")) for p in scripts]
    if [v for v, _ in found] != list(range(1, len(found) + 1)):
        raise RuntimeError("migration numbers must be contiguous from 0001")
    return found


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        # Each connection serves one request/transaction but FastAPI may run sync dependencies and the
        # endpoint on different threadpool threads.
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def migrate(self) -> int:
        """Apply pending migrations in order, each atomically. Returns the schema version."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version "
                         "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
            conn.commit()
            migrations = _migrations()
            shipped = max((v for v, _ in migrations), default=0)
            applied = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] or 0
            if applied > shipped:
                # Forward-only migrations: an older image must never run on a newer datastore (restore the
                # pre-upgrade backup instead; docs/ops/upgrade_rollback.md).
                raise SchemaTooNew(applied, shipped)
            for version, sql in migrations:
                if conn.execute("SELECT 1 FROM schema_version WHERE version = ?", (version,)).fetchone():
                    continue
                try:
                    conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nINSERT INTO schema_version VALUES "
                                       f"({version}, '{ts(now_utc())}');\nCOMMIT;")
                except sqlite3.OperationalError:
                    conn.rollback()
                    # Another process applied it concurrently; anything else is a real failure.
                    if not conn.execute("SELECT 1 FROM schema_version WHERE version = ?", (version,)).fetchone():
                        raise
            return conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]


class SchemaTooNew(RuntimeError):
    def __init__(self, applied: int, shipped: int) -> None:
        super().__init__(f"database schema {applied} is newer than this build's {shipped}; restore a compatible "
                         "backup or start the matching image")
        self.applied, self.shipped = applied, shipped


def audit(conn: sqlite3.Connection, actor: str, action: str, object_type: str | None, object_id: str | None,
          outcome: str, now: datetime | None = None) -> None:
    """Append one audit record. Metadata only: never pass payloads, query text, evidence or credentials.

    Uses the caller's connection (a second writer would wait on the caller's lock). On refusal paths call
    `conn.commit()` before raising so the record survives the request rollback.
    """
    conn.execute("INSERT INTO audit (at, actor, action, object_type, object_id, outcome) VALUES (?, ?, ?, ?, ?, ?)",
                 (ts(now or now_utc()), actor, action, object_type, object_id, outcome))


def retention_expiry(conn: sqlite3.Connection, object_type: str, now: datetime | None = None) -> str | None:
    """Expiry timestamp for a new row under the site retention policy, or None when the site set none."""
    row = conn.execute("SELECT days FROM retention_policies WHERE object_type = ?", (object_type,)).fetchone()
    return ts((now or now_utc()) + timedelta(days=row[0])) if row else None


def purge_expired(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    """Delete expired rows. Returns deleted counts per table. The worker calls this periodically (01D)."""
    cutoff = ts(now or now_utc())
    return {t: conn.execute(f"DELETE FROM {t} WHERE expires_at IS NOT NULL AND expires_at <= ?",
                            (cutoff,)).rowcount for t in EXPIRING_TABLES}
