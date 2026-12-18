"""Login throttling (review M-3): per-username and per-client failure counters with exponential lockout, a uniform
429 while locked, a bounded number of concurrent password verifications, and the scrypt parameters."""

import hashlib
import threading
import time
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from argus import auth
from argus.app import create_app
from argus.auth import create_user, hash_password, record_login_failure, verify_password
from argus.settings import Settings

PW = "testpass0001"
LOGIN = "/api/v1/auth/login"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _app(tmp_path, **kw):
    app = create_app(Settings(state_dir=tmp_path / "state", session_cookie_secure=False, **kw))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", PW, {"admin"})
    return app


def _client(app, n):
    return TestClient(app, client=(f"198.51.100.{n}", 50000))


def _login(c, username, password=PW):
    return c.post(LOGIN, json={"username": username, "password": password})


def test_username_locks_after_failures_with_uniform_429(tmp_path):
    app = _app(tmp_path, login_max_failures_user=3, login_max_failures_client=100, login_lockout_seconds=60)
    for i in range(3):  # each failure from another address: only the username counter trips
        r = _login(_client(app, i), "admin-1", "wrong-password")
        assert r.status_code == 401 and r.json()["code"] == "invalid_credentials"
        assert _login(_client(app, 10 + i), "ghost-1", "wrong-password").status_code == 401
    locked = _login(_client(app, 20), "admin-1")  # even the right password is refused while locked
    unknown = _login(_client(app, 21), "ghost-1")
    for r in (locked, unknown):
        assert r.status_code == 429 and r.json()["code"] == "login_throttled"
        assert 0 < int(r.headers["retry-after"]) <= 60
    assert locked.json() == unknown.json()
    assert _login(_client(app, 22), "other-1", "wrong-password").status_code == 401  # other names unaffected
    with app.state.db.transaction() as conn:
        outcomes = [r[0] for r in conn.execute("SELECT outcome FROM audit WHERE action = 'login'")]
        stored = " ".join(str(v) for row in conn.execute("SELECT * FROM login_throttle") for v in tuple(row))
    assert outcomes.count("throttled") == 2
    assert "admin-1" not in stored and "ghost-1" not in stored  # typed usernames are not kept in clear


def test_client_address_locks_across_usernames(tmp_path):
    app = _app(tmp_path, login_max_failures_user=100, login_max_failures_client=3, login_lockout_seconds=60)
    c = _client(app, 1)
    for i in range(3):
        assert _login(c, f"user-{i}", "wrong-password").status_code == 401
    assert _login(c, "admin-1").status_code == 429
    assert _login(_client(app, 2), "admin-1").status_code == 200


def test_lock_expires_and_success_clears_the_username_counter(tmp_path):
    app = _app(tmp_path, login_max_failures_user=2, login_max_failures_client=100, login_lockout_seconds=0.2)
    for i in range(2):
        _login(_client(app, i), "admin-1", "wrong-password")
    assert _login(_client(app, 5), "admin-1").status_code == 429
    time.sleep(0.3)
    assert _login(_client(app, 6), "admin-1").status_code == 200
    assert _login(_client(app, 7), "admin-1", "wrong-password").status_code == 401  # counter restarted
    assert _login(_client(app, 8), "admin-1").status_code == 200


def test_lockout_doubles_per_failure_and_is_capped(tmp_path):
    s = Settings(state_dir=tmp_path / "state", login_max_failures_user=3, login_max_failures_client=100,
                 login_lockout_seconds=10, login_lockout_max_seconds=50)
    app = create_app(s)
    locks = []
    with app.state.db.transaction() as conn:
        for i in range(7):
            now = T0 + timedelta(seconds=i)
            record_login_failure(conn, "admin-1", "198.51.100.1", s, now)
            row = conn.execute("SELECT locked_until FROM login_throttle ORDER BY failures DESC LIMIT 1").fetchone()
            locks.append(None if row[0] is None else
                         round((datetime.fromisoformat(row[0]) - now).total_seconds()))
    assert locks == [None, None, 10, 20, 40, 50, 50]


def test_concurrent_password_verifications_are_bounded(tmp_path, monkeypatch):
    app = _app(tmp_path, login_hash_concurrency=2, login_max_failures_user=100, login_max_failures_client=100)
    lock, active, peak = threading.Lock(), [0], [0]
    real = auth.verify_password

    def slow(password, stored):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.1)
        with lock:
            active[0] -= 1
        return real(password, stored)

    monkeypatch.setattr(auth, "verify_password", slow)
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(_login(_client(app, i), "admin-1").status_code))
               for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200] * 6 and peak[0] == 2


def test_new_hashes_use_current_scrypt_parameters_and_old_hashes_still_verify():
    stored = hash_password(PW)
    assert stored.split("$")[1:4] == ["16384", "8", "5"]
    assert verify_password(PW, stored)
    old = "scrypt$16384$8$1$" + "00" * 16 + "$" + hashlib.scrypt(PW.encode(), salt=bytes(16), n=2**14, r=8, p=1).hex()
    assert verify_password(PW, old) and not verify_password("x" + PW, old)
