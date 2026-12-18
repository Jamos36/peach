"""Restore an ARGUS backup archive (backup.py) into a deployment root, verifying every hash (task 20B).

    docker compose stop
    python3 deploy/tools/restore.py /backup/argus/argus-backup-<stamp>-schema<N>.tar.gz --root /srv/argus \
        [--replace-newer-schema]
    # then start the image whose schema matches (deploy/tools/schema_check.py), see docs/ops/upgrade_rollback.md

Stdlib only, no ARGUS import (runs on the host, as root or uid 10001). Steps:
1. Reads the manifest and refuses archives with unexpected, non-regular or path-escaping members.
2. Extracts into a staging directory inside --root and checks sha256 and size of every file against the manifest,
   then the database (integrity_check, schema_version equal to the manifest's).
3. Refuses while a worker lease in the current database is live (ARGUS still running).
4. Refuses when the current database has a newer schema than the backup, unless --replace-newer-schema: that is
   the rollback case, and it discards everything written since the backup.
5. Moves the current state/, findings/ and config/ aside to <root>/.pre-restore-<stamp>/ (never deletes them) and
   moves the verified copies into place. The current state/cursor.key and any config file the backup left out as
   credential-like are carried over (they are never in a backup); ownership follows the replaced directories when run as root.

The secrets directory is not touched and is not in any backup: re-mount it from the site secret store.
Exit codes: 0 restored, 1 error, 2 refused (verification failed, ARGUS running, or newer schema in place).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

DB_REL = "state/argus.sqlite3"
PARTS = ("state", "findings", "config")
CARRY_OVER = ("state/cursor.key",)


class Refused(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def schema_of(db: Path) -> int | None:
    if not db.exists():
        return None
    conn = sqlite3.connect(db, timeout=5)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone():
            return None
        return conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]
    finally:
        conn.close()


def live_lease(db: Path, now: datetime) -> str | None:
    """Expiry of a live worker lease (ARGUS running with its in-process worker), else None."""
    if not db.exists():
        return None
    conn = sqlite3.connect(db, timeout=5)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'worker_lease'").fetchone():
            return None
        row = conn.execute("SELECT lease_expires_at FROM worker_lease WHERE instance_id IS NOT NULL").fetchone()
    finally:
        conn.close()
    if row and row[0] and datetime.fromisoformat(row[0]) > now:
        return row[0]
    return None


def read_manifest(tar: tarfile.TarFile) -> dict:
    member = tar.extractfile("manifest.json")
    if member is None:
        raise Refused("archive has no manifest.json")
    manifest = json.load(member)
    if manifest.get("format") != 1 or not isinstance(manifest.get("files"), dict):
        raise Refused("unsupported manifest format")
    if DB_REL not in manifest["files"]:
        raise Refused(f"backup has no {DB_REL}")
    return manifest


def check_members(tar: tarfile.TarFile, manifest: dict) -> None:
    expected = set(manifest["files"]) | {"manifest.json"}
    for m in tar.getmembers():
        p = PurePosixPath(m.name)
        if p.is_absolute() or ".." in p.parts or p.parts[0] not in (*PARTS, "manifest.json"):
            raise Refused(f"unsafe member path: {m.name}")
        if not m.isfile() or m.name not in expected:
            raise Refused(f"unexpected archive member: {m.name}")
    missing = expected - set(tar.getnames())
    if missing:
        raise Refused(f"files listed in the manifest are missing: {', '.join(sorted(missing))}")


def stage(archive: Path, staging: Path) -> dict:
    """Extract and verify into `staging`. Returns the manifest."""
    with tarfile.open(archive) as tar:
        manifest = read_manifest(tar)
        check_members(tar, manifest)
        for name, want in manifest["files"].items():
            dest = staging / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(name) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            got = (sha256_file(dest), dest.stat().st_size)
            if got != (want["sha256"], want["size"]):
                raise Refused(f"hash or size mismatch: {name}")
    for part in PARTS:
        (staging / part).mkdir(exist_ok=True)
    conn = sqlite3.connect(staging / DB_REL)
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise Refused("restored database failed integrity_check")
    finally:
        conn.close()
    if schema_of(staging / DB_REL) != manifest["schema_version"]:
        raise Refused("restored database schema_version differs from the manifest")
    return manifest


def _chown_like(path: Path, ref: Path) -> None:
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not ref.exists():
        return
    st = ref.stat()
    for p in (path, *path.rglob("*")):
        os.chown(p, st.st_uid, st.st_gid, follow_symlinks=False)


def restore(archive: Path, root: Path, replace_newer_schema: bool = False, now: datetime | None = None) -> dict:
    root = root.resolve()
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    current_db = root / DB_REL
    if lease := live_lease(current_db, now):
        raise Refused(f"ARGUS appears to be running (worker lease until {lease}); stop it first")
    staging = root / f".restore-{stamp}"
    staging.mkdir(parents=True)
    try:
        manifest = stage(archive, staging)
        current = schema_of(current_db)
        backup_schema = manifest["schema_version"]
        if current is not None and backup_schema is not None and current > backup_schema and not replace_newer_schema:
            raise Refused(f"the current database has schema {current}, newer than the backup ({backup_schema}). "
                          f"Restoring discards everything written since the backup; pass --replace-newer-schema "
                          f"to confirm (rollback), then start an image with schema {backup_schema}")
        # Never in a backup but still needed: the cursor key and config files left out as credential-like.
        keep = [*CARRY_OVER, *(n for n in manifest.get("excluded", []) if n.startswith("config/"))]
        for rel in keep:
            if (root / rel).is_file() and not (root / rel).is_symlink():
                (staging / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / rel, staging / rel)
        aside = root / f".pre-restore-{stamp}"
        aside.mkdir()
        for part in PARTS:
            if (root / part).exists():
                os.replace(root / part, aside / part)
            os.replace(staging / part, root / part)
            _chown_like(root / part, aside / part)
        staging.rmdir()
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"schema_version": manifest["schema_version"], "app_version": manifest.get("app_version"),
            "files": len(manifest["files"]), "previous": str(aside), "replaced_schema": current}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("archive", type=Path)
    ap.add_argument("--root", type=Path, default=os.environ.get("ARGUS_HOST_ROOT"),
                    help="host root holding state/ findings/ config/ (default: $ARGUS_HOST_ROOT)")
    ap.add_argument("--replace-newer-schema", action="store_true",
                    help="rollback: replace a database whose schema is newer than the backup")
    args = ap.parse_args(argv)
    if args.root is None:
        ap.error("--root or ARGUS_HOST_ROOT is required")
    try:
        result = restore(args.archive, args.root, args.replace_newer_schema)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except (OSError, KeyError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"restored schema_version {result['schema_version']} (backup of app {result['app_version']}), "
          f"{result['files']} files verified; replaced schema {result['replaced_schema']}")
    print(f"previous state kept in {result['previous']} (remove after the restored deployment is verified)")
    print("secrets are not part of a backup: re-mount the secrets directory from the site secret store")
    return 0


if __name__ == "__main__":
    sys.exit(main())
