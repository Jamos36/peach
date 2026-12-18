"""Back up ARGUS state, findings and configuration into one archive with a hash manifest (task 20B).

    python3 deploy/tools/backup.py --root /srv/argus --out /backup/argus [--app-version 0.1.0]

Stdlib only, no ARGUS import: runs on the host against the mounts (docs/ops/deploy.md section 2), as root or
uid 10001. Writes `<out>/argus-backup-<UTC stamp>-schema<N>.tar.gz` containing

    manifest.json           created_at, app_version, schema_version, per-file sha256 and size, excluded names
    state/argus.sqlite3     consistent copy through the SQLite online backup API (safe while ARGUS runs)
    findings/...            analyst-selected findings and exports
    config/...              site configuration, minus anything that looks like a credential
    state/frameworks/...    imported framework catalogs and local policy mappings

Never included: the secrets mount, `state/cursor.key` (resume-cursor signing key; restore.py keeps the target's
key), `state/setup-token`, SQLite -wal/-shm files, scratch. Secrets are re-mounted from the site secret store
after a restore. For an upgrade, stop ARGUS first (`docker compose stop`) so findings and state match exactly;
the database copy itself is consistent either way.

Exit codes: 0 written, 1 error (nothing written).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

DB_NAME = "argus.sqlite3"
# state/ holds only the database plus these; none of them is backed up.
STATE_EXCLUDED = ("cursor.key", "setup-token")
# Credentials belong in the secrets mount. A config file that looks like one is left out and named in the manifest.
SECRETISH_NAME = re.compile(r"(?i)(secret|passw|token|credential|api[_-]?key|private|\.key$|\.p12$|\.pfx$|\.env$)")
SECRETISH_BODY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
FORMAT = 1


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_database(src: Path, dst: Path) -> int | None:
    """Online backup of the state database into `dst` (single file, rollback journal). Returns schema_version."""
    source = sqlite3.connect(src, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
        target.execute("PRAGMA journal_mode = DELETE")
        if (check := target.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise RuntimeError(f"database copy failed integrity_check: {check}")
        has_table = target.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone()
        return target.execute("SELECT max(version) FROM schema_version").fetchone()[0] if has_table else None
    finally:
        target.close()
        source.close()


def config_excluded(path: Path) -> bool:
    if SECRETISH_NAME.search(path.name):
        return True
    with path.open("rb") as f:
        return bool(SECRETISH_BODY.search(f.read(1 << 20)))


def collect(root: Path, db_copy: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """(archive name, file) pairs and excluded names. Symlinks are not followed and not archived."""
    files: list[tuple[str, Path]] = [(f"state/{DB_NAME}", db_copy)]
    excluded = [f"state/{n}" for n in STATE_EXCLUDED if (root / "state" / n).exists()]
    # Imported ATT&CK/ATLAS catalogs and local policy mappings live under state/frameworks (13A, 21B).
    for part in ("findings", "config", "state/frameworks"):
        base = root / part
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            name = f"{part}/{path.relative_to(base).as_posix()}"
            if path.is_symlink() or not path.is_file():
                if path.is_symlink():
                    excluded.append(name)
                continue
            if part == "config" and config_excluded(path):
                excluded.append(name)
                continue
            files.append((name, path))
    return files, excluded


def backup(root: Path, out_dir: Path, app_version: str, now: datetime | None = None) -> Path:
    root = root.resolve()
    db = root / "state" / DB_NAME
    if not db.is_file():
        raise FileNotFoundError(f"no state database at {db}")
    if out_dir.resolve().is_relative_to(root):
        raise ValueError("--out must be outside the ARGUS root")
    now = now or datetime.now(UTC)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".backup-") as tmp:
        db_copy = Path(tmp) / DB_NAME
        schema = copy_database(db, db_copy)
        files, excluded = collect(root, db_copy)
        entries = {name: {"sha256": sha256_file(p), "size": p.stat().st_size} for name, p in files}
        manifest = {
            "format": FORMAT,
            "created_at": now.isoformat(timespec="seconds"),
            "app_version": app_version,
            "schema_version": schema,
            "source_root": str(root),
            "files": entries,
            "excluded": sorted(excluded),
            "secrets": "not included; re-mount the secrets directory from the site secret store after restore",
        }
        name = f"argus-backup-{now.strftime('%Y%m%dT%H%M%SZ')}-schema{schema if schema is not None else 0}.tar.gz"
        partial = Path(tmp) / name
        with tarfile.open(partial, "w:gz") as tar:
            data = json.dumps(manifest, indent=2, sort_keys=True).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mtime, info.mode = len(data), int(now.timestamp()), 0o600
            tar.addfile(info, io.BytesIO(data))
            for arcname, path in files:
                info = tar.gettarinfo(path, arcname)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o600
                with path.open("rb") as f:
                    tar.addfile(info, f)
        # A file changed between hashing and archiving would fail restore's verification; check now instead.
        for arcname, path in files:
            if sha256_file(path) != entries[arcname]["sha256"]:
                raise RuntimeError(f"{arcname} changed during backup; stop ARGUS and retry")
        final = out_dir / name
        os.replace(partial, final)
        os.chmod(final, 0o600)
    return final


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=os.environ.get("ARGUS_HOST_ROOT"),
                    help="host root holding state/ findings/ config/ (default: $ARGUS_HOST_ROOT)")
    ap.add_argument("--out", type=Path, required=True, help="directory for the archive (outside --root)")
    ap.add_argument("--app-version", default=os.environ.get("ARGUS_VERSION", "unrecorded"),
                    help="image tag that wrote this state (default: $ARGUS_VERSION)")
    args = ap.parse_args(argv)
    if args.root is None:
        ap.error("--root or ARGUS_HOST_ROOT is required")
    try:
        path = backup(args.root, args.out, args.app_version)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    with tarfile.open(path) as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
    print(f"wrote {path}")
    print(f"schema_version {manifest['schema_version']}, {len(manifest['files'])} files, "
          f"excluded {len(manifest['excluded'])}: {', '.join(manifest['excluded']) or 'none'}")
    print(f"sha256 {sha256_file(path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
