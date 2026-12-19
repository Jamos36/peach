# ARGUS security configuration (task 20A)

Operator reference for secrets, trust, egress, sign-in, roles and failure codes. Companion to
`docs/ops/deploy.md` (build, mounts, run). Every setting below is an `ARGUS_*` environment variable read by
`backend/src/argus/settings.py`; JSON lists are written as JSON (`'["a.corp.internal"]'`).

Status: `site_pending`. Everything here is exercised by local tests (`backend/tests/test_security_failclosed.py`,
`test_ops_build.py`, `test_egress_allowlist.py`, `test_setup_mode.py`, `test_auth_*.py`, `test_inference_*.py`);
none of it has been exercised against a real site host, CA, proxy or model route yet.

Principle: an unset or broken security setting refuses the action with a stable code (table in section 8). No
setting widens access when missing, and no code path falls back to a weaker mode.

## 1. Security-relevant settings

| Variable | Default | When unset or wrong |
|---|---|---|
| `ARGUS_SECRETS_DIR` | `/var/argus/secrets` | Every secret reference reads `secret_missing` / `secret_unavailable`; nothing is sent without credentials. |
| `ARGUS_STATE_DIR` | `/var/argus/state` | Holds `argus.sqlite3`, `cursor.key` and `setup-token`. Not writable: the app does not start. |
| `ARGUS_CONFIG_DIR` | `/var/argus/config` | Site configuration files (discovery, correlation, external alerts, ...). Missing file: that feature answers `config_unset`. |
| `ARGUS_IMPORT_DIR` | unset (compose: `/var/argus/imports`) | File-export sources and rosters refused: `import_dir_unset`. Paths outside it: `path_outside_import_dir`. |
| `ARGUS_EGRESS_ALLOWLIST` | `[]` | Empty denies all outbound HTTP, SQL and model traffic (`egress_denied`). |
| `ARGUS_EGRESS_HTTP_ALLOWLIST` | `[]` | Plain `http://` and plaintext / unverified SQL refused for every host. |
| `ARGUS_CA_BUNDLE` | unset | Model `https` endpoints refuse (`trust_not_configured`); sources trust only the public roots bundled with Python, so internal certificates fail verification. An empty value is treated as unset (`settings.py` `_blank_path_is_unset`). |
| `ARGUS_SETUP_CLIENTS` | `["127.0.0.1","::1"]` | Who may create the first admin. Anything else: `setup_local_only`. |
| `ARGUS_SESSION_TTL_SECONDS` | `28800` (8 h) | Session lifetime. |
| `ARGUS_SESSION_COOKIE_SECURE` | `true` | Cookie only sent over HTTPS (serve behind the site TLS proxy). Never set `false` in production. |
| `ARGUS_LOGIN_MAX_FAILURES_USER` / `_CLIENT` | `5` / `20` | Engineering safety values; past them `login_throttled` (429, `Retry-After`). |
| `ARGUS_LOGIN_LOCKOUT_SECONDS` / `_MAX_SECONDS` | `1` / `900` | Lock starts at 1 s, doubles per failure, capped at 15 min. |
| `ARGUS_LOGIN_HASH_CONCURRENCY` | `4` | Concurrent scrypt verifications; excess logins wait 5 s then `login_throttled`. |
| `ARGUS_MAX_REQUEST_BYTES` | `2097152` (2 MiB) | Engineering safety value, not site policy. Request bodies over it (declared `Content-Length` or bytes streamed) answer 413 `payload_too_large` before parsing or authentication. External alert intake keeps its own 64 KiB cap. Also set the reverse proxy's body limit at or below this value (nginx `client_max_body_size 2m;`, HAProxy `http-request deny deny_status 413 if { req.body_size gt 2097152 }` with `option http-buffer-request`) so oversized uploads stop at the edge. |
| `ARGUS_ALERTS_PRODUCTION_ENABLED` | `false` (compose sets it explicitly) | D-014: production alerts refused (`production_publication_disabled`, 403, audited). Owner decision to change. |
| `ARGUS_ENABLED_MODULES` | `[]` | Optional modules off; their routes answer `capability_unavailable` / `module_unavailable` (424). |
| `ARGUS_SCRATCH_QUOTA_BYTES` / `_TOTAL_BYTES` | unset (compose requires them) | Jobs needing scratch pause with `scratch_quota_unset`. |
| `ARGUS_PIPELINE_MEMORY_BYTES` / `_BATCH_ROWS` | unset | Pipeline jobs pause with `pipeline_limits_unset`. |
| `FORWARDED_ALLOW_IPS` (uvicorn) | `127.0.0.1` | Which proxy may set `X-Forwarded-For`. Set it to the reverse proxy's address only, **never `*`**: with `*` any client can claim a loopback address, which defeats `ARGUS_SETUP_CLIENTS` (the setup token still protects setup) and the per-client login throttle. |

Settings are read once at start; change them by editing compose and `docker compose up -d`.

## 2. Secret files

- One file per secret in the host directory `${ARGUS_HOST_ROOT}/secrets`, mounted read-only at
  `/var/argus/secrets`. Configuration (sources, model providers, external integrations) stores only the file
  **name** (`secret_ref`, `token_secret`). Names match `^[A-Za-z0-9_-][A-Za-z0-9_.-]*$` (no `/`, no leading dot);
  anything else is refused as an invalid reference.
- Content: the credential only (password, API key or token). Leading/trailing whitespace and the final newline
  are stripped. Never leave a file empty: the external alert intake refuses an empty token, other connections
  would fail authentication at the endpoint.
- Permissions: directory `0750`, files `0440`, owner root, group `10001` (the container user's group):

  ```bash
  sudo install -d -m 0750 -o root -g 10001 /srv/argus/secrets
  sudo install -m 0440 -o root -g 10001 /dev/stdin /srv/argus/secrets/<name>   # paste, then Ctrl-D
  ```

- Read on use: adapters and model clients read the file each time they connect; nothing is cached in settings,
  the database, logs or responses. **Rotation**: replace the file atomically (write `<name>.new`, then
  `mv <name>.new <name>`); the next connection uses it, no restart. Then run the connection test for each user of
  that secret (Settings > Sources / Models, or `POST /api/v1/sources/{id}/test`,
  `POST /api/v1/settings/models/{id}/test`).
- Inventory: `GET /api/v1/settings/secrets` (admin) lists mounted names, whether each is present and which
  configuration references it. Never content.
- Never: put credentials in compose `environment`, an `.env` file, URLs (`user:pass@host` and `?key=` are rejected
  at save time), source options (keys looking like credentials are rejected) or the image. The build context
  excludes `secrets/`, `state/`, `.env` and databases (`.dockerignore` is an allowlist; checked by
  `test_ops_build.py` and the hygiene scan inside the build).
- Not secrets but sensitive, kept in `state/` (0600, uid 10001, back up with state): `cursor.key` (HMAC key that
  signs resume cursors; created on first use; replacing it invalidates open cursors with `cursor_invalid`, nothing
  else) and `setup-token` (one-time first-admin token; deleted once the admin exists; a fresh one is written on
  every start while no admin exists).

## 3. Internal CA and TLS

| Connection | Trust | Notes |
|---|---|---|
| HTTP sources (Elasticsearch, Splunk, REST) | Per-source `options.ca_file` if set, else `ARGUS_CA_BUNDLE`, else the public roots bundled with Python | Hostname and chain always verified; no option turns verification off. `http://` only for hosts on `ARGUS_EGRESS_HTTP_ALLOWLIST`. |
| PostgreSQL | `ca_file`, else `ARGUS_CA_BUNDLE`, else libpq's default (`~/.postgresql/root.crt`, absent in the image) | `sslmode` unset means `verify-full`. Anything weaker than `verify-ca` (`disable`, `allow`, `prefer`, `require`) is refused with `tls_required` unless the host is on the http allowlist (plaintext exception). |
| MySQL | `ca_file`, else `ARGUS_CA_BUNDLE`, else the public roots | Always TLS with verification, unless the host is on the http allowlist (then no TLS). |
| SQL Server | The ODBC driver's own trust store (`ca_file` and `ARGUS_CA_BUNDLE` are not applied) | `encrypt: true` by default; `encrypt: false` refused (`tls_required`) unless plaintext exception. Internal-CA trust for SQL Server is not solved (site_pending). |
| Model endpoints | `ARGUS_CA_BUNDLE` only | `https` without a readable bundle is refused before any request (`trust_not_configured`). Plain `http` only on the http allowlist. Redirects are never followed (`endpoint_redirect`). |

Install the internal CA: copy the PEM chain (root and intermediates) to `${ARGUS_HOST_ROOT}/config/ca-bundle.pem`,
set `ARGUS_CA_BUNDLE: /var/argus/config/ca-bundle.pem` in compose (the line is there, commented), recreate the
container, then check `GET /api/v1/settings/diagnostics` (`ca_bundle: present`) and run the connection tests.
The bundle replaces, not extends, the public roots for those connections; that is the intended air-gap behaviour.
Per-source `ca_file` paths must be inside a mounted directory (use `config/`).

SQL drivers (`psycopg`, `pymysql`, `pyodbc`) are optional extras (D-005) and are **not** in the runtime image
(`deploy/requirements-runtime.txt`); SQL sources answer `driver_unavailable` until a site build adds the driver.
The rows above describe the behaviour once a driver is present.

## 4. Endpoint restrictions (egress)

Application layer (`backend/src/argus/net.py`); container and host layers are in `deploy.md` section 4.

- Every adapter and model client builds its HTTP client through `argus.net`; SQL hosts are checked against the
  same list. Each request **and each redirect hop** is checked before it reaches the network.
- Entry syntax (JSON list in `ARGUS_EGRESS_ALLOWLIST`):

  | Entry | Allows |
  |---|---|
  | `"es.corp.internal"` | that exact host, any port |
  | `"es.corp.internal:9200"` | that host on port 9200 only (the URL's default port counts: https 443, http 80) |
  | `".corp.internal"` | any subdomain (`a.corp.internal`, `a.b.corp.internal`), **not** `corp.internal` itself |
  | `"192.0.2.10"`, `"192.0.2.10:8443"` | that IPv4 address (optionally one port) |
  | `"[2001:db8::1]:8443"`, `"2001:db8::1"` | that IPv6 address (port needs the brackets) |

  Hosts are compared after IDNA normalization, case-insensitively, trailing dot ignored. No wildcards, CIDR
  ranges or schemes. A hostname entry does not allow the IP it resolves to, and vice versa; DNS is trusted.
- `ARGUS_EGRESS_HTTP_ALLOWLIST` (same syntax) is the plain-http exception: a host must be on **both** lists to use
  `http://`; for SQL it is the plaintext/unverified-TLS exception. Keep it empty unless the site documents why.
- Refused always: non-http(s) schemes, credentials in the URL, empty or malformed hosts.
- Redirects: model clients, Elasticsearch and Splunk never follow them. REST sources follow at most 3, same
  scheme, host and port only (`off_domain_redirect`); each hop is re-checked against the allowlist.
- Proxies: **environment proxy settings are ignored by design.** Every client is built with `trust_env=False`, so
  `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and `.netrc` have no effect (test:
  `test_security_failclosed.py::test_egress_refusals`). Traffic goes directly to the allowlisted host. A site that
  requires an outbound proxy needs explicit support (a `ARGUS_EGRESS_PROXY` setting applied in `argus.net`, with
  the proxy itself on the allowlist and CONNECT-only tunnelling so TLS stays end-to-end); **this is not
  implemented**. Until then route the bridge subnet to approved destinations directly (deploy.md section 4).
- Self-check: `GET /api/v1/settings/diagnostics` reports allowlist entry counts and CA state; source and model
  settings pages show per-endpoint `checks` (`not_allowlisted`, `plain_http_not_allowed`, `credentials_in_url`,
  `invalid_url`, `missing_trust_configuration`, `secret_missing`) without contacting anything.

## 5. Sign-in and authentication adapter selection

Current state (P-005): **local accounts are the only authentication adapter.** The enterprise authentication
protocol (e.g. OIDC, SAML, Kerberos, LDAP) is an open site decision; no enterprise adapter exists and nothing needs
to be configured to disable one.

- Accounts: created by an admin (`POST /api/v1/admin/users`) with a one-time password the user must change before
  any other request; passwords 12-256 characters, scrypt-hashed. The
  first admin comes from first-run setup (deploy.md section 3): loopback client plus the one-time setup token.
  Admins list accounts, change roles (D-013), set one-time passwords (the user must change it before any other
  request), disable/enable accounts and end sessions (operator guide section 6). A disabled account's sessions end
  at once and its sign-in gets the same `invalid_credentials` answer as a wrong password.
- Sessions: opaque random token, only its SHA-256 stored; sent as the `argus_session` cookie (HttpOnly,
  SameSite=Strict, Secure) or `Authorization: Bearer <token>`. Nothing else authenticates: `X-Remote-User`,
  `X-Forwarded-User`, `Remote-User` and HTTP Basic are ignored (tested), so a reverse proxy cannot inject an
  identity.
- The only other credential path is the external alert intake (`POST /api/v1/selections/external`): per-integration
  token file from `config/external_alerts.json`; absent configuration refuses every call (`external_auth_failed`);
  it can only create a draft selection.
- Adapter seam for a future enterprise adapter: `argus.auth.current_principal` resolves a request to a
  `Principal` (user id, roles, permissions from `role_permissions`); `require(permission)` and
  `load_in_scope` do authorization on that principal. An enterprise adapter would map a verified external identity
  to a local user row and its roles there, and would be selected by an explicit setting. Unset means local only.
- "Identity provider unavailable": not applicable today because there is no external identity provider. Local
  sign-in does not depend on any network service. Before setup every API except health, version and setup answers
  `setup_required` (503), so sign-in is impossible until the local admin exists. When an enterprise adapter is
  added, its unavailability must refuse sign-in through that adapter and never fall back to anonymous access.
  Whether local break-glass accounts stay enabled is a site decision.
- Throttling and audit: see section 1; every login, denial, setup attempt and out-of-scope access is audited
  (metadata only).

## 6. Role matrix

Roles are seeded by the database migrations; permissions per role cannot be changed through the API. Role
combinations (D-013): `approver` holds no other role; `admin` and `analyst` are separate accounts;
`alert_reviewer` may be combined with `analyst` or `admin` (`role_conflict` otherwise).

Generated by `python deploy/tools/role_matrix.py` (applies every migration to an in-memory SQLite database);
`test_ops_build.py` fails when this table and the migrations differ:

| Permission | `admin` | `analyst` | `alert_reviewer` | `approver` |
|---|---|---|---|---|
| `admin.settings` | yes |  |  |  |
| `admin.sources` | yes |  |  |  |
| `admin.users` | yes |  |  |  |
| `aigov.exceptions.approve` |  |  |  | yes |
| `alerts.create` |  | yes |  |  |
| `alerts.read` |  | yes | yes |  |
| `alerts.review` |  |  | yes |  |
| `cases.assign_owner` | yes |  |  |  |
| `cases.read` |  | yes |  |  |
| `cases.write` |  | yes |  |  |
| `evidence.preserve.authorize` |  |  |  | yes |
| `evidence.preserve.request` |  | yes |  |  |
| `evidence.read` |  | yes |  |  |
| `exports.read` |  | yes |  |  |
| `investigations.read` |  | yes |  |  |
| `investigations.write` |  | yes |  |  |
| `production.approve` |  |  |  | yes |
| `rules.approve` |  |  |  | yes |
| `rules.pause` | yes | yes |  | yes |
| `rules.read` |  | yes |  | yes |
| `rules.rollout` |  |  |  | yes |
| `rules.write` |  | yes |  |  |
| `scopes.approve` |  |  |  | yes |
| `sources.read` | yes | yes |  |  |

On top of permissions, case-bound objects (jobs, evidence, exports, findings, scopes, selections, alerts,
preservation requests, reports) need case membership: a non-member gets the same `404 not_found` as for a missing
id, and the refusal is audited. Admins administer users, sources, settings and case ownership but cannot read case
content. A few authenticated routes need no specific permission: own profile (`/auth/me`), own workspace views and
bookmarks (re-checked against case membership on use), module and capability lists, inference route readiness
(no endpoints) and the AI governance catalog.

Unauthenticated routes: `/api/v1/health`, `/api/v1/version`, `/api/v1/setup/*`, `/api/v1/auth/login`,
`/api/v1/auth/logout`, `/api/v1/selections/external` (own token). `test_security_failclosed.py` checks every other
API route answers 401 without a session and 403 to a role lacking its permission.

## 7. Logs

- Logs carry codes, identifiers, counts and file paths; never secret values, session or setup tokens, prompts,
  model output, query text, response bodies or record content. Unhandled errors log the exception type only.
- `argus.*` records go to stderr through `argus.worker.logs.SafeFormatter` (configured by the app factory): only
  whitelisted fields are printed (`ALLOWED_FIELDS`), unsafe values as `redacted`, exceptions as `error_type` with no
  message or traceback (`test_app_logging.py`).
- uvicorn runs with `--no-access-log` (URLs with ids stay out of logs) and `--no-server-header`.
- The OpenAI SDK logger is pinned at WARNING because its DEBUG output includes request options.
- Checked by `test_security_failclosed.py` (DEBUG capture over denied routes, missing secrets, refused egress,
  credential echo from an endpoint, setup and sign-in) and by `test_worker_logs.py` / `test_inference_service.py`.
- Do not raise `uvicorn`/`httpx` log levels to DEBUG in production without reviewing the output first.

## 8. Failure diagnostics

Error responses are `{"code", "message", "detail"}`; connection tests store `code` and a fixed message. Codes never
include URLs, secret values or source responses.

### Sign-in, setup and access

| Code (HTTP) | Meaning | Operator action |
|---|---|---|
| `setup_required` (503) | No local admin exists yet. | Run first-run setup (deploy.md section 3). |
| `setup_local_only` (403) | Setup request not from `ARGUS_SETUP_CLIENTS`. | Run setup inside the container (`docker compose exec`), or list the host-side address. |
| `setup_token_invalid` (403) | Token does not match `state/setup-token`. | Re-read the file; restart writes a new one while unconfigured. |
| `already_configured` (409) | An admin exists; setup is closed. | Sign in as that admin. |
| `unauthenticated` (401) | No, expired or unknown session. | Sign in again; check clock skew and `ARGUS_SESSION_TTL_SECONDS`. |
| `invalid_credentials` (401) | Wrong username or password, or a disabled account (same answer for all). | Admin resets the password or enables the account if needed. |
| `password_change_required` (403) | Signed in with a one-time password after an admin reset. | Choose a new password (`POST /api/v1/auth/password`). |
| `last_admin` / `cannot_disable_self` (409) | Would leave no active admin, or an admin disabling itself. | Use another admin account. |
| `payload_too_large` (413) | Request body over `ARGUS_MAX_REQUEST_BYTES` (64 KiB for external alerts). | API bodies are small JSON; report and framework imports name a supply-directory path instead of uploading. |
| `login_throttled` (429) | Too many failures for the user or client. | Wait `Retry-After`; behind a proxy check `FORWARDED_ALLOW_IPS`. |
| `forbidden` (403, `detail.permission`) | Role lacks the permission. | Grant the right role (section 6) if the request is legitimate. |
| `not_found` (404) | Object missing **or** outside the caller's cases. | Check case membership; audit shows `denied` vs `missing`. |
| `role_conflict` (422) | Role combination violates D-013. | Use separate accounts. |
| `external_auth_failed` (401) | Unknown integration, missing token file or wrong token. | Check `config/external_alerts.json` and the token secret. |
| `integration_unavailable` (503) | Integration points at a case that no longer exists. | Fix the integration's `case_id`. |
| `capability_unavailable` / `module_unavailable` (424) | Optional module disabled or not installed. | `ARGUS_ENABLED_MODULES`; see `GET /api/v1/modules`. |

### Secrets, trust and egress

| Code | Where | Meaning | Operator action |
|---|---|---|---|
| `secret_missing` | source test, model test/call, settings checks | Referenced secret file not mounted or unreadable. | Add the file (section 2), check mode/group, retest. |
| `secret_unavailable` | Elasticsearch, Splunk, REST source runs | Same, raised by the adapter at connect time. | As above. |
| `egress_denied` | source test/run, model test/call, job binding | Host or port not on `ARGUS_EGRESS_ALLOWLIST`, or plain http without the http exception. | Add the exact host(:port) if approved; prefer https. |
| `not_allowlisted`, `plain_http_not_allowed`, `credentials_in_url`, `invalid_url` | settings `checks` | Same as above, found without contacting the endpoint. | As above; move credentials into a secret file. |
| `missing_trust_configuration` | settings `checks` | https endpoint but no readable `ARGUS_CA_BUNDLE`. | Install the CA bundle (section 3). |
| `trust_not_configured` | model test/call | https model endpoint without a readable CA bundle; nothing was sent. | As above. |
| `tls_required` | SQL sources | TLS settings would not verify the server (`sslmode`, `encrypt: false`) and no plaintext exception. | Use `verify-full`/`encrypt: true`; or, with a documented reason, list the host on the http allowlist. |
| `endpoint_redirect` | model test/call | Endpoint answered 3xx; redirects are not followed. | Configure the final URL. |
| `off_domain_redirect` | REST sources | Redirect to another scheme, host or port. | Configure the final URL. |
| `unauthorized` | source/model test or call | Endpoint refused the credentials (401/403). | Rotate or fix the secret; check the account's read-only grants. |
| `health_check_error` | source test | Adapter raised an unexpected error (class name in message). | Check adapter options; retest. |
| `timeout`, `connection_failed`, `transport_error`, `unavailable` | tests and calls | Network or endpoint availability. | Check routes, host firewall (deploy.md section 4), endpoint health. |
| `connect_failed`, `query_failed`, `driver_unavailable` | SQL sources | Driver-level failure (class name only); driver missing in the image. | Check host/port/database, DB grants, driver installation. |
| `cursor_invalid` (409) | event explorer and command pages | Cursor tampered, from another scope, or `cursor.key` replaced. | Reload from the first page. Runs resume from unsigned window checkpoints, so a run interrupted by a key change is resumed, not restarted (`recovery_runbook.md` section 12). |

### Files, configuration and budgets

| Code | Meaning | Operator action |
|---|---|---|
| `import_dir_unset` | `ARGUS_IMPORT_DIR` unset; file exports and rosters refused. | Set it (compose does) and mount `imports/` read-only. |
| `path_unset`, `path_outside_import_dir`, `file_unavailable`, `not_a_regular_file` | File-export path missing, outside the import directory (symlinks resolved), absent or not a regular file. | Place the export inside `imports/`; fix the source's `path`. |
| `definition_unset` / `_missing` / `_invalid` / `_not_approved`, `source_config_invalid` | Source definition in `config/sources/` missing, invalid or not approved. | Supply and approve the definition. |
| `subject_identity_unset`, `identity_namespace_unset`, `directory_required`, `directory_unavailable` | Subject identity mapping for the source not configured; no identity directory configured. | Set the source options; directory integration is not available yet. |
| `config_unset` (and `*_unset` variants such as `sequences_unset`, `review_unset`, `narrative_unset`) | Site configuration file for that feature absent. No defaults ship (P-007). | Supply the approved file in `config/`. |
| `scratch_quota_unset` | `ARGUS_SCRATCH_QUOTA_BYTES` / `_TOTAL_BYTES` unset; job paused. | Set both (compose requires them). |
| `pipeline_limits_unset` | `ARGUS_PIPELINE_MEMORY_BYTES` / `_BATCH_ROWS` unset; job paused. | Set both from the site budget. |
| `production_publication_disabled` (403) | `ARGUS_ALERTS_PRODUCTION_ENABLED=false`; only test-mode drafts. | Expected until the owner authorizes publication (D-014). |
| `production_from_test_run` (403) | Production alert requested from a test run. | Use a non-test run. |

### Model routes (inference)

| Code | Meaning | Operator action |
|---|---|---|
| `route_not_configured`, `route_ambiguous` | No provider, or more than one, assigned to the task. | Assign exactly one provider in Settings > Models. |
| `data_class_not_allowed` | Request carries a data class the route (primary or fallback) is not approved for; refused before any request. | Expected policy outcome; change only with a site approval for that provider. |
| `inference_limits_unset` | Background call on a provider without `max_concurrent` and `max_queued`. | Set both on the provider. |
| `inference_queue_full`, `inference_busy` | Provider queue or interactive session limit reached. | Retry later or raise the limits. |
| `inference_budget_exhausted`, `usage_limit_exceeded` | Job or call token/request budget spent. | Raise the run budget if justified. |
| `invalid_model_output`, `response_path_missing`, `invalid_response` | Model answer did not validate / did not match the REST mapping. | Check model and REST `response_path`. |
| `not_found`, `request_rejected` | Endpoint or model unknown; request rejected (4xx). | Check model names and endpoint path. |
| `probe_not_configured`, `model_not_listed`, `no_assigned_model`, `structured_output_<code>` | Probe-only outcomes. | Configure a health path / assigned models. |
| `scope_expansion_refused` | Model repeatedly asked for evidence outside the frozen scope; session stopped. | Review the run; no data outside scope was read. |
| `inference_cancelled` | Call cancelled with its job or worker. | None. |

Fallback rule: a fallback route is used only if a provider explicitly lists the task in `fallback_for`, only after
an availability failure on the primary (`timeout`, `connection_failed`, `unavailable`), and only if the fallback is
approved for every data class of the request. Policy failures (`data_class_not_allowed`, `egress_denied`,
`trust_not_configured`, `secret_missing`, `endpoint_redirect`, `unauthorized`, invalid output) never fall back.

## 9. Site validation still required

- Run the container on the target host with the real CA bundle, allowlist and secret mounts; confirm source and
  model connection tests pass and an unapproved destination fails (deploy.md section 4).
- Confirm `docker image inspect` / `docker history` show no secret-looking environment or files, and that
  `docker compose exec argus ls /var/argus/secrets` is read-only for uid 10001.
- Decide the enterprise authentication protocol and break-glass policy; decide whether an outbound proxy is
  required (needs implementation, section 4).
- Review a day of production logs for any value that should not be there.
