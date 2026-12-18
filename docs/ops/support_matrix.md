# ARGUS support matrix (task 21B)

What has been checked, how, and what has not. Status words have fixed meanings:

| Status | Meaning |
|---|---|
| **verified (local)** | Exercised in development against a real instance of the component (for example a throwaway database server), with structural fixtures only. Not a site verification. |
| **tested (emulated)** | Covered by automated tests against a fake, mock transport or emulated API. The real product was never contacted. |
| **unverified** | Not exercised at all, or only its code paths compiled. Expected to work by design; no evidence. |
| **site_pending** | The roadmap task is implemented, but its acceptance needs a real source, model route, host or owner approval (D-011). See `progress.json`. |

No row below is verified at a site. Nothing here is verified against workplace data, a real source, a real model
route or the target Docker host. Record site results in the internal validation record (`VALIDATION.md`), never here.

Evidence references point to tests in `backend/tests/` and to `progress.json` task notes. Revisit this table when
a site check is recorded.

## 1. Host and runtime

| Component | Supported target | Status | Evidence / notes |
|---|---|---|---|
| Container image build (`deploy/build.sh`, `--network none`) | Docker Engine with BuildKit, linux/amd64 | **unverified** | The development sandbox cannot start containers (no mount privilege for the daemon). Static checks only: `test_ops_build.py` (Dockerfile, `.dockerignore`, compose). 01A, 20B `site_pending`. |
| Container run (`docker compose up -d`) | Docker Engine with compose v2 on Linux | **unverified** | Same reason. The same install and run steps were rehearsed at host level (virtualenv laid out like the image): `docs/ops/upgrade_rollback.md` section 7. |
| Host OS: Linux | x86_64 | **verified (local), host level only** | Application, worker, backup/restore/upgrade tools run directly on a Linux host (development environment: Linux 6.6 under WSL2). Not inside a container. |
| Host OS: Windows (Docker Desktop, WSL2 backend) | Linux image under WSL2 | **unverified** | Guidance in `deploy.md` section 6 and `upgrade_rollback.md` section 6. Windows containers are not supported. |
| CPU architecture arm64 / aarch64 | - | **unverified** | Images and wheels are built for linux/amd64. An arm64 host needs arm64 base images and wheels; the inventory flags wheels missing for aarch64 (`deploy/inventory/REQUIREMENTS_INVENTORY.md`). Target architecture is an open site decision. |
| Python | 3.13 (image: `python:3.13-slim-trixie`); `requires-python >= 3.12` | **verified (local)** on 3.13 | All backend tests run on CPython 3.13. 3.12 is allowed by `pyproject.toml` but not tested (D-002). |
| Host tools (`deploy/supply/verify_supply.py`, `deploy/tools/*.py`) | Python 3.9+ stdlib on the host, or the image's Python via stdin | **verified (local)** with 3.13 | `test_ops_backup.py`, `test_ops_supply.py`. Older Python versions not run. |
| Node.js (frontend build stage only) | 24 (`node:24-slim`) | **verified (local)** with Node 24 | `npm ci --offline` and `npm run build` rehearsed offline (20B). Node is not in the runtime image. |
| SQLite (durable state) | Python's bundled `sqlite3`, WAL mode, local filesystem | **verified (local)** | Not on network filesystems, NTFS bind mounts or `\\wsl$` shares (locking unreliable). |
| Scratch: tmpfs (compose default) or fixed-size filesystem | - | tmpfs **unverified** in a container; scratch quotas **tested** | `test_worker_scratch.py`. Disk-backed variant in `deploy.md` section 2 unverified. |

## 2. Browsers

| Component | Status | Evidence / notes |
|---|---|---|
| Frontend behaviour | **tested (emulated)** | `vitest` with `jsdom` (`cd frontend && npm test`). jsdom is not a browser: no layout, rendering, real storage quotas or BroadcastChannel across real windows. |
| Real browsers (Chromium, Firefox, Edge, Safari) | **unverified** | No browser matrix was run. Some screens were opened on a local development server during development (10A live check); that is not a browser verification and recorded no browser versions. The site browser check is part of `docs/validation/pilot_procedure.md`. |
| Accessibility (contrast) | **tested** from CSS tokens only | 02C: AA contrast computed from theme tokens, not measured in a browser or with assistive technology. |

## 3. Source connectors

Every connector is `site_pending`: no real source has been reconciled (03A-03E, 04D). Per-connector site
procedures: `docs/sources/*.md`, `docs/validation/coverage_conformance.md`.

| Connector (module) | Status | Evidence / notes |
|---|---|---|
| File export CSV / JSON / JSONL (`file_export`) | **verified (local)** with tiny structural files | `test_adapters_file_export_*.py`; live run on a local server (10A). No real authorized export reconciled. |
| Elasticsearch (`elastic`) | **tested (emulated)** | Fake cluster only (`test_adapters_elastic.py`). No real cluster contacted. |
| OpenSearch (`elastic`) | **tested (emulated)** | Same adapter and fake; no real OpenSearch contacted. |
| Splunk (`splunk`) | **tested (emulated)** | Fake REST API only (`test_adapters_splunk.py`). |
| SQL: PostgreSQL (`sql`, `postgres` extra) | **verified (local)** against a throwaway PostgreSQL 17.12 server with opaque rows | `test_adapters_sql_integration.py` (run with DSNs). Driver not in the runtime image (section 6). No site view checked. |
| SQL: MySQL (`sql`, `mysql` extra) | **verified (local)** against a throwaway MySQL 8.4.13 server with opaque rows | Same. |
| SQL: SQL Server (`sql`, `mssql` extra) | **unverified** | `pyodbc` could not load (`libodbc.so.2` missing). Unit tests cover SQL text and connection string only. Internal-CA trust for SQL Server is not solved (`security_configuration.md` section 3). |
| Internal REST (`rest`) | **tested (emulated)** | Mock transport only (`test_adapters_rest.py`). Each site connector needs its own check. |
| Identity directory (`subject_identity: directory`) | **not available** | No directory provider is wired (`app.state.identity_directory` is `None`); sources using it answer `directory_unavailable`. Use `direct`. |

Known connector gaps are encoded as strict xfails in `backend/tests/contract/test_coverage_conformance.py`
(Splunk/REST/file retention floors; SQL/file unauthorized states; ES/Splunk renamed subject field).

## 4. Model providers

| Provider kind | Status | Evidence / notes |
|---|---|---|
| OpenAI-compatible endpoint (`openai_compatible`) | **tested (emulated)** | Pydantic AI over the egress-checked HTTP client, against mock transports and `TestModel` / `FunctionModel` (`test_inference_*.py`). No real internal model server contacted (07A, 07B `site_pending`). Tool calling and structured output on a real model are unverified. |
| Configurable REST provider (`rest`) | **tested (emulated)** | Mock transport only. |
| Embedding (`discovery.embedding`) | **not available** | No embedding client exists; semantic retrieval reports unavailable. |
| Local model weights | **not supported** | The supply map reserves a directory; nothing loads weights. |

## 5. Report formats

| Format | Status | Evidence / notes |
|---|---|---|
| Markdown, HTML, CSV, JSON | **tested** | Deterministic renderers, hashes re-verified per export (`test_reports_render.py`, `test_reports_formats.py`). HTML not opened in a real browser. |
| PDF (text-only, Latin-1, D-017) | **tested**, **unverified in real viewers** | Generated with the standard library. Not opened in a real PDF reader. Non-Latin-1 characters are written as `[U+XXXX]`. |
| DOCX, XLSX (D-017) | **tested**, **unverified in real office software** | Uncompressed ZIP, fixed timestamps. Not opened in Microsoft Office, LibreOffice or any other office suite (17C). |

## 6. Optional packages and supplied data

| Item | Status | Notes |
|---|---|---|
| SQL drivers `psycopg`, `pymysql`, `pyodbc` | **not in the runtime image** | Optional extras (D-005). Until a site build adds them, SQL sources answer `driver_unavailable`, and the `sql` module's probe may report it absent. |
| MITRE ATT&CK / ATLAS snapshots | **unverified** | Offline STIX import tested with structural bundles (`test_frameworks_catalog.py`). No real snapshot imported (13A `site_pending`). ATLAS YAML needs PyYAML, which is not supplied. Admin import API `POST /api/v1/frameworks/import` from the read-only supply mount (`test_frameworks_import_api.py`); compose mounts unverified in a container. |
| Base image tarballs, npm cache | **unverified** at a site | `verify_supply.py` checks hashes; base image digests must be recorded by the operator (`artifacts.toml`). |
| Internal CA bundle | **unverified** | Behaviour tested with generated certificates; no site CA. |
| Enterprise authentication | **not available** | Local accounts only (P-005). |
| Outbound proxy | **not supported** | Proxy environment variables are ignored by design (`security_configuration.md` section 4). |

## 7. Scale

Nothing about capacity is verified. Performance reports record measured values per run (`docs/perf/measurement.md`);
tuning knobs have no production values (`docs/perf/tuning.md`). Team size targets (1-5 analysts, at most 20) and
subject counts beyond the pilot are not measured. Record capacity only from measured site runs (22A).
