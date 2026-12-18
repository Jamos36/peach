# ARGUS recovery runbook (task 21B)

Symptom, diagnosis, action. Codes are the exact strings ARGUS returns or stores (`error_code` of a job, `code` of an
error envelope `{"code", "message", "detail"}`). Commands assume `ARGUS_HOST_ROOT=/srv/argus`, compose in the
repository root, backups in `/backup/argus`. Companion documents: `operator_guide.md`, `deploy.md`,
`security_configuration.md` (section 8: full failure-code table), `upgrade_rollback.md`.

Status: procedures are derived from the code and exercised by local tests and the 20B host-level rehearsal; none
was run in a container or at a site. Steps marked **break-glass** write to the database outside the application,
are not audited by ARGUS and are not covered by tests: use them only with a site change record.

Ground rules:

- Never delete `argus.sqlite3-wal` or `-shm`, never copy the database file while ARGUS runs (use `backup.py`), never
  open the live database with a writing tool while ARGUS runs.
- Back up before any destructive step: `python3 deploy/tools/backup.py --root /srv/argus --out /backup/argus
  --app-version <tag>` (consistent while running).
- Admins cannot read case content and cannot resume runs: resuming, raising budgets and pausing runs is done by an
  analyst who is a member of the run's case.

## Read-only diagnosis helpers

```bash
docker compose ps                                   # (healthy) / restarting / exited
docker compose logs --since 1h argus                # codes and event names only; see note below
curl -s http://127.0.0.1:8000/api/v1/health         # 200 when the API is up
```

With a session (`Authorization: Bearer <token>` from `POST /api/v1/auth/login`):

| Call | Who | Shows |
|---|---|---|
| `GET /api/v1/settings/sources` | admin | per source: configuration checks (allowlist, trust, secret) and the last connection test result |
| `GET /api/v1/settings/diagnostics` | admin | app version, `schema_version` / `schema_expected`, mounts (exists, readable, writable), allowlist counts, CA state, module status counts |
| `GET /api/v1/sources/status` | analyst or admin (`sources.read`) | per source: state, module status, last success / failure code, affected analyses; active investigations for analysts only |
| `GET /api/v1/inference/status` | any user | inference module status; per task: configured route, fallback, last probe outcome |
| `GET /api/v1/modules` | any user | module status, hidden UI routes, unavailable analyses |
| `GET /api/v1/investigations/{id}/control` | case member | job `state`, `error_code`, pause/cancel requested |
| `GET /api/v1/rollout` | admin, analyst, approver | production flag, global ceiling and pause, per-rule state, open warnings |

Worker lease (read-only, safe while running):

```bash
docker compose exec argus python -c "import sqlite3; c = sqlite3.connect('file:/var/argus/state/argus.sqlite3?mode=ro', uri=True); print(c.execute('SELECT instance_id, heartbeat_at, lease_expires_at FROM worker_lease').fetchall()); print(c.execute('SELECT state, error_code, count(*) FROM jobs GROUP BY 1, 2').fetchall())"
```

Logs: `argus.*` events from INFO up are printed one per line with their whitelisted fields, e.g.
`job.finished job_id=... state=failed error_code=runner_error`, `worker.loop_error error_type=...` (operator guide
section 14). Exception messages and tracebacks are never printed.

## 1. Worker stuck or lease problems

| Symptom | Diagnosis | Action |
|---|---|---|
| Runs stay `queued` | Lease query: `instance_id` empty or `lease_expires_at` in the past while the container runs; or a second ARGUS process (another container, `python -m argus.worker`) holds the lease. Logs show `worker.loop_error` repeatedly. | Make sure only one deployment uses the state directory. `docker compose restart argus`. A new process waits until the old lease expires (`ARGUS_WORKER_LEASE_SECONDS`, default 30 s), then recovers and claims. With `ARGUS_WORKER_IN_PROCESS=false`, check the separate worker process is running. |
| A run stays `running` with no progress after a crash or kill | Lease query shows a stale `lease_expires_at`, or the container restarted. | Nothing to edit. On the next start the worker takes the lease and moves every run left `running` to `paused` with `worker_interrupted` (or `cancelled` if a cancel was requested), removing its scratch. The analyst resumes (`POST /investigations/{id}/resume`); committed windows are skipped. |
| Run paused right after a planned restart | `error_code` `worker_stopped` | Graceful stop: the run paused at its window boundary. Resume. Compose's default stop timeout (10 s) may be shorter than a window; for planned maintenance use `docker compose stop -t 60` (site choice) so runs pause cleanly instead of being recovered as `worker_interrupted`. |
| Run paused, `runner_unavailable` | No runner for the job kind in this image. | Use the image that created the run, or relaunch. |
| Run `failed`, `runner_error` | Logs show `job.runner_error` (type name only). Often scratch filesystem full (section 6) or a source error not mapped to a code. | Fix the cause; the analyst may resume a failed run (`resume` accepts `paused`, `partial`, `failed`). |

## 2. Run paused or stopped with a code

Read `error_code` from the run control view (`GET /investigations/{id}/control`) or the investigations list. After
the cause is fixed the **analyst resumes** the run; resume skips committed windows and never resets spent budgets.

| `error_code` | Job state | Meaning | Action |
|---|---|---|---|
| `scratch_quota_unset` | paused (never started) | `ARGUS_SCRATCH_QUOTA_BYTES` / `ARGUS_SCRATCH_TOTAL_BYTES` unset. | Set both (inside `ARGUS_SCRATCH_SIZE`), `docker compose up -d`, resume. |
| `scratch_quota_exceeded` | paused | Measured scratch over the per-job (`scope job`) or total (`scope total`) quota; the reason text gives measured bytes and the limit. DuckDB temp files are bounded by the remaining job quota. | Raise the quota within the scratch filesystem size (site budget), or narrow the run. Resume. |
| `memory_limit` | paused | DuckDB ran out of memory aggregating a spilled window under `ARGUS_PIPELINE_MEMORY_BYTES`. | Raise `ARGUS_PIPELINE_MEMORY_BYTES` within the container's memory (site budget), restart, resume. |
| `pipeline_limits_unset` | paused | `ARGUS_PIPELINE_MEMORY_BYTES` / `ARGUS_PIPELINE_BATCH_ROWS` unset. | Set both, restart, resume. |
| `budget_exhausted` | partial (paused if no window was committed) | A per-run source budget (queries or transfer per source, rows) is spent; remaining windows are listed as not examined. | Analyst raises the budget (`PATCH /investigations/{id}/budgets`, raise-only, audited) and resumes, or accepts the partial result. |
| `inference_budget_exhausted` | partial | The run's token or model-request budget is spent during the background review. On-demand model calls answer `409 inference_budget_exhausted`. | Analyst raises `max_tokens` / `max_model_requests` and resumes; or reviews without the model. |
| `analyst_paused` | paused | An analyst paused the run (`POST /investigations/{id}/pause`). | None; resume when wanted. |
| `worker_interrupted` | paused | Worker died or was killed while the run was running; recovered at next start. | Resume. |
| `worker_stopped` | paused | Worker shut down gracefully during the run. | Resume. |

## 3. Source disconnected or refusing

| Symptom | Diagnosis | Action |
|---|---|---|
| `/sources/status` shows a failure; connection test fails | Failure `code` from the test or status: `egress_denied`, `secret_missing` / `secret_unavailable`, `unauthorized`, `timeout`, `connection_failed`, `transport_error`, `tls_required`, `connect_failed`, `query_failed`, `driver_unavailable`, `definition_*`, `import_dir_unset`, `path_outside_import_dir`, `file_unavailable` (meanings: `security_configuration.md` section 8) | Fix the named cause (allowlist entry, secret file, account grants, CA, definition), then `POST /api/v1/sources/{id}/test`. |
| Status `unavailable`, `module_status` not `available` | Source module disabled or absent (`module_unavailable`). | Enable the module (operator guide section 8) or install the driver (SQL). |
| Runs show gaps for the outage | Windows that failed are recorded as gaps (never as zero activity); see the run's coverage and reconciliation. | After the source is back, launch a run over the affected period inside the approved scope; compare with `GET /reconciliation/compare` if needed. |
| Evidence links show `source_expired` / `source_removed` | Records aged out of the source or were removed. | Expected; preserved excerpts (D-015) are the only copy ARGUS keeps. |

## 4. Model unavailable

| Symptom | Diagnosis | Action |
|---|---|---|
| Review, challenge, mapping, summary, plan or ask shows `unavailable` | `GET /inference/status`: task `not_configured` (`route_not_configured`), `ambiguous` (`route_ambiguous`), last probe failure; or inference module not `available`. | Assign exactly one provider per task; enable `inference`; run `POST /settings/models/{id}/test`. |
| Probe or call fails with `trust_not_configured`, `egress_denied`, `secret_missing`, `endpoint_redirect`, `unauthorized` | Policy or configuration failure; **never falls back**. | Fix CA (`ARGUS_CA_BUNDLE`), allowlist, secret, final URL. |
| `timeout`, `connection_failed`, `unavailable` | Availability failure. The approved fallback (if any) was tried. Background review of the run is deferred (`discovery.review_deferred`); the run outcome is unchanged. | Restore the endpoint; reviews can be requested on demand later, or resume the run. |
| `data_class_not_allowed` | The route is not approved for the request's data class; refused before any I/O. | Expected policy outcome. Changing it is a site approval (operator guide 9.3). |
| `inference_limits_unset` | Background call on a provider without `max_concurrent` and `max_queued`. | Set both on the provider. |
| `inference_queue_full`, `inference_busy` | Limits reached. | Retry later or raise limits. |

## 5. Database locked

Symptoms: API answers `500 internal_error`; logs show `request.unhandled_error` or `worker.loop_error`; the
`OperationalError` behind it is "database is locked" (connections wait up to 30 s for a lock first).

Diagnosis: another process holds a write lock on `state/argus.sqlite3`: a second ARGUS container or worker on
the same state, an operator tool writing to the file, or a filesystem whose locking does not work (network share,
NTFS bind mount, `\\wsl$`; `deploy.md` section 6).

Action: stop the other writer; keep exactly one deployment per state directory; move the state to a local Linux
filesystem if needed (stop, `backup.py`, `restore.py` onto the new root). The worker retries after each poll
interval on its own; failed API requests can be repeated (launches are idempotent by `Idempotency-Key`).

## 6. Disk full

| Where | Symptom | Action |
|---|---|---|
| `state/` | `500 internal_error` on writes, `worker.loop_error`; `diagnostics` may still answer | Free or extend the filesystem. Do not delete database, `-wal` or `-shm` files. Shorten retention for new rows (operator guide section 10; existing rows keep their expiry). Then `docker compose restart argus`. |
| scratch (tmpfs `ARGUS_SCRATCH_SIZE`) | Runs `paused` `scratch_quota_exceeded`, or `failed` `runner_error` when the filesystem fills before the quota | Keep `ARGUS_SCRATCH_TOTAL_BYTES` below the scratch size. Scratch of every run is removed at its end and at worker start. tmpfs counts against host RAM. |
| `/tmp` (tmpfs 64 MB) | Unexpected `runner_error` | Raise the tmpfs size in an override (site change). |
| Backup target | `backup.py` exits 1 | Free space; `backup.py` refuses an `--out` inside `--root`. |

## 7. Application does not start

| Symptom in `docker compose logs` | Cause | Action |
|---|---|---|
| `SchemaTooNew: database schema N is newer than this build's M` (container restarts in a loop) | Older image started on a database migrated by a newer image. | `docker compose stop`. Either start the image whose schema matches (`ARGUS_VERSION=<newer-tag> docker compose up -d`), or roll back the data: section 9. Confirm with `python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --image-schema <M>`. Images built before the guard do not refuse: always run `schema_check.py` after an image change. |
| `ValueError: unknown modules enabled: [...]` | Typo or retired id in `ARGUS_ENABLED_MODULES`. | Use ids from operator guide section 8. |
| Settings validation error naming an `ARGUS_*` variable | Malformed value (e.g. a JSON list written without quotes). | Fix the variable. |
| compose refuses: `set ARGUS_...` | Required variable missing. | Set it (operator guide section 3). |
| Permission denied on `/var/argus/state` | Host directories not owned by uid 10001. | `sudo chown -R 10001:10001 /srv/argus/state /srv/argus/findings`. |

A configuration file that is invalid or not approved does not stop the start: the feature reports `config_unset`
and the log names the file label (`<label> configuration invalid` / `not approved`).

## 8. Restore from backup

Full procedure: `upgrade_rollback.md` sections 4-5.

```bash
docker compose stop
python3 deploy/tools/schema_check.py --backup /backup/argus/argus-backup-<stamp>-schema<N>.tar.gz --image-schema <image schema>
python3 deploy/tools/restore.py /backup/argus/argus-backup-<stamp>-schema<N>.tar.gz --root /srv/argus [--replace-newer-schema]
docker compose up -d && docker compose ps
```

`restore.py` exit codes: 0 restored, 1 error, 2 refused (ARGUS still running: worker lease live; or the current
database is newer and `--replace-newer-schema` was not given). Replaced state is kept in
`/srv/argus/.pre-restore-<UTC>/`. On a new host re-create `secrets/` from the site secret store; `cursor.key` is
not in backups (section 11). Everything written after the backup is gone from the live database.

## 9. Roll back the image

```bash
docker compose stop
python3 deploy/tools/schema_check.py --db /srv/argus/state/argus.sqlite3 --image-schema <old image schema>
#   INCOMPATIBLE: the new image migrated forward -> restore the pre-upgrade backup (section 8, --replace-newer-schema)
ARGUS_VERSION=<old-tag> docker compose up -d
```

Migrations are forward-only; there are no down-migrations. Details and rehearsal: `upgrade_rollback.md` section 4.

## 10. Setup token lost, first admin not created

Applies only while no admin exists (every API answers `503 setup_required`). Every start writes a fresh token:

```bash
docker compose restart argus
docker compose exec argus cat /var/argus/state/setup-token
```

Then create the admin as in `deploy.md` section 3. `setup_token_invalid` means the token does not match the current
file (an older token after a restart); `setup_local_only` means the request did not come from a loopback client:
run it with `docker compose exec`. Once an admin exists setup is closed (`409 already_configured`) and the token
file is deleted.

## 11. Admin locked out

| Symptom | Cause | Action |
|---|---|---|
| `429 login_throttled` with `Retry-After` | Failures for that username (`ARGUS_LOGIN_MAX_FAILURES_USER`, 5) or from that client address (`_CLIENT`, 20). The lock starts at 1 s and doubles per further failure up to 15 min; the counters live in the database and survive restarts. | Stop retrying and wait `Retry-After`; each further failure extends the lock. Behind a reverse proxy without `FORWARDED_ALLOW_IPS`, all users share the proxy's client counter: set `FORWARDED_ALLOW_IPS=<proxy address>` (never `*`). |
| `401 invalid_credentials` and the password is lost, or the account is disabled | A forgotten password, or an admin disabled the account (same answer, by design; audit shows `login` / `disabled`). | Another admin resets the password (`POST /api/v1/admin/users/{id}/password`, one-time; operator guide section 6) or enables the account. Keep two admin accounts. **Break-glass** (no admin can sign in): create a new admin account with ARGUS stopped, record it in the change record, then disable the old account. |
| `403 password_change_required` | The account signed in with a one-time password from an admin reset. | The user chooses a new password (the sign-in page asks; `POST /api/v1/auth/password`). |

Break-glass admin creation (bash; unaudited by ARGUS; `create_user` does not enforce the 12-character minimum, so
choose at least 12; the same Python statements were checked against a host-level database, not in a container):

```bash
docker compose stop
docker compose run --rm --no-deps argus python -c $'from pathlib import Path\nimport getpass\nfrom argus.db import Database\nfrom argus.auth import create_user\nwith Database(Path("/var/argus/state/argus.sqlite3")).transaction() as conn:\n    create_user(conn, input("new admin user: "), getpass.getpass(), {"admin"})\nprint("created")'
docker compose up -d
```

## 12. Resume-cursor key (`state/cursor.key`) lost or replaced

`cursor.key` (32 random bytes, 0600) signs resume cursors and keys evidence fingerprints. It is not in backups; a
missing file is re-created on first use. A file shorter than 32 bytes is refused (`OSError`): requests that sign or
check cursors then fail with `500 internal_error`; remove the damaged file so a new key is created.

Effect of a new key (by code reading):

- Event explorer and command pages opened before the change answer `409 cursor_invalid`: reload from the first page.
- Evidence refresh digests held by an open browser no longer match: references show `changed` until the page is
  reloaded and refreshed again.
- A run in the middle of a source window may fail that window; the run is resumed by the analyst. Committed
  windows are checkpointed without signatures, so a resume does not need the old key. (`security_configuration.md`
  says to restart the run from its beginning; a resume is sufficient for runs, a restart is needed only for
  client-held cursors.)

## 13. Rule publisher paused or global pause

| Symptom | Diagnosis | Action |
|---|---|---|
| A rule shows `paused`; one open operational warning | `GET /rollout` or `/rollout/rules/{id}`: the rule's daily ceiling was reached or its forecast exceeded the budget. Further matches are counted as suppressed (`paused`), never queued. | Review the warning, acknowledge it (`POST /rollout/warnings/{id}/acknowledge`). An **approver** resumes (`POST /rollout/rules/{id}/resume`) or deactivates / rolls back. Paused rules never catch up later. |
| All rules paused (`global_control` paused) | Global ceiling `ARGUS_ALERTS_RULE_DAILY_CEILING` reached, or someone paused globally. | Approver resumes (`POST /rollout/resume`) after review. |
| Stop all rule alerts now | Any admin, analyst or approver: `POST /api/v1/rollout/pause` with `{"reason": "..."}`. | Global pause applies to every activated rule. Disabling `alerts` (restart) also stops rollout inside jobs; disabling `rules` stops shadow evaluation too (operator guide section 8). |
| Rule alerts never appear | Suppressed reasons per rule and day: `test_run`, `production_disabled`, `global_paused`, `paused`, `out_of_scope`, `global_ceiling_unset`, `rule_ceiling`, `global_ceiling`, `refused`. | Expected while publication is off (D-014) or the global ceiling is unset (D-020). |

## 14. Isolation release gate fails (release blocked)

The 20C gate decides whether a build may be released (`docs/validation/isolation_release_gate.md`).

```bash
cd backend && uv run pytest tests/contract/test_isolation_release_gate.py -rxX
cd frontend && npm test -- src/test/workspace.test.tsx src/test/assistant.test.tsx src/test/auth.test.tsx
```

Pass only with 0 failed, 0 xpassed, no `20C-D` xfail listed, the frontend storage tests passing and the memory
isolation check recorded. Anything else: **do not deploy the build**; keep the current image running, record the
failing test ids (never record contents) and route each defect to its owning role through the lead. If the failed
build is already deployed, roll back (section 9) and check the release record for the last passing build.

## 15. After any recovery

- `GET /api/v1/settings/diagnostics`: schema matches, mounts writable, expected modules.
- Sign in, open an existing case and a retained finding.
- `GET /api/v1/sources/status`, `GET /api/v1/inference/status`.
- Ask analysts to resume paused runs.
- Record what happened (codes, times, counts; no record content) in the site change record.
