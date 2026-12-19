"""Signed resume cursors (adapters/common.py): HMAC with a deployment key in <state_dir>/cursor.key."""

import base64
import json
import stat
from datetime import UTC, datetime, timedelta

import pytest

from argus.adapters.common import CursorInvalid, decode_cursor, encode_cursor
from argus.contracts import Interval, SourceRequest
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _req(**kw):
    return SourceRequest(**({"run_id": "run-1", "source_id": "src-1", "subject_refs": ("subj-a",),
                             "fields": ("resource",), "interval": Interval(start=T0, end=T0 + timedelta(days=1))}
                            | kw))


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_key_is_generated_once_with_owner_only_mode(tmp_path):
    s = Settings(state_dir=tmp_path / "state")
    c = encode_cursor(s, _req(), {"n": 5})
    key = tmp_path / "state" / "cursor.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and len(key.read_bytes()) >= 32
    before = key.read_bytes()
    assert decode_cursor(s, _req(), c) == {"n": 5}
    assert key.read_bytes() == before


def test_tampered_cursor_is_rejected(tmp_path):
    s = Settings(state_dir=tmp_path)
    payload, mac = encode_cursor(s, _req(), {"n": 5}).split(".")
    state = json.loads(_unb64(payload)) | {"n": 0}  # try to reset the row budget
    forged = _b64(json.dumps(state, separators=(",", ":"), sort_keys=True).encode()) + "." + mac
    with pytest.raises(CursorInvalid, match="cursor_invalid"):
        decode_cursor(s, _req(), forged)
    with pytest.raises(ValueError):  # CursorInvalid is a ValueError for existing callers
        decode_cursor(s, _req(), payload)  # unsigned (pre-signing format)


def test_cursor_from_another_key_or_scope_is_rejected(tmp_path):
    c = encode_cursor(Settings(state_dir=tmp_path / "a"), _req(), {"n": 1})
    with pytest.raises(CursorInvalid):
        decode_cursor(Settings(state_dir=tmp_path / "b"), _req(), c)
    s = Settings(state_dir=tmp_path / "a")
    with pytest.raises(CursorInvalid):
        decode_cursor(s, _req(run_id="run-2"), c)
    for junk in ("", ".", "a.b", "!!!.!!!"):
        with pytest.raises(CursorInvalid):
            decode_cursor(s, _req(), junk)


def test_cursor_mac_is_domain_separated_and_unprefixed_cursors_are_invalid(tmp_path):
    import hashlib
    import hmac

    from argus.adapters.common import CURSOR_DOMAIN, cursor_key

    s = Settings(state_dir=tmp_path / "state")
    c = encode_cursor(s, _req(), {"n": 5})
    payload, _, mac = c.partition(".")
    key = cursor_key(s)
    assert CURSOR_DOMAIN == b"argus.cursor.v1\0"
    assert mac == _b64(hmac.new(key, CURSOR_DOMAIN + payload.encode(), hashlib.sha256).digest())
    legacy = f"{payload}.{_b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())}"  # pre-L6 cursor
    with pytest.raises(CursorInvalid):
        decode_cursor(s, _req(), legacy)
    with pytest.raises(CursorInvalid):
        decode_cursor(s, _req(), payload)  # unsigned
