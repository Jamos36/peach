# ARGUS supply directory map (manual placement)

ARGUS runs air-gapped. The operator supplies every package, image and data snapshot by hand. ARGUS
delivers this map and the inventory only: there is no automatic updater, per-plugin installer or
offline bundle builder.

- Inventory (what to supply, with hashes): `deploy/inventory/REQUIREMENTS_INVENTORY.md` and
  `deploy/inventory/inventory.json`.
- Register for non-package artifacts: `deploy/inventory/artifacts.toml` (Ops-owned).
- Lockfiles: `backend/uv.lock`, `frontend/package-lock.json` (after task 02A). Lead-owned.

## 1. Build host: supplied artifacts (read-only after verification)

| Path | Contents | Source of expected hash |
|---|---|---|
| `/opt/argus-supply/wheels/runtime/` | Python wheels installed into the image (scope `runtime`) | inventory `SHA-256` column (from `uv.lock`) |
| `/opt/argus-supply/wheels/optional/` | SQL driver wheels for the `postgres`, `mysql`, `mssql` extras, only if that adapter is enabled | inventory |
| `/opt/argus-supply/wheels/dev/` | pytest, ruff and their dependencies; build/test host only, never copied into the image | inventory |
| `/opt/argus-supply/npm/` | npm tarballs (`<scope>-<name>-<version>.tgz`) or an npm cache for `npm ci --offline` in the frontend build stage | `integrity` (sha512) in `package-lock.json` |
| `/opt/argus-supply/images/` | Base image tarballs for `docker load -i`: runtime `python:3.13-slim-trixie`, build stage `node:24-slim` | digest recorded in `artifacts.toml` by the operator |
| `/opt/argus-supply/debs/` | System packages, only for the `mssql` extra (unixODBC, ODBC driver) | `artifacts.toml` |
| `/opt/argus-supply/frameworks/attack/` | MITRE ATT&CK Enterprise STIX bundle, versioned file name | `artifacts.toml` (task 13A imports with checksum) |
| `/opt/argus-supply/frameworks/atlas/` | MITRE ATLAS data, versioned file name | `artifacts.toml` |
| `/opt/argus-supply/models/<model-name>/` | Optional local model weights; default is internal inference servers, so normally empty | `artifacts.toml` |

Base image tags are candidates. The target host architecture (amd64 or arm64; Windows or Linux
Docker) is an open site decision; the inventory records whether each wheel also exists for
linux aarch64.

## 2. Target host: runtime mounts (outside the image, survive container replacement)

Fixed by task 01A; details and host preparation in `docs/ops/deploy.md`.

| Container path | Host path (suggested) | Mode | Contents |
|---|---|---|---|
| `/var/argus/config/` | `/srv/argus/config/` | read-only | Site configuration (budgets, retention, sources, model routes). No production defaults ship in the image. |
| `/var/argus/secrets/` | `/srv/argus/secrets/` (mode 0750, files 0440, group 10001) | read-only | One file per secret, referenced by name in config; never stored in the database or image. |
| `/var/argus/findings/` | `/srv/argus/findings/` | read-write | Reserved; back it up with state. Findings and exports currently live in the database under `state/`. |
| `/var/argus/state/` | `/srv/argus/state/` | read-write | SQLite durable state (cases, findings, reports, alerts, audit). Back this up. |
| `/var/argus/scratch/` | tmpfs, `size=$ARGUS_SCRATCH_SIZE` (or a size-limited filesystem) | read-write | Per-job Polars/DuckDB spill; deleted on job completion, cancellation or recovery. Never backed up. |

Internal CA bundle and framework snapshots get mount paths when their tasks (20A, 13A, 07A)
add the matching settings.

## 3. Who verifies, and how

The operator who places an artifact verifies it before the build, and the Ops reviewer re-checks
the result before an image is accepted. Record the outcome (date, artifact, pass/fail) in the site
change record, not in this repository.

All at once (wheels, npm tarballs or npm cache, base image tarballs, framework snapshots; sha256 and size from
the inventory, exit 1 on anything missing, mismatched or without a recorded hash):

```bash
python3 deploy/supply/verify_supply.py /opt/argus-supply        # --optional: extras, models, debs; --json
```

The manual equivalents follow.

Wheels (expected value: inventory `SHA-256` column without the `sha256:` prefix):

```bash
cd /opt/argus-supply/wheels/runtime
sha256sum <wheel-file>.whl          # compare with the inventory
# or check every runtime wheel at once from the JSON inventory:
python3 - <<'EOF'
import hashlib, json, pathlib
inv = json.load(open("/path/to/ARGUS/deploy/inventory/inventory.json"))
for e in inv["entries"]:
    if e["ecosystem"] == "python" and e["scope"] == "runtime":
        p = pathlib.Path(e["placement"])
        got = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "MISSING"
        print("ok  " if "sha256:" + got == e["hash"] else "FAIL", p.name)
EOF
```

The image build (`Dockerfile`) enforces hashes: it runs
`pip install --no-index --require-hashes -r deploy/requirements-runtime.txt` (exported from `uv.lock`),
so a wheel that does not match the lock fails the build.

npm (after 02A): `npm ci --offline` verifies each tarball against `integrity` in
`package-lock.json`.

Base images:

```bash
sha256sum /opt/argus-supply/images/python-3.13-slim-trixie.tar   # record in artifacts.toml
docker load -i /opt/argus-supply/images/python-3.13-slim-trixie.tar
docker image inspect --format '{{.Id}} {{.Architecture}} {{json .RepoDigests}}' python:3.13-slim-trixie
```

Framework snapshots and models: `sha256sum <file>`, compare with the value published alongside the
supplied copy, then record version, sha256, size and license in `artifacts.toml`.

## 4. Regenerate the inventory

After any lockfile change, after 02A adds `frontend/package-lock.json`, or after recording a
verified artifact in `artifacts.toml`:

```bash
python deploy/inventory/generate_inventory.py      # Python 3.11+, stdlib only, no network
```

Licenses are read from installed package metadata in `backend/.venv` (run `cd backend && uv sync`,
including `--all-extras` to cover the optional SQL drivers). Anything without a target wheel,
hash or license is listed under "Missing or unverified artifacts"; resolve those before the build.
