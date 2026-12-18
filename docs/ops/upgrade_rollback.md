# ARGUS upgrade, backup, restore and rollback (task 20B)

Manual procedure for replacing the ARGUS image on one Docker host, with a verified backup before every upgrade and
a tested way back. There is no updater: an operator loads images, changes the tag and runs the tools below.
Build and mounts: `docs/ops/deploy.md`. Supply directory: `docs/ops/supply_directory_map.md`.

## 1. What has to stay compatible

- All durable state is `state/argus.sqlite3` (cases, scopes, runs, retained findings and their versions, alerts,
  audit) plus the `findings/` mount. Site configuration is in `config/`; credentials are in `secrets/`.
- Schema changes are numbered SQL migrations (`backend/src/argus/db/migrations/NNNN_*.sql`, contiguous from 0001).
  An image applies every migration it ships that the database lacks, at start, each one atomically. Migrations are
  **forward-only**: there are no down-migrations.
- The compatibility key is the schema number, not the version label:

| Database schema vs image schema | Meaning | Action |
|---|---|---|
| equal | compatible | start |
| database lower | compatible; the image migrates forward on start | back up first, then start |
| database higher | **incompatible**: an older image against a newer database | restore the pre-upgrade backup, then start the older image |

Builds from this version on refuse to start against a newer database (`SchemaTooNew` at migration time). Images
built before that guard (the rehearsal's previous version, section 6, started healthy on a schema-30 database) do
not, so always check with `schema_check.py` before every start after an image change.

## 2. Tools (stdlib Python 3.9+, no ARGUS import, run on the host)

| Tool | Purpose | Exit codes |
|---|---|---|
| `deploy/supply/verify_supply.py SUPPLY_DIR` | sha256 and size of every wheel, npm package (tarball or npm cache entry), base image tarball and framework snapshot against `deploy/inventory/inventory.json`; `--optional`, `--python-dev`, `--allow-unrecorded`, `--json` | 0 all ok, 1 missing / mismatch / unrecorded |
| `deploy/tools/backup.py --root R --out DIR [--app-version TAG]` | SQLite online backup (consistent while ARGUS runs) + `findings/` + `config/` into `argus-backup-<UTC>-schema<N>.tar.gz` with `manifest.json` (sha256 and size per file, schema_version, app version, excluded names) | 0 written, 1 error |
| `deploy/tools/restore.py ARCHIVE --root R [--replace-newer-schema]` | verifies every file and the database, refuses while a worker lease is live, refuses a newer database unless confirmed, keeps the replaced state in `R/.pre-restore-<UTC>/` | 0 restored, 1 error, 2 refused |
| `deploy/tools/schema_check.py (--db FILE \| --backup ARCHIVE) (--image-schema N \| --migrations DIR)` | database or backup schema against an image | 0 compatible, 2 incompatible, 1 error |

Never in a backup: the `secrets/` mount, `state/cursor.key` (resume-cursor signing key; `restore.py` keeps the
target's key), `state/setup-token`, SQLite `-wal`/`-shm` files, scratch, and any `config/` file whose name or content
looks like a credential (named in the manifest's `excluded` list; `restore.py` keeps the target's copy). **After a
restore on a new host, re-mount `secrets/` from the site secret store** (`docs/ops/security_configuration.md`).
Archives are written mode 0600; they hold case data and the audit trail, so store them like the state mount.

The schema an image ships:

```bash
docker run --rm --network none --entrypoint python argus:<tag> -c "from importlib.resources import files; import argus.db.migrations as m; print(max(int(p.name[:4]) for p in files(m).iterdir() if p.name.endswith('.sql')))"
```

Hosts without Python 3.9+ can run the tools with the image's Python, which reads the script from stdin:

```bash
docker run --rm -i --network none --user 0 --entrypoint python \
  -v /srv/argus:/srv/argus -v /backup/argus:/backup/argus argus:<tag> \
  - --root /srv/argus --out /backup/argus --app-version <tag> < deploy/tools/backup.py
```

## 3. Upgrade (manual image replacement)

On the build host:

1. Place the supplied artifacts and verify them: `python3 deploy/supply/verify_supply.py /opt/argus-supply`.
   Every line must be ok. An `UNRECORDED` base image or snapshot prints its observed sha256 and size: compare them
   with the supplier's published values, record them in `deploy/inventory/artifacts.toml`, regenerate the inventory
   (`python3 deploy/inventory/generate_inventory.py`) and re-run.
2. Build offline: `ARGUS_BUILD_FLAGS="--network none" deploy/build.sh /opt/argus-supply`.
3. Tag it with a new, unique tag (the version label alone may not change between builds):
   `docker tag argus:<version> argus:<version>-<build-id>`, then
   `docker save argus:<new-tag> -o argus-<new-tag>.tar` and `sha256sum argus-<new-tag>.tar`.

On the target host (`ARGUS_HOST_ROOT=/srv/argus`, previous tag `<old-tag>` running):

```bash
sha256sum argus-<new-tag>.tar                     # must match the build host
docker load -i argus-<new-tag>.tar
docker image inspect argus:<new-tag> --format '{{json .Config.Labels}}'   # version, inventory sha256
docker image ls argus                             # keep argus:<old-tag> loaded: it is the rollback

docker compose stop                               # quiesce writers (findings/ and state/ consistent together)
python3 deploy/tools/backup.py --root /srv/argus --out /backup/argus --app-version <old-tag>
#   note the archive name, its schema<N> and the printed sha256 in the change record
python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --image-schema <new image schema>
#   expected: compatible (current) or compatible (upgrade); stop on INCOMPATIBLE

ARGUS_VERSION=<new-tag> docker compose up -d      # recreates the container; mounts are reused; migrates forward
docker compose ps                                 # (healthy)
```

Verify: sign in, open an existing case and a retained finding, check `GET /api/v1/version`, and run
`schema_check.py --db ... --image-schema <new image schema>` again (expect `current`). Keep `ARGUS_VERSION` in the
host's environment file so a later `docker compose up -d` does not fall back to the compose default tag.

## 4. Rollback (new image fails verification)

```bash
docker compose stop
python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --image-schema <old image schema>
#   INCOMPATIBLE (the new image migrated): restore the pre-upgrade backup
#   compatible (current): the new image did not migrate; restoring is still needed if the new image wrote bad data
python3 deploy/tools/schema_check.py --backup /backup/argus/argus-backup-<stamp>-schema<N>.tar.gz --image-schema <old image schema>
python3 deploy/tools/restore.py /backup/argus/argus-backup-<stamp>-schema<N>.tar.gz --root /srv/argus --replace-newer-schema
ARGUS_VERSION=<old-tag> docker compose up -d
docker compose ps                                 # (healthy)
python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --image-schema <old image schema>   # current
```

Then sign in and confirm the retained findings present before the upgrade are there. Everything written after the
backup (new findings, finding versions, audit records) is gone from the live database; it stays in
`/srv/argus/.pre-restore-<UTC>/` for review. Remove that directory, and the unused image, only after the change
record is closed. `--replace-newer-schema` is required whenever the current database is newer than the backup; without
it `restore.py` refuses (exit 2) and changes nothing.

`restore.py` also refuses while the worker lease in the current database is live (ARGUS running). After a crash
the lease expires after `ARGUS_WORKER_LEASE_SECONDS` (default 30 s). Each part (`state/`, `findings/`, `config/`)
must be a plain directory under `--root`, not a separate mount point: they are swapped by rename.

## 5. Restore onto a new host (disaster recovery)

Prepare the host as in `docs/ops/deploy.md` section 2, load the image whose schema equals the backup's
(`schema_check.py --backup ... --image-schema N` must say `current`; a newer image also works and migrates
forward), run `restore.py ARCHIVE --root /srv/argus`, re-create `secrets/` from the site secret store, then
`docker compose up -d`. As root, `restore.py` gives the restored directories the owner of the directories they replace
(uid 10001 after host preparation); otherwise `chown -R 10001:10001 /srv/argus/state /srv/argus/findings`.

## 6. Host notes

- Linux (reference): run the tools as root or uid 10001 (owner of `state/` and `findings/`). Back up to a
  different filesystem than `/srv/argus`; `backup.py` refuses an `--out` inside `--root`.
- Windows (Docker Desktop, WSL2 backend): keep `ARGUS_HOST_ROOT` and the backup directory on the WSL2 filesystem
  and run the tools inside the WSL distro (`python3` there), not from PowerShell against `\\wsl$` paths: SQLite
  locking over that share is unreliable. `restore.py` swaps directories by rename, which needs both on the same
  WSL filesystem. Not tested on Windows.
- Time: archive names and the worker-lease check use UTC; host clock skew larger than the lease period can make
  `restore.py` think a stopped deployment is running (wait one lease period).

## 7. Rehearsal record (2026-12-18, development sandbox, host level)

Docker cannot start containers in the development sandbox (no mount privilege for the daemon), so the image
build and `docker compose` steps are **site work** (status `site_pending`). The rehearsal ran the same code paths
at host level, with each "image" being a virtualenv with ARGUS installed into site-packages the way the Dockerfile
does (sources copied, no build backend), on one deployment root with config/secrets/imports/findings/state:

- previous version = commit `a54183f` (`git archive`), migrations 0001–0028, its own `uv.lock` (still with
  tiktoken) installed offline from the local uv cache;
- new version = working tree, migrations 0001–0030, runtime venv built offline from the dev wheelhouse (step d).

Steps and observed results:

| Step | Command / action | Result |
|---|---|---|
| d. offline Python install | fresh `python3.13 -m venv`; `pip install --no-index --find-links supply/wheels/runtime --require-hashes --only-binary=:all: -r deploy/requirements-runtime.txt` with `PIP_NO_INDEX=1`, `PIP_INDEX_URL`, `HTTP(S)_PROXY` pointing to an unreachable `127.0.0.1:9`, empty environment | 33 packages installed, exit 0; no tiktoken/regex/requests. `pip install --no-index tiktoken` in the same setup: `No matching distribution found` (nothing fetched) |
| d. offline frontend build | copy of `frontend/` (no node_modules), `npm ci --offline --cache supply/npm` with registry and proxies unreachable, `npm run build` | `added 92 packages`, `built in 305ms`, `dist/` produced |
| supply verification | `verify_supply.py /tmp/argus-20b/supply` (dev wheelhouse) | 125 ok (33 wheels, 92 npm packages from the npm cache), MISSING 4 (two base image tarballs and two framework snapshots, not in a dev wheelhouse), exit 1 |
| a. state on previous version | previous version on 127.0.0.1:18763; over HTTP: first admin with the setup token, analyst and approver accounts, `PUT /sources/src-1` (file export, opaque 31-row CSV), case, scope + approval, investigation launch; the in-process worker ran the pipeline (`complete`, 10/10 windows), discovery ranked a candidate, the analyst kept finding `fnd-d3468f61eebb04f30435` (confirmed, 1 event reference) | `VERIFY OK` (health 200, finding readable, listed under its case) |
| a. backups | `backup.py` while running, then after a clean stop (lease released: `instance_id NULL`) | both `schema_version 28, 4 files` (database + 3 config files); secret marker file in `secrets/` found 0 times in either archive |
| b. upgrade | `schema_check.py --db ... --migrations <new>` | `compatible (upgrade): 28 -> 30`, exit 0 |
| b. new version | new version on 127.0.0.1:18764, same root | migrated to 30 (`schema_version` rows 1–30); `VERIFY OK`, finding present; then a post-upgrade finding edit (version 2, 201) |
| c. guard: wrong image | `schema_check.py --db ... --migrations <previous>` | `INCOMPATIBLE: database schema 30 is newer than the image (28)`, exit 2 |
| c. guard: running | `restore.py` while the new version runs | `refused: ARGUS appears to be running (worker lease until ...)`, exit 2 |
| c. guard: unconfirmed | `restore.py` after stop, without `--replace-newer-schema` | `refused: ... schema 30, newer than the backup (28) ...`, exit 2 |
| c. rollback | `schema_check.py --backup ... --migrations <previous>` → `current`; `restore.py ... --replace-newer-schema` | `restored schema_version 28 ..., 4 files verified; replaced schema 30`; previous state kept in `.pre-restore-<UTC>/` |
| c. previous version again | previous version on 127.0.0.1:18763 | health 200, `VERIFY OK`, finding versions `[1]` (post-upgrade edit gone with the rollback, as expected), `schema_version` max 28, 28 rows |
| hazard | previous version started directly on a copy of the schema-30 database, no restore | started and reported healthy: nothing in the application refuses a newer schema. Hence the mandatory `schema_check.py` step |

Processes were stopped by PID after each step; no listeners remained on 18763–18765.

Not rehearsed here (site, with Docker): `docker build --network none`, `docker save/load` and sha256 of the image
tarball, `docker compose up -d` with a changed `ARGUS_VERSION`, container health check, file ownership as uid 10001,
the stdin variant of the tools, Windows. Record those results in the site validation record.
