"""argus.db.idempotency: concurrent identical requests replay the winner; a different body with the key conflicts.

The race is forced deterministically: request A takes its turn and holds it until request B has started, then
inserts; B must see A's row (21A-D2/D3). A control without `serialize` shows the forced interleaving is real."""

import threading
import time

import pytest

from argus.db import Database
from argus.db.idempotency import IdempotencyConflict, replay, serialize


@pytest.fixture
def db(tmp_path):
    db = Database(tmp_path / "t.db")
    with db.transaction() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE things (key TEXT PRIMARY KEY, request_hash TEXT NOT NULL)")
    return db


def _create(db, key, request_hash, *, lock=True, checked=None, go=None):
    """The idempotent create shape used by the routes: lock, check, (pause), insert."""
    with db.transaction() as conn:
        if lock:
            serialize(conn)
        row = conn.execute("SELECT request_hash FROM things WHERE key = ?", (key,)).fetchone()
        if replay(row[0] if row else None, request_hash):
            return "replayed"
        if checked is not None:
            checked.set()
        if go is not None:
            assert go.wait(10)
            time.sleep(0.2)  # B is now waiting on the lock (or, unlocked, has read "no row")
        conn.execute("INSERT INTO things VALUES (?, ?)", (key, request_hash))
        return "created"


def _race(db, hash_a, hash_b, *, lock=True):
    checked, go, out = threading.Event(), threading.Event(), {}

    def a():
        try:
            out["a"] = _create(db, "k", hash_a, lock=lock, checked=checked, go=go)
        except Exception as e:  # noqa: BLE001 - asserted below
            out["a"] = e

    def b():
        assert checked.wait(10)  # A has checked and not yet inserted
        go.set()
        try:
            out["b"] = _create(db, "k", hash_b, lock=lock)
        except Exception as e:  # noqa: BLE001 - asserted below
            out["b"] = e

    threads = [threading.Thread(target=a), threading.Thread(target=b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def _count(db):
    with db.transaction() as conn:
        return conn.execute("SELECT count(*) FROM things").fetchone()[0]


def test_concurrent_same_body_replays_the_winner(db):
    assert _race(db, "h1", "h1") == {"a": "created", "b": "replayed"}
    assert _count(db) == 1


def test_concurrent_different_body_conflicts(db):
    out = _race(db, "h1", "h2")
    assert out["a"] == "created" and isinstance(out["b"], IdempotencyConflict)
    assert _count(db) == 1


def test_without_the_lock_the_forced_race_breaks(db):
    out = _race(db, "h1", "h1", lock=False)  # control: both read "no row" before either writes
    assert sorted(type(v).__name__ for v in out.values()) == ["IntegrityError", "str"], out
    assert "created" in out.values() and _count(db) == 1


def test_replay_decision():
    assert replay(None, "h") is False
    assert replay("h", "h") is True
    with pytest.raises(IdempotencyConflict):
        replay("h", "other")


def test_serialize_inside_an_open_write_transaction_is_a_no_op(db):
    with db.transaction() as conn:
        conn.execute("INSERT INTO things VALUES ('a', 'h')")
        assert conn.in_transaction
        serialize(conn)  # would fail with "cannot start a transaction within a transaction" if it began again
        serialize(conn)
    assert _count(db) == 1
