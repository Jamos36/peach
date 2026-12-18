# ARGUS deployment runbook (task 01A)

One application image, built on the operator's build host from supplied packages only, run on one Docker
host with all state in host mounts. There is no automatic updater: images are replaced by hand.

Files: `Dockerfile` and `.dockerignore` (repo root), `compose.yaml` (repo root), `deploy/build.sh`,
`deploy/requirements-runtime.txt` (hash-pinned export of `backend/uv.lock`).

## 1. Build (build host, no public network needed)

1. Place supplied artifacts as in `docs/ops/supply_directory_map.md` and verify their hashes there:
   - `/opt/argus-supply/wheels/runtime/` runtime wheels (linux x86_64, CPython 3.13);
   - `/opt/argus-supply/npm/` an npm cache directory that satisfies `npm ci --offline` for
     `frontend/package-lock.json`;
   - base images: `docker load -i /opt/argus-supply/images/python-3.13-slim-trixie.tar` and
     `docker load -i /opt/argus-supply/images/node-24-slim.tar`.
2. Build: `deploy/build.sh /opt/argus-supply` (wraps `docker build --build-context supply=...`). To prove
   no download happens, run `ARGUS_BUILD_FLAGS="--network none" deploy/build.sh /opt/argus-supply`.

What the build enforces:
- Python packages: `pip install --no-index --require-hashes --only-binary=:all:` against
  `deploy/requirements-runtime.txt`; a wheel that is missing or does not match `uv.lock` fails the build.
- npm packages: `npm ci --offline`; tarball `integrity` is checked against `package-lock.json`.
- The build context is an allowlist (`.dockerignore`): backend sources, `pyproject.toml`, frontend sources,
  the requirements export and the inventory. `.claude/`, `.git`, tests, docs, `.venv`, `node_modules`,
  supply caches, `*.sqlite`, `.env` never enter the context.
- `python -m argus.evaluation.hygiene` runs on the context in the builder; any finding fails the build.
- The runtime stage has no compilers, no pip, no curl; it runs as uid/gid 10001 (`argus`).
- Labels: `org.opencontainers.image.version` (from `backend/pyproject.toml`) and
  `org.argus.inventory.sha256` (sha256 of `deploy/inventory/inventory.json`, also copied to
  `/opt/argus/inventory.json` in the image). Check with
  `docker image inspect argus:<version> --format '{{json .Config.Labels}}'`.

After a lockfile change: `cd backend && uv export --frozen --no-dev --no-emit-project --no-header > ../deploy/requirements-runtime.txt`
and regenerate the inventory (`python deploy/inventory/generate_inventory.py`). `backend/tests/test_ops_build.py`
fails while the export is stale.

Transfer to the target host when building elsewhere: `docker save argus:<version> -o argus-<version>.tar`,
copy, `sha256sum` on both sides, `docker load -i argus-<version>.tar`.

Development machines only: `deploy/supply/fetch_dev_wheelhouse.sh` fills `/tmp/argus-supply` from public
indexes so the build can be exercised on a connected machine. It is not part of the product and never runs
on the site.

## 2. Mounts

| Container path | Host path (compose: `$ARGUS_HOST_ROOT/...`) | Mode | Contents |
|---|---|---|---|
| `/var/argus/config` | `config/` | read-only | Site configuration. No production defaults ship in the image. |
| `/var/argus/secrets` | `secrets/` (dir 0750, files 0440, group 10001) | read-only | One file per secret, referenced by name. |
| `/var/argus/findings` | `findings/` | read-write, uid 10001 | Reserved; back up with `state/`. Current code keeps findings, report versions and exports in the database (`state/`; D-016 re-renders exports per download) and writes nothing here. |
| `/var/argus/state` | `state/` | read-write, uid 10001 | SQLite durable state (`argus.sqlite3`) and the resume-cursor signing key (`cursor.key`, 0600, created on first use; replacing it invalidates open cursors). Back up together with `findings/`. |
| `/var/argus/imports` (`ARGUS_IMPORT_DIR`, set by compose) | `imports/` | read-only | Designated file exports. A `file_export` source path must resolve (symlinks followed) to a regular file inside this directory; while unset, file export sources are refused (`import_dir_unset`). |
| `/var/argus/frameworks-supply` (`ARGUS_FRAMEWORKS_IMPORT_DIR`, set by compose) | `frameworks-supply/` | read-only | Supplied ATT&CK/ATLAS snapshot files (copied from the supply directory, `supply_directory_map.md`). `POST /api/v1/frameworks/import` reads only inside it. Imported catalogs go to `state/frameworks/` (`ARGUS_FRAMEWORKS_DIR`, set by compose). May stay empty. |
| `/var/argus/scratch` | none (tmpfs, `size=$ARGUS_SCRATCH_SIZE`) | read-write, uid 10001 | Per-job spill; deleted after each job. Never backed up. |
| `/tmp` | none (tmpfs 64m) | read-write | Python temp files. The root filesystem is read-only. |

Prepare the host once:

```bash
sudo mkdir -p /srv/argus/{config,secrets,imports,frameworks-supply,findings,state}
sudo chown 10001:10001 /srv/argus/findings /srv/argus/state
sudo chgrp 10001 /srv/argus/secrets && sudo chmod 0750 /srv/argus/secrets
```

Scratch: compose bounds scratch with a memory-backed tmpfs, so `ARGUS_SCRATCH_SIZE` counts against host
RAM. For a larger disk-backed bound, replace the tmpfs line with a bind mount of a fixed-size filesystem,
e.g. a loop file (`truncate -s 50G scratch.img && mkfs.ext4 scratch.img && mount -o loop scratch.img
/srv/argus/scratch`) or an XFS project quota, owned by uid 10001.

The worker enforces its own quotas inside that bound: `ARGUS_SCRATCH_QUOTA_BYTES` (per job) and
`ARGUS_SCRATCH_TOTAL_BYTES` (all jobs). Both are site budgets with no shipped default; compose refuses to
start without them, and the worker leaves scratch-using jobs paused (`scratch_quota_unset`) while unset.

Security settings (secret files and rotation, internal CA, egress allowlist syntax, proxies, sign-in, role
matrix, failure codes): `docs/ops/security_configuration.md`. Compose sets `ARGUS_ALERTS_PRODUCTION_ENABLED:
"false"` explicitly (D-014) and passes `ARGUS_EGRESS_ALLOWLIST` / `ARGUS_EGRESS_HTTP_ALLOWLIST` from the host
environment (default `[]`, deny all). `ARGUS_CA_BUNDLE` is a commented line: put the PEM in `config/` and uncomment;
an empty value is treated as unset.

## 3. Run

```bash
export ARGUS_HOST_ROOT=/srv/argus ARGUS_SCRATCH_SIZE=4g ARGUS_VERSION=0.1.0
export ARGUS_SCRATCH_QUOTA_BYTES=<per-job bytes> ARGUS_SCRATCH_TOTAL_BYTES=<total bytes>   # site budgets
docker compose up -d
docker compose ps                    # STATUS shows (healthy) once /api/v1/health answers 200
```

The port binds to `127.0.0.1:8000` by default; set `ARGUS_BIND` to an intranet address (behind the site's
TLS reverse proxy) to serve analysts. First admin: setup accepts only loopback clients that present the
one-time setup token. While no admin exists, every start writes a fresh token to
`/var/argus/state/setup-token` (mode 0600; the log names the path, never the value) and setup deletes it once
the admin exists. Read it with

```bash
docker compose exec argus cat /var/argus/state/setup-token
```

and create the admin from inside the container (the script reads the token file itself):

```bash
docker compose exec argus python -c "import json, urllib.request as u; print(u.build_opener(u.ProxyHandler({})).open(u.Request('http://127.0.0.1:8000/api/v1/setup/admin', data=json.dumps({'username': input('user: '), 'password': __import__('getpass').getpass(), 'setup_token': open('/var/argus/state/setup-token').read().strip()}).encode(), headers={'Content-Type': 'application/json'})).status)"
```

The setup page in a browser on the server host asks for the same token. A wrong or missing token is refused
with `setup_token_invalid`.

Sign-in is throttled: after `ARGUS_LOGIN_MAX_FAILURES_USER` (5) failures for one username or
`ARGUS_LOGIN_MAX_FAILURES_CLIENT` (20) from one client address, logins answer 429 `login_throttled` with
`Retry-After`, starting at 1 s and doubling up to 15 min. These are engineering safety values, not site policy.
Behind the reverse proxy every client has the proxy's address unless uvicorn trusts its forwarded headers
(`FORWARDED_ALLOW_IPS=<proxy address>`); otherwise the per-client limit applies to all users together.

Equivalent without compose (e.g. for checks): `docker run -d --name argus --read-only --cap-drop ALL
--security-opt no-new-privileges --network none --tmpfs /tmp:size=64m --tmpfs
/var/argus/scratch:size=4g,uid=10001,gid=10001,mode=0700 -v $ROOT/config:/var/argus/config:ro -v
$ROOT/secrets:/var/argus/secrets:ro -v $ROOT/findings:/var/argus/findings -v $ROOT/state:/var/argus/state
argus:0.1.0`.

## 4. Egress

Three layers, all deny by default:
1. Application: every adapter and model client goes through the `ARGUS_EGRESS_ALLOWLIST` (empty = deny all).
   List exact internal hosts there (JSON list), optionally with a port (`"search.corp.internal:9200"`); an entry
   without a port allows any port on that host. TLS trusts `ARGUS_CA_BUNDLE` (the internal CA) when set.
   `HTTP(S)_PROXY` variables are ignored by design; full syntax and proxy notes in `security_configuration.md`.
2. Container network: the compose bridge `argus0` has NAT disabled, so container traffic cannot reach any
   network beyond the host by default, while published ports keep working. (`internal: true` is not used:
   Docker does not publish ports for containers attached only to an internal network.)
3. Host firewall (Linux): to reach approved internal sources and model servers, either route the bridge
   subnet on the intranet or enable masquerade for the bridge, and in both cases restrict forwarding:

```bash
iptables -I DOCKER-USER -i argus0 ! -o argus0 -j DROP
iptables -I DOCKER-USER -i argus0 -d <internal-source-cidr> -j ACCEPT     # one per approved destination
iptables -I DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
```

Check from inside the container that an unapproved destination fails:
`docker compose exec argus python -c "import socket; socket.create_connection(('203.0.113.10', 443), timeout=3)"`
must raise an error. Replace `203.0.113.10` with an address the host itself can reach but that is not approved,
otherwise the check proves nothing.

## 5. Update, rollback, backup (manual)

Full procedure, tools and the 20B rehearsal record: `docs/ops/upgrade_rollback.md`. In short:

1. Verify the supply (`deploy/supply/verify_supply.py`), build offline, load the new image under a new tag and keep
   the previous image loaded.
2. `docker compose stop`, back up with `deploy/tools/backup.py` (database through the SQLite backup API, findings,
   config; never secrets), check with `deploy/tools/schema_check.py`, then `ARGUS_VERSION=<new-tag> docker compose
   up -d`. Migrations are forward-only and run at start.
3. Rollback: stop, `deploy/tools/restore.py <pre-upgrade backup> --replace-newer-schema`, start the previous tag.
   An older image does not refuse a newer database on its own; `schema_check.py` must say compatible first.

Never `docker compose down -v` with named volumes added later; bind mounts are not removed by compose.

## 6. Host notes

- Linux (reference): Docker Engine with compose v2. Everything above applies as written.
- Windows: Docker Desktop with the WSL2 backend runs this Linux image unchanged; Windows containers are not
  supported. Put `ARGUS_HOST_ROOT` on the WSL2 filesystem (e.g. `\\wsl$\...` or a path inside the distro),
  not on `C:\`: NTFS bind mounts ignore uid 10001 ownership and are slow for SQLite. The `DOCKER-USER`
  rules apply inside the Docker Desktop VM and are not persistent; on Windows rely on the application
  allowlist, the no-NAT bridge and the Windows host firewall. Not tested on Windows.
- CPU architecture: images and wheels are built for linux/amd64. An arm64 host needs arm64 base images
  and wheels (the inventory flags wheels missing for aarch64). The target host is an open site decision.

## 7. Verification status

Container-level checks (build with `--network none`, run with egress denied, recreate and confirm config and
findings survive) are recorded per site in the internal validation record. The development sandbox used for
01A could not start containers (no mount privilege for the Docker daemon); see the 01A handoff for the
host-level rehearsal of the same build steps.
