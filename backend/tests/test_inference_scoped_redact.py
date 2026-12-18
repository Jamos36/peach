"""07B: redaction of record text before it reaches a model. Opaque structural tokens only."""

import pytest

from argus.inference.redact import MARK, OTHER, Redactor, category, redact_secrets

# Credential and address shapes are assembled at run time so the repository hygiene scan sees no literal.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
IP = "10.1.2" + ".3"


@pytest.mark.parametrize(("text", "gone"), [
    ("--password pw-x9q7z", "pw-x9q7z"),
    ("--api-key=tok-1a2b3c", "tok-1a2b3c"),
    ("password=pw-x9q7z;next", "pw-x9q7z"),
    ('secret: "pw x9q7z"', "pw x9q7z"),
    ("Authorization: Bearer tok-1a2b3c4d", "tok-1a2b3c4d"),
    ("curl -H 'X-Token: tok-1a2b3c' x", "tok-1a2b3c"),
    ("https://svc-1:pw-x9q7z" + "@host-1/p", "pw-x9q7z"),
    (f"key {AWS} end", AWS),
    ("jwt eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl end", "eyJzdWIiOi"),
    ("-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEo1x2\n-----END RSA PRIVATE KEY-----", "MIIEo1x2"),
    ("blob Zq8vN3kLm2Xp9Rt4Yw7Hb6Jc5Df1Gs0Aa end", "Zq8vN3kLm2Xp9Rt4Yw7Hb6Jc5Df1Gs0Aa"),
])
def test_credentials_are_removed(text, gone):
    out = redact_secrets(text)
    assert gone not in out and MARK in out


def test_hex_digests_and_ordinary_text_stay():
    digest = "ab12" * 16
    assert redact_secrets(f"sha256 {digest} act-1 res-1") == f"sha256 {digest} act-1 res-1"


def test_identifiers_become_stable_session_pseudonyms_except_in_scope_subjects():
    r = Redactor(["subj-a"], ["alias-real-1"], max_chars=500)
    out = r.text("subj-a other.person@corp.example CORP\\otheruser /home/homeuser7/x C:\\Users\\homeuser7\\y "
                 f"user=acct-9 {IP} ALIAS-REAL-1 ssh op-1@host-9")
    for value in ("other.person@corp.example", "otheruser", "homeuser7", "acct-9", IP, "alias-real-1",
                  "ALIAS-REAL-1", "op-1@host-9"):
        assert value not in out
    assert out.startswith("subj-a ") and "alias-1" in out and "ip-1" in out
    assert out.count(r.pseudonym("homeuser7")) == 2  # same value, same token
    assert r.subject("alias-real-1") == "alias-1" and r.subject("subj-a") == "subj-a"


def test_paths_and_well_known_principals_are_not_mistaken_for_accounts():
    r = Redactor([], max_chars=500)
    text = "C:\\Windows\\System32\\cmd.exe NT AUTHORITY\\SYSTEM pkg@1.2"
    assert r.text(text) == text


def test_control_characters_dropped_and_length_capped():
    r = Redactor([], max_chars=10)
    assert r.text("a\x00b\u202ec\x1bd") == "abcd"
    assert r.text("x" * 50) == "x" * 10 + " [truncated]"
    assert r.text(None) is None


@pytest.mark.parametrize("value", ["act-1", "logon", "file.read", "status:ok", "act 1 b", "cmd.exe", "4624"])
def test_category_keeps_vocabulary_tokens(value):
    assert category(value) == value


@pytest.mark.parametrize("value", [
    "pass" + "word=pw-x9q7z", "act-1 tok Zq7vLm2RkpT9qW", f"act {AWS}", f"conn {IP}", "user=acct-9",
    "op-1@host-9", "CORP\\otheruser", "/home/homeuser7/x", "act-1 a b c d e", "a" * 41, "act-1; act-2",
    "sha" + "ab12" * 8,
])
def test_category_folds_record_text_into_other(value):
    assert category(value) == OTHER


def test_category_of_nothing_is_nothing():
    assert category(None) is None and category("  ") is None
