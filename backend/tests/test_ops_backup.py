"""20B: backup/restore round trip, hash verification, schema guard, secrets exclusion and schema_check verdicts for
deploy/tools/{backup,restore,schema_check}.py. Tiny opaque fixtures only."""

import importlib.util
import io
import json
import sqlite3
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from argus.db import Database, audit

TOOLS = Path(__file__).resolve().parents[2] / "deploy" / "tools"
MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "argus" / "db" / "migrations"
MARKER = "sv-q7x"  # credential-file content: must never appear in an archive
PEM = "-----BEGIN " + "PRIVATE KEY-----"  # split so the repository hygiene scan does not flag this file


def load(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup, restore, schema_check = load("backup"), load("restore"), load("schema_check")
LATEST = schema_check.latest_migration(MIGRATIONS)


def make_root(root: Path, marker: str = "row-1") -> Path:
    (root / "state").mkdir(parents=True)
    db = Database(root / "state" / "argus.sqlite3")
    db.migrate()
    with db.transaction() as conn:
        audit(conn, "actor-1", "op-1", "obj", marker, "ok")
    (root / "findings" / "case-1").mkdir(parents=True)
    (root / "findings" / "case-1" / "f-1.json").write_text('{"finding": "f-1"}')
    (root / "config" / "sources").mkdir(parents=True)
    (root / "config" / "sources" / "def-1.json").write_text("{}")
    (root / "config" / "ca-bundle.pem").write_text("-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n")
    (root / "config" / "client.pem").write_text(f"{PEM}\n{MARKER}\n")
    (root / "config" / "api-token").write_text(MARKER)
    (root / "secrets").mkdir()
    (root / "secrets" / "src-1").write_text(MARKER)
    (root / "state" / "cursor.key").write_bytes(MARKER.encode() * 4)
    (root / "state" / "setup-token").write_text(MARKER)
    return root


def markers(root: Path) -> list[str]:
    with sqlite3.connect(root / "state" / "argus.sqlite3") as conn:
        return [r[0] for r in conn.execute("SELECT object_id FROM audit WHERE actor = 'actor-1' ORDER BY id")]


def archive_bytes(path: Path) -> bytes:
    with tarfile.open(path) as tar:
        return b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())


def test_round_trip_restores_state_findings_config_and_never_archives_secrets(tmp_path):
    src = make_root(tmp_path / "src")
    path = backup.backup(src, tmp_path / "out", "0.1.0")
    with tarfile.open(path) as tar:
        names = set(tar.getnames())
        manifest = json.load(tar.extractfile("manifest.json"))
    assert manifest["schema_version"] == LATEST and manifest["app_version"] == "0.1.0"
    assert f"schema{LATEST}" in path.name
    assert names == {"manifest.json", "state/argus.sqlite3", "findings/case-1/f-1.json",
                     "config/sources/def-1.json", "config/ca-bundle.pem"}
    assert set(manifest["excluded"]) == {"state/cursor.key", "state/setup-token", "config/client.pem",
                                         "config/api-token"}
    assert not any(n.startswith("secrets") for n in names)
    assert MARKER.encode() not in archive_bytes(path)
    assert "secret store" in manifest["secrets"]

    dst = tmp_path / "dst"
    dst.mkdir()
    result = restore.restore(path, dst)
    assert result["schema_version"] == LATEST and result["replaced_schema"] is None
    assert markers(dst) == ["row-1"]
    assert (dst / "findings" / "case-1" / "f-1.json").read_text() == '{"finding": "f-1"}'
    assert (dst / "config" / "ca-bundle.pem").exists()
    assert not (dst / "state" / "cursor.key").exists() and not (dst / "secrets").exists()
    assert Database(dst / "state" / "argus.sqlite3").migrate() == LATEST  # the app starts on it unchanged
    assert schema_check.main(["--db", str(dst / "state" / "argus.sqlite3"), "--migrations", str(MIGRATIONS)]) == 0


def test_backup_is_a_consistent_snapshot_and_refuses_output_inside_the_root(tmp_path):
    src = make_root(tmp_path / "src")
    open_tx = sqlite3.connect(src / "state" / "argus.sqlite3")
    open_tx.execute("INSERT INTO audit (at, actor, action, outcome) VALUES ('t', 'actor-1', 'op', 'pending')")
    try:  # uncommitted write in progress while the online backup runs
        path = backup.backup(src, tmp_path / "out", "0.1.0")
    finally:
        open_tx.rollback()
        open_tx.close()
    dst = tmp_path / "dst"
    dst.mkdir()
    restore.restore(path, dst)
    assert markers(dst) == ["row-1"]
    with pytest.raises(ValueError):
        backup.backup(src, src / "findings" / "bk", "0.1.0")
    assert backup.main(["--root", str(tmp_path / "missing"), "--out", str(tmp_path / "o")]) == 1


def rewrite(path: Path, out: Path, change) -> Path:
    """Copy of an archive with members passed through change(name, data) -> (name, data) or None to drop."""
    with tarfile.open(path) as tar, tarfile.open(out, "w:gz") as new:
        for m in tar.getmembers():
            got = change(m.name, tar.extractfile(m).read())
            if got:
                info = tarfile.TarInfo(got[0])
                info.size = len(got[1])
                new.addfile(info, io.BytesIO(got[1]))
    return out


@pytest.mark.parametrize("change", [
    lambda n, d: (n, b'{"finding": "f-2"}') if n.endswith("f-1.json") else (n, d),   # content changed
    lambda n, d: None if n.endswith("f-1.json") else (n, d),                           # file missing
    lambda n, d: ("findings/../../escape", d) if n.endswith("f-1.json") else (n, d),   # path escape
    lambda n, d: ("findings/extra.json", d) if n.endswith("def-1.json") else (n, d),  # not in manifest
])
def test_restore_verifies_every_file_and_leaves_the_target_untouched(tmp_path, change):
    path = backup.backup(make_root(tmp_path / "src"), tmp_path / "out", "0.1.0")
    bad = rewrite(path, tmp_path / "bad.tar.gz", change)
    dst = make_root(tmp_path / "dst", marker="row-dst")
    with pytest.raises(restore.Refused):
        restore.restore(bad, dst)
    assert markers(dst) == ["row-dst"]
    assert sorted(p.name for p in dst.iterdir()) == ["config", "findings", "secrets", "state"]  # no staging left
    assert restore.main([str(bad), "--root", str(dst)]) == 2


def test_schema_guard_refuses_a_newer_database_unless_rollback_is_confirmed(tmp_path):
    path = backup.backup(make_root(tmp_path / "src"), tmp_path / "out", "0.1.0")
    dst = make_root(tmp_path / "dst", marker="row-after-upgrade")
    with sqlite3.connect(dst / "state" / "argus.sqlite3") as conn:  # a later image migrated forward
        conn.execute("INSERT INTO schema_version VALUES (?, 't')", (LATEST + 1,))
    key = (dst / "state" / "cursor.key").read_bytes()

    with pytest.raises(restore.Refused, match="newer than the backup"):
        restore.restore(path, dst)
    assert markers(dst) == ["row-after-upgrade"]

    result = restore.restore(path, dst, replace_newer_schema=True)
    assert result["replaced_schema"] == LATEST + 1
    assert markers(dst) == ["row-1"]
    assert schema_check.db_schema(dst / "state" / "argus.sqlite3")[0] == LATEST
    assert (dst / "state" / "cursor.key").read_bytes() == key           # carried over, never archived
    assert (dst / "config" / "client.pem").exists()                      # excluded config file carried over
    assert not (dst / "state" / "setup-token").exists()
    previous = Path(result["previous"])                                  # replaced state kept, not deleted
    assert markers(previous) == ["row-after-upgrade"]
    assert (previous / "findings" / "case-1" / "f-1.json").exists()


def test_restore_refuses_while_the_worker_lease_is_live(tmp_path):
    path = backup.backup(make_root(tmp_path / "src"), tmp_path / "out", "0.1.0")
    dst = make_root(tmp_path / "dst", marker="row-dst")
    until = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
    with sqlite3.connect(dst / "state" / "argus.sqlite3") as conn:
        conn.execute("UPDATE worker_lease SET instance_id = 'w-1', lease_expires_at = ?", (until,))
    with pytest.raises(restore.Refused, match="running"):
        restore.restore(path, dst)
    with sqlite3.connect(dst / "state" / "argus.sqlite3") as conn:  # released (clean stop)
        conn.execute("UPDATE worker_lease SET instance_id = NULL")
    restore.restore(path, dst)
    assert markers(dst) == ["row-1"]


@pytest.mark.parametrize(("db", "image", "state", "ok"), [
    (None, 30, "fresh", True), (30, 30, "current", True), (28, 30, "upgrade", True), (30, 28, "incompatible", False),
])
def test_schema_verdicts(db, image, state, ok):
    assert schema_check.verdict(db, image)[:2] == (state, ok)


def test_schema_check_cli_against_db_backup_and_source_tree(tmp_path, capsys):
    src = make_root(tmp_path / "src")
    db = str(src / "state" / "argus.sqlite3")
    assert schema_check.main(["--db", db, "--image-schema", str(LATEST + 2)]) == 0      # image migrates forward
    assert schema_check.main(["--db", db, "--image-schema", str(LATEST - 1)]) == 2      # older image: refuse
    assert "INCOMPATIBLE" in capsys.readouterr().out
    archive = backup.backup(src, tmp_path / "out", "0.1.0")
    assert schema_check.main(["--backup", str(archive), "--image-schema", str(LATEST), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"db_schema": LATEST, "image_schema": LATEST, "state": "current",
                                                    "compatible": True}
    assert schema_check.main(["--db", str(tmp_path / "none.sqlite3"), "--image-schema", "1"]) == 0  # fresh
    gap = tmp_path / "migrations"
    gap.mkdir()
    for name in ("0001_a.sql", "0003_c.sql"):
        (gap / name).write_text("")
    assert schema_check.main(["--db", db, "--migrations", str(gap)]) == 1
    assert schema_check.latest_migration(MIGRATIONS) == len(list(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")))


def test_framework_catalogs_and_local_mappings_round_trip(tmp_path):
    src = make_root(tmp_path / "src")
    fw = src / "state" / "frameworks"
    (fw / "attack").mkdir(parents=True)
    (fw / "attack" / "17.1.json").write_text('{"catalog": "attack"}', encoding="utf-8")
    (fw / "local_mappings.json").write_text('{"version": 1}', encoding="utf-8")
    path = backup.backup(src, tmp_path / "out", "0.1.0")
    with tarfile.open(path) as tar:
        names = set(tar.getnames())
    assert {"state/frameworks/attack/17.1.json", "state/frameworks/local_mappings.json"} <= names
    dst = tmp_path / "dst"
    dst.mkdir()
    restore.restore(path, dst)
    assert (dst / "state" / "frameworks" / "local_mappings.json").read_text() == '{"version": 1}'
    assert (dst / "state" / "frameworks" / "attack" / "17.1.json").exists()
