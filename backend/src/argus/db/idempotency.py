"""Idempotent creates (Idempotency-Key): the replay check and the insert run as one serialized unit.

Under SQLite's default deferred transactions two identical concurrent requests can both read "no row for this
key" and both try to insert; the loser then fails (500) or mistakes the winner for a different request (409).
`serialize` takes the database write lock (BEGIN IMMEDIATE) before the check, so a concurrent request with the
same key waits until the first commits and then sees its row: the same body replays (200), a different body is
an IdempotencyConflict (409). Call it before the first read the decision depends on; the request's transaction
(`Database.transaction`) commits or rolls back as usual and releases the lock.
"""

import sqlite3


class IdempotencyConflict(Exception):
    """The key was already used by this caller for a different request."""


def serialize(conn: sqlite3.Connection) -> None:
    """Hold the write lock for the rest of this transaction. A no-op when the connection already has an open
    transaction: Python's sqlite3 opens one only on a write, which already holds the lock."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def replay(stored_hash: str | None, request_hash: str) -> bool:
    """Decide a request against the row already stored for its key (None: no row). True: an identical earlier
    request (answer with its result); False: nothing stored yet (create). Raises IdempotencyConflict when the
    key was used for a different request."""
    if stored_hash is None:
        return False
    if stored_hash != request_hash:
        raise IdempotencyConflict
    return True
