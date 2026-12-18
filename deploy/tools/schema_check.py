"""Is this ARGUS image compatible with this datastore? (task 20B)

    python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --image-schema 30
    python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --migrations backend/src/argus/db/migrations
    python3 deploy/tools/schema_check.py --backup /backup/argus-backup-....tar.gz --image-schema 28

Stdlib only, read-only, no ARGUS import (runs on the host). Migrations are forward-only: an image applies every
migration it ships that the database lacks, and none can be undone. So

- database schema == image schema: compatible;
- database schema <  image schema: compatible, the image migrates forward on start (take a backup first);
- database schema >  image schema: INCOMPATIBLE. An older image must not run against a newer database; restore
  the backup taken before the upgrade (restore.py) and start the previous image.

The image schema is the highest migration number the image ships. Read it from an image with
`docker run --rm --network none --entrypoint python argus:<tag> -c "from importlib.resources import files;
import argus.db.migrations as m; print(max(int(p.name[:4]) for p in files(m).iterdir() if p.name.endswith('.sql')))"`
or from a source tree with --migrations.

Exit codes: 0 compatible (current, upgrade or fresh), 2 incompatible, 1 usage or unreadable database.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tarfile
from pathlib import Path

MIGRATION_NAME = re.compile(r"^(\d{4})_.+\.sql$")


def db_schema(path: Path) -> tuple[int | None, list[int]]:
    """(highest applied migration or None for an empty/new database, applied versions). Opens read-only."""
    if not path.exists():
        return None, []
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone():
            return None, []
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]
        return (versions[-1] if versions else None), versions
    finally:
        conn.close()


def latest_migration(migrations_dir: Path) -> int:
    numbers = sorted(int(m.group(1)) for p in migrations_dir.iterdir() if (m := MIGRATION_NAME.match(p.name)))
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise ValueError(f"{migrations_dir}: migrations missing or not contiguous from 0001")
    return numbers[-1]


def backup_schema(archive: Path) -> int | None:
    with tarfile.open(archive) as tar:
        member = tar.extractfile("manifest.json")
        if member is None:
            raise ValueError("archive has no manifest.json")
        return json.load(member)["schema_version"]


def verdict(db: int | None, image: int) -> tuple[str, bool, str]:
    """(state, compatible, operator message) for a database schema against an image schema."""
    if db is None:
        return "fresh", True, f"empty database: the image creates schema {image} on start"
    if db == image:
        return "current", True, f"database schema {db} matches the image"
    if db < image:
        return "upgrade", True, (f"the image migrates forward {db} -> {image} on start (forward-only). Take a "
                                 f"backup first; rolling back later needs that backup")
    return "incompatible", False, (f"database schema {db} is newer than the image ({image}). Do not start this "
                                   f"image: restore the backup taken before the upgrade (schema <= {image}) "
                                   f"with restore.py, then start this image")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", type=Path, help="state database (state/argus.sqlite3)")
    src.add_argument("--backup", type=Path, help="backup archive from backup.py (reads its manifest)")
    img = ap.add_mutually_exclusive_group(required=True)
    img.add_argument("--image-schema", type=int, help="highest migration number the image ships")
    img.add_argument("--migrations", type=Path, help="migrations directory of a source tree")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)
    try:
        image = args.image_schema if args.image_schema is not None else latest_migration(args.migrations)
        if args.db is not None:
            db, applied = db_schema(args.db)
            if applied and applied != list(range(1, len(applied) + 1)):
                raise ValueError(f"applied migrations are not contiguous: {applied}")
        else:
            db = backup_schema(args.backup)
    except (OSError, ValueError, KeyError, sqlite3.Error, tarfile.TarError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    state, ok, message = verdict(db, image)
    if args.json:
        print(json.dumps({"db_schema": db, "image_schema": image, "state": state, "compatible": ok}))
    else:
        print(f"database schema: {db if db is not None else 'none'}; image schema: {image}")
        print(f"{'compatible' if ok else 'INCOMPATIBLE'} ({state}): {message}")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
