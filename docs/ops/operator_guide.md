# ARGUS operator guide (task 21B)

End-to-end guide for the operator who installs and runs ARGUS on one Docker host. It ties together the detailed
references and adds what they do not cover: site configuration files, module enablement, retention, budgets,
publication and daily operation.

| Topic | Detailed reference |
|---|---|
| Supply, build, mounts, egress, first admin | `docs/ops/supply_directory_map.md`, `docs/ops/deploy.md` |
| Secrets, CA, egress syntax, sign-in, role matrix, failure codes | `docs/ops/security_configuration.md` |
| Upgrade, backup, restore, rollback | `docs/ops/upgrade_rollback.md` |
| Recovery (symptom to action) | `docs/ops/recovery_runbook.md` |
| What is verified and what is not | `docs/ops/support_matrix.md` |
| Source connectors | `docs/sources/{elastic,splunk,sql,rest}.md` |
| Performance measurement and tuning | `docs/perf/measurement.md`, `docs/perf/tuning.md` |
| Site validation procedures | `docs/validation/*.md` |
| Analyst-facing review | `docs/review_guide.md` |

Conventions: **site decision** marks a value or choice that ARGUS does not make for you; no production value ships
for it (P-007). Unset never means "unlimited by policy": it means the feature is refused or reports `*_unset`
until the site supplies a value. Commands assume `ARGUS_HOST_ROOT=/srv/argus` and the compose project in the
repository root. API paths are under `/api/v1`.

Status: the container steps in this guide are **unverified** in a container (the development sandbox could not
start containers; see the support matrix). Everything else is exercised by local tests only.

## 1. Supply and verify artifacts

1. Place every supplied artifact as listed in `docs/ops/supply_directory_map.md` (wheels, npm cache, base image
   tarballs, framework snapshots; optional SQL driver wheels and ODBC packages only for SQL sources).
2. Verify: `python3 deploy/supply/verify_supply.py /opt/argus-supply` (add `--optional` for extras). Every line
   must be `ok`. An `UNRECORDED` base image or snapshot prints its observed sha256 and size: compare with the
   supplier's published value, record it in `deploy/inventory/artifacts.toml`, regenerate the inventory
   (`python3 deploy/inventory/generate_inventory.py`) and re-run.
3. Record date, artifact set and result in the site change record (not in this repository).

## 2. Build and load the image

On the build host: `ARGUS_BUILD_FLAGS="--network none" deploy/build.sh /opt/argus-supply`. The build installs
hash-pinned wheels without an index, runs `npm ci --offline`, runs the hygiene scan and produces a non-root
image (uid/gid 10001) labelled with its version and inventory hash. Details: `deploy.md` section 1.

The runtime image does **not** contain the SQL drivers (D-005). A site that needs SQL sources must add the
matching extra to the build (site decision; not covered by the shipped `Dockerfile`).

Transfer: `docker save` / `sha256sum` on both hosts / `docker load` (`deploy.md` section 1). Keep the previous
image loaded: it is the rollback (`upgrade_rollback.md`).

## 3. Host preparation, mounts and environment

Directories and modes: `deploy.md` section 2. In short:

```bash
sudo mkdir -p /srv/argus/{config,secrets,imports,findings,state}
sudo chown 10001:10001 /srv/argus/findings /srv/argus/state
sudo chgrp 10001 /srv/argus/secrets && sudo chmod 0750 /srv/argus/secrets
```

| Mount | Mode | Holds |
|---|---|---|
| `config/` | ro | Site configuration files (section 9), source definitions, rosters, CA bundle. |
| `secrets/` | ro | One file per credential (section 4). |
| `imports/` | ro | Designated file exports and roster CSVs (`ARGUS_IMPORT_DIR`). |
| `state/` | rw | `argus.sqlite3` (all durable state, including findings, versions, alerts, reports, audit), `cursor.key`, `setup-token` before first admin. |
| `findings/` | rw | Mounted and backed up, but no current code writes to it: findings, report versions and exports live in the database (D-016 re-renders exports per download). |
| scratch (tmpfs) | rw | Per-job spill, removed after every job. |

Environment variables are read once at start (`backend/src/argus/settings.py`, prefix `ARGUS_`). `compose.yaml`
passes only the variables it lists. Put site values in a `compose.override.yaml` next to `compose.yaml` (compose
merges it automatically) rather than editing the shipped file:

```yaml
# compose.override.yaml (site file; keep it in the site change record, not in this repository)
services:
  argus:
    environment:
      ARGUS_ENABLED_MODULES: '["file_export","analytics","discovery"]'   # section 8; site decision
      ARGUS_PIPELINE_MEMORY_BYTES: "<site budget>"                          # unset: runs pause (pipeline_limits_unset)
      ARGUS_PIPELINE_BATCH_ROWS: "<site budget>"
      ARGUS_CA_BUNDLE: /var/argus/config/ca-bundle.pem                      # section 5
      # ARGUS_ALERTS_RULE_DAILY_CEILING: "<site budget>"                    # section 12; unset = no rule alerts
```

Required before `docker compose up -d` (compose refuses otherwise): `ARGUS_HOST_ROOT`, `ARGUS_SCRATCH_SIZE`,
`ARGUS_SCRATCH_QUOTA_BYTES`, `ARGUS_SCRATCH_TOTAL_BYTES` (both quotas must fit inside the scratch size). Without the
pipeline limits above, every run pauses with `pipeline_limits_unset` at its first window.

Full variable list with fail-closed behaviour: `security_configuration.md` section 1, plus these operational ones:

| Variable | Default | Purpose |
|---|---|---|
| `ARGUS_ENABLED_MODULES` | `[]` | Optional modules to enable (JSON list). Section 8. |
| `ARGUS_PIPELINE_MEMORY_BYTES`, `ARGUS_PIPELINE_BATCH_ROWS` | unset | In-memory frame bytes per window before spilling; rows per batch/page. Site budget. |
| `ARGUS_PIPELINE_PAGE_ROWS`, `ARGUS_FILE_EXPORT_READ_AHEAD_PAGES`, `ARGUS_FILE_EXPORT_AGGREGATE_INDEX_ROWS` | unset | Tuning only (`docs/perf/tuning.md`); results are identical whatever the value. |
| `ARGUS_WORKER_IN_PROCESS` | `true` | Worker runs inside the API process. `false` only when running `python -m argus.worker` separately. |
| `ARGUS_WORKER_LEASE_SECONDS`, `ARGUS_WORKER_POLL_SECONDS` | `30`, `2` | Worker lease length and poll interval. |
| `ARGUS_PURGE_INTERVAL_SECONDS` | `300` | How often expired rows are deleted (section 10). |
| `ARGUS_FRAMEWORKS_DIR` | `/var/argus/frameworks` (compose: `/var/argus/state/frameworks`) | ATT&CK/ATLAS catalog store, written by the import; section 9.4. |
| `ARGUS_FRAMEWORKS_IMPORT_DIR` | unset (compose: `/var/argus/frameworks-supply`, read-only) | Supplied snapshot files the import may read; unset refuses the import (`frameworks_import_dir_unset`). |
| `ARGUS_ALERTS_PRODUCTION_ENABLED` | `false` | D-014. Section 12. |
| `ARGUS_ALERTS_RULE_DAILY_CEILING` | unset | D-020 global ceiling. Section 12. |

Check after every start: `GET /api/v1/settings/diagnostics` (admin) lists app and schema version, each mount
(exists, readable, writable), allowlist entry counts, CA state, module status counts and the enabled modules.

## 4. Secrets

One file per credential in `secrets/`, mode 0440, group 10001, referenced by file name from configuration
(`secret_ref`, `token_secret`). Rotation: replace atomically (`mv name.new name`), no restart, then re-run the
connection test of every user of that secret. Inventory: `GET /api/v1/settings/secrets` (names and references,
never content). Full rules: `security_configuration.md` section 2.

## 5. Internal CA and egress

- CA: put the PEM chain in `config/ca-bundle.pem` and set `ARGUS_CA_BUNDLE` (section 3). Model `https` endpoints
  refuse without it (`trust_not_configured`); sources then trust only the public roots. Details and SQL Server
  caveat: `security_configuration.md` section 3.
- Egress: application allowlist `ARGUS_EGRESS_ALLOWLIST` (empty denies all), plain-http exceptions
  `ARGUS_EGRESS_HTTP_ALLOWLIST`, the no-NAT compose bridge and host firewall rules (`deploy.md` section 4,
  `security_configuration.md` section 4). Proxies are ignored by design.

## 6. First admin, users and roles

1. Start: `docker compose up -d`, wait for `(healthy)` in `docker compose ps`.
2. While no admin exists every start writes a fresh one-time token to `state/setup-token` and every API except
   health, version and setup answers `503 setup_required`. Create the admin from inside the container with the
   command in `deploy.md` section 3 (loopback client plus token). The token file is deleted once the admin exists.
3. Create accounts: `POST /api/v1/admin/users` (admin) with `{"username", "password", "roles": [...]}`; passwords
   12-256 characters. Roles and permissions: the generated role matrix in `security_configuration.md` section 6.
   Combinations (D-013): `approver` alone; `admin` and `analyst` separate; `alert_reviewer` may join `analyst` or
   `admin`. A violation is `422 role_conflict`.
4. Keep at least two admin accounts (site decision on who holds them). The last active admin cannot lose the
   `admin` role or be disabled (`409 last_admin`); an admin cannot disable its own account
   (`409 cannot_disable_self`).

Account lifecycle (admin, Settings > Users or the API; every change is audited, never a password or token):

| Action | API | Effect |
|---|---|---|
| Create account | `POST /api/v1/admin/users` `{"username", "password": "<one-time>", "roles": [...]}` | The password is one-time: the user must choose a new one before any other request (`403 password_change_required`). Hand it over out of band. |
| Reassign a case owner | `POST /api/v1/admin/cases/{id}/owner` `{"user_id"}` | Only to an analyst who is already a member of the case (`409 not_a_member`, `422 not_eligible`); the admin sees owner metadata only. A case whose analyst members have all left needs a recovery decision outside the API (residual_risks.md). |
| List accounts | `GET /api/v1/admin/users` | Username, roles, created, disabled, must-change flag, active session count. No hashes or tokens. |
| Change roles | `PUT /api/v1/admin/users/{id}/roles` `{"roles": [...]}` | D-013 combinations (`422 role_conflict`); effective on the account's next request. |
| Reset password | `POST /api/v1/admin/users/{id}/password` `{"password": "<one-time>"}` | Sessions end; the user signs in with the one-time password and must choose a new one (`POST /api/v1/auth/password`) before any other request (`403 password_change_required`). Hand the one-time password over out of band. |
| Disable / enable | `POST /api/v1/admin/users/{id}/disable` / `.../enable` | Disabled: sign-in refused (same `401 invalid_credentials` as a wrong password; audited `disabled`) and every session ends at once. Data, case ownership and memberships are kept. |
| End sessions | `POST /api/v1/admin/users/{id}/sessions/revoke` | Every session of the account ends at once; the account stays usable. |

Off-boarding: disable the account. Users change their own password with `POST /api/v1/auth/password`
(`current_password`, `new_password`); their other sessions end. Sessions otherwise end after
`ARGUS_SESSION_TTL_SECONDS` (default 8 h) or on logout.

## 7. Sources

Admins configure sources; analysts use them only inside approved scopes.

1. Enable the source module (section 8): `file_export`, `elastic`, `splunk`, `sql` or `rest`.
2. Place the **approved definition** at `config/sources/<name>.json`. Its schema per kind (Pydantic models):

   | Kind | Definition model | Notes |
   |---|---|---|
   | `file_export` | `argus.adapters.file_export.factory.FileExportDefinition` (`format`, `mapping`, `bounds`, optional `covered_from` / `covered_to`: the UTC period the export job covers) | `options.path` must resolve (symlinks followed) to a regular file inside `ARGUS_IMPORT_DIR` (`import_dir_unset`, `path_outside_import_dir` otherwise); it is opened once without following a final symlink and checked again inside the directory. Declare the covered period: days outside it are `absent` (`outside_export_period`); undeclared, they read as zero. An export the service account cannot read is `unauthorized`. |
   | `elastic` | `argus.adapters.elastic.factory.ElasticDefinition` (`mapping`) | `docs/sources/elastic.md` |
   | `splunk` | `argus.adapters.splunk.factory.SplunkDefinition` (`mapping`, `search`, optional `retention_days`) | `docs/sources/splunk.md` |
   | `sql` | `argus.adapters.sql.view.ApprovedView` | Driver must be in the image; `docs/sources/sql.md` |
   | `rest` | `argus.adapters.rest.config.RestConnector` (carries its own `approved`/`approved_by`) | `docs/sources/rest.md` |

   Every field mapping (`argus.adapters.common.FieldMapping`) carries `id`, `version`, `approved` and
   `approved_by`; an unapproved mapping or connector is refused (`definition_not_approved`). Missing, misnamed or
   invalid files: `definition_unset`, `definition_invalid_name`, `definition_missing`, `definition_invalid`.
3. Register the source: Settings > Sources, or `PUT /api/v1/sources/{id}` with
   `argus.db.sources.SourceConfig`: `id`, `kind`, `name`, `read_only: true` (required), optional `secret_ref`,
   read-only `scopes`, and `options` (`definition`, `subject_identity` = `direct`, optional `identity_namespace`,
   optional `link_template`, plus kind-specific connection options). Inline credentials, credentials in URLs and
   write scopes are rejected.
4. Test: `POST /api/v1/sources/{id}/test`; the result is stored and shown by `GET /api/v1/settings/sources`.

`subject_identity: directory` is refused (`directory_unavailable`): no identity directory provider is wired.

## 8. Modules (`ARGUS_ENABLED_MODULES`)

`core` is the only mandatory module. Every other module is **off** until listed in `ARGUS_ENABLED_MODULES` (JSON
list of ids; an unknown id stops the application at start). Changes need a restart (`docker compose up -d` after
editing the override). `GET /api/v1/modules` shows each module's status (`available`, `disabled`, `absent`,
`incompatible`, `dependency_missing`), hidden UI routes and unavailable analyses; `GET /api/v1/capabilities` the
capability view. Source of truth: `backend/src/argus/registry/manifests.py`.

A module whose required capability is missing reports `dependency_missing` and behaves as disabled. Disabling never
deletes data: tables stay, and re-enabling shows the records again (subject to retention).

Verified behaviour (`backend/tests/test_ops_disable_modules.py`, one deployment restarted with each optional
module removed): status `disabled`, its UI routes hidden, dependants `dependency_missing`, the refusal below, row
counts unchanged, and sign-in, sources, investigations list/detail, the timeline of an existing run, case
findings and cases still answer.

| Module | Capability (provides) | Requires | When disabled |
|---|---|---|---|
| `core` (mandatory) | `core.runs`, `core.jobs` | - | Cannot be disabled. |
| `file_export` | `source.file_export` | - | UI `/setup/sources/file_export` hidden. Launch and estimate on sources of this kind `424 module_unavailable`; connection test outcome `unavailable` / `module_unavailable` (nothing contacted); `/sources/status` shows `unavailable`, `module_status: disabled`. Source configuration and earlier runs kept. |
| `elastic` | `source.elastic` | - | Same as `file_export` for Elasticsearch/OpenSearch sources. |
| `splunk` | `source.splunk` | - | Same for Splunk sources. |
| `sql` | `source.sql`, `source.sql.{postgres,mysql,mssql}` | - | Same for SQL sources. Enabled but without any importable driver it reports `absent` (probe). |
| `rest` | `source.rest` | - | Same for REST sources. |
| `analytics` | `analytics.baseline` | - | UI `/analytics` hidden. `/deviations`, `/changes`, `/compare`, `/peers` answer `424 module_unavailable` (stored rows kept; readable again once re-enabled). New runs are frozen without analytics (no deviations or change points). Cascade: `discovery`, `commands`, `rules` and, through `discovery`, `correlation` and `graph` become `dependency_missing`. |
| `inference` | `inference.model` | - | UI `/setup/models` hidden; no model call is made. Model connection tests report `unavailable` / `module_unavailable`; model-assisted features report `unavailable` (`module_unavailable`) and the rest of each feature keeps working. Provider settings stay editable. Cascade: `assistant`. |
| `discovery` | `discovery.windows` | `analytics.baseline` | UI `/discovery` hidden. Candidates, review, keep-as-finding from a candidate, coverage policy, exploration, sequences and challenge answer `424 module_unavailable`. New runs are frozen without discovery (no background review). Saved findings stay readable. Cascade: `correlation`, `graph`. |
| `correlation` | `correlation.history` | `discovery.windows` | UI `/correlation` hidden. `/correlation`, `/correlation/links` and the summaries endpoints answer `424 module_unavailable`. Cascade: `graph`. |
| `commands` | `commands.parse`, `commands.review` | `analytics.baseline` | UI `/commands` hidden. `/commands`, `/commands/frequency`, `/commands/summary` answer `424 module_unavailable`. |
| `ai_governance` | `aigov.review` | - | UI `/ai-governance` hidden. Every `/ai-governance` endpoint (catalog, reviews, explanations, exceptions, history, agent activity, AI timeline) answers `424 module_unavailable`; AI tables kept; saved finding text unchanged (12C acceptance test). |
| `frameworks` | `frameworks.catalog`, `frameworks.attack`, `frameworks.atlas` | - | UI `/frameworks` hidden. `/frameworks*` and finding mapping endpoints answer `424 module_unavailable`. |
| `graph` | `graph.relationships` | `correlation.history` | UI `/graph` hidden. `/graph` endpoints answer `424 module_unavailable`. |
| `alerts` | `alerts.manual` | - | UI `/alerts` hidden. `/alerts*` and `/rollout*` answer `424 capability_unavailable`. Jobs no longer run rule rollout (no rule alert is created); rule shadow evaluation continues while `rules` is enabled. |
| `rules` | `rules.versioned` | `analytics.baseline` | UI `/rules` hidden. `/rules*` and `/rollout*` answer `424 capability_unavailable`. Jobs run neither rule shadow evaluation nor rollout: no shadow rows, no rule alerts. Rule data is kept. |
| `assistant` | `assistant.chat` | `inference.model` | UI `/assistant` hidden. `POST /assistant/plan` and `/assistant/ask` answer with state `unavailable`, reason `module_unavailable`. |
| `reports` | `reports.render` | - | UI `/reports` hidden. Report, sign-off, version, export and `/report-formats` endpoints answer `424 module_unavailable`; signed versions are kept. |

The rule layers inside jobs follow the registry at start (`backend/src/argus/jobs/runners.py`,
`with_rule_layers`): shadow evaluation needs `rules`, rollout needs `rules` and `alerts`. Module changes need a
restart, so the startup check is final.

Known limits:

- Runs keep the analysis modules frozen at launch: a paused run resumed after `analytics` or `discovery` was
  disabled still runs them for that run.

Recommended starting set (site decision): source modules for the authorized sources, `analytics`, `discovery`,
`reports`. Add `inference` only after a model route and its data classes are approved; `assistant` after that;
`alerts`/`rules` only with a decision on publication (section 12).

## 9. Site configuration files

No file ships; every feature reports `config_unset` (or a feature-specific `*_unset`) until the approved file
exists. Files live in `config/` (read-only mount). All analysis files use the same **approval envelope**:

```json
{"approved": true, "approved_by": "<approval reference, not a name>", "version": "<label>", "config": { ... }}
```

A file that is missing, unreadable, invalid, `approved: false` or without `approved_by` is treated as absent:
never guessed or partially applied. The reason is logged as a code (`<label> configuration invalid` /
`not approved`) without content. Validate a file before installing it, with the image's own models:

```bash
docker run --rm -i --network none --entrypoint python argus:<tag> -c \
  "import sys; from argus.api.graph_routes import GraphSiteConfig as M; M.model_validate_json(sys.stdin.read()); print('ok')" \
  < graph.json
```

(Replace the import with the envelope model from the table. Every model is a Pydantic v2 model; its JSON schema is
available with `M.model_json_schema()`.)

When a change takes effect: `analytics.json`, `aigov.json`, `external_alerts.json`, rosters and source definitions
are read on each use; `discovery.json` is read per job by the worker but once at start by the API; all others are
read at start or on first use and kept until restart. **Rule: restart after changing any file in `config/`.**

### 9.1 Analysis configuration (approval envelope)

| File | Module | Envelope model | `config` model | Unset or not approved |
|---|---|---|---|---|
| `analytics.json` | analytics | `argus.jobs.runners.AnalyticsSiteConfig` | `argus.analytics.AnalyticsConfig` (incl. optional 06B `calendar`, `changes`, 06C cohorts) | Runs complete without deviations; analytics state `config_unset`. |
| `discovery.json` | discovery | `DiscoverySiteConfig` (defined in `argus.jobs.runners.load_discovery_config`) | `argus.discovery.DiscoveryConfig` (thresholds, top-K, review and challenge session limits) | Candidates `config_unset`; no background review; challenge `config_unset`. |
| `correlation.json` | correlation | `argus.api.correlation_routes.CorrelationSiteConfig` | `argus.correlation.CorrelationConfig` | `/correlation` answers state `config_unset`. |
| `summaries.json` | correlation | `argus.api.summaries_routes.SummarySiteConfig` | `argus.correlation.summaries.SummaryConfig` | Session summaries and narratives `config_unset`. |
| `graph.json` | graph | `argus.api.graph_routes.GraphSiteConfig` | `argus.graph.GraphConfig` (caps, interaction rules; none by default) | `config_unset`. |
| `commands.json` | commands | `argus.api.commands_routes.CommandsSiteConfig` | `argus.commands.ReviewConfig` | Command review `config_unset`. |
| `aigov.json` | ai_governance | `argus.api.aigov_routes.AigovSiteConfig` | `argus.api.aigov_routes.AigovConfig` (catalog/grants/delegation exports, observation mapping, read limits) | AI governance review unavailable. The `observation` mapping needs its own `approved` and `approved_by`. |
| `frameworks.json` | frameworks | `argus.api.frameworks_routes.MappingSiteConfig` | `argus.api.frameworks_routes.MappingConfig` (`max_records`, optional model limits) | Mapping suggestions `config_unset`; without `model` only local rules run (`model_unset`). |
| `framework_coverage.json` | frameworks | `argus.api.frameworks_matrix_routes.CoverageSiteConfig` | `argus.frameworks.matrix.CoverageConfig` | Data-availability dimension of the matrices unset. |
| `rules.json` | rules | `argus.api.rules_routes.RulesSiteConfig` | `argus.rules.proposal.RulesConfig` | Natural-language rule proposals unavailable; rule editing works. |
| `assistant.json` | assistant | `argus.api.assistant_routes.AssistantSiteConfig` | `argus.api.assistant_routes.AssistantConfig` (`plan`, `ask` limits) | Plan proposals / questions report `config_unset`, `plan` or `ask` unset. |

All limits in these files (counts, tokens, timeouts, thresholds) are **site decisions**. Values seen in tests are
test values, not recommendations.

### 9.2 Other configuration (no envelope)

| Path | Model | Purpose | Unset |
|---|---|---|---|
| `sources/<name>.json` | per kind, section 7 | Approved source definitions | Source refused (`definition_*`). |
| `rosters/<id>.json` | `argus.cases.roster.RosterDefinition` (own `approved`, `approved_by`, `authority`, `path` inside `imports/`, field names, `date_format`, `max_bytes`, `max_rows`) | Tenure and eligibility roster for random samples | Random samples unavailable; `roster_not_approved` if not approved. A roster over its bounds is refused whole. |
| `external_alerts.json` | `argus.cases.external.ExternalAlertsConfig` (`integrations: {id: {token_secret, case_id, max_subjects}}`) | Authenticated external alert intake (`POST /selections/external`) creating draft selections only | Every trigger refused (`external_auth_failed`). |
| `ca-bundle.pem` | PEM | Internal CA (section 5) | See section 5. |

### 9.3 Model providers (stored in the database, not in `config/`)

Configured in Settings > Models or `PUT /api/v1/settings/models/{id}` (admin), model
`argus.inference.config.ModelProvider`. Requires the `inference` module.

- `kind`: `openai_compatible` or `rest` (with `rest` options: path, request template with `{{prompt}}` or
  `{{messages}}`, `response_path`). `base_url` without credentials; `secret_ref` names the API key file.
- **Routes**: `assignments` maps a task to the model this provider serves as its primary route. Exactly one provider
  per task, otherwise `route_ambiguous`. Tasks in use: `discovery.context` (review, narratives),
  `discovery.challenge`, `commands.summary`, `detection.mapping`, `assistant.plan`, `assistant.ask`,
  `rules.proposal`; `discovery.embedding` has no client and stays unavailable. `/inference/status` lists every
  task in `argus.inference.config.KNOWN_TASKS` (all of the above) plus any other assigned task.
- **Data classes**: `allowed_data_classes` lists what the site approved sending to this provider. Requests declare:
  `metadata` (plan, ask, mapping), `event_fields` (review, challenge, narrative, ask, mapping), `command_text`
  (command summary, mapping requests with command facts such as shapes and flags, and sessions that include command
  text), `identity` (plan: subject ids and the case title), `free_text_content` (analyst-written text: the plan
  request and case title, the ask question, challenged claim texts), `rule_request` (rule proposals). Per task:
  `assistant.plan` = metadata, identity, free_text_content; `assistant.ask` = metadata, event_fields,
  free_text_content; `discovery.challenge` = event_fields, free_text_content; `detection.mapping` = metadata,
  event_fields (+ command_text with command facts). Analyst text is redacted like record text before it is sent
  (control and format characters stripped first, then secrets; other identifiers get the run's pseudonyms). A request with any class the route is
  not approved for is refused before any I/O (`data_class_not_allowed`). Which classes each route may carry is a
  **site decision**.
- **Fallback**: `fallback_for` names this provider as the explicitly approved fallback for a task. Used only after
  an availability failure of the primary (`timeout`, `connection_failed`, `unavailable`) and only if approved for
  every data class of the request; policy failures never fall back. Approving a fallback route is a site decision.
- **Limits**: `max_concurrent` and `max_queued` (background calls are refused with `inference_limits_unset` until
  both are set), optional `requests_per_minute` / `tokens_per_minute` (unset: concurrency limit only).
- Test: `POST /api/v1/settings/models/{id}/test`; route readiness: `GET /api/v1/inference/status`.

### 9.4 ATT&CK / ATLAS snapshots (frameworks module)

Compose stores catalogs under the state mount (`ARGUS_FRAMEWORKS_DIR=/var/argus/state/frameworks`) and mounts
`${ARGUS_HOST_ROOT}/frameworks-supply` read-only at `/var/argus/frameworks-supply`
(`ARGUS_FRAMEWORKS_IMPORT_DIR`). With `frameworks` enabled, an admin imports a supplied snapshot:

```bash
sudo install -o root -g 10001 -m 0640 /opt/argus-supply/frameworks/attack/<file>.json /srv/argus/frameworks-supply/attack/
curl -sS -X POST https://<argus>/api/v1/frameworks/import -H 'Content-Type: application/json' -b <admin session> \
  -d '{"framework": "attack", "path": "attack/<file>.json", "sha256": "<sha256 from artifacts.toml>", "version": "<bundle version>"}'
```

`path` is relative to the supply mount; symlinks are followed but must stay inside it
(`422 path_outside_import_dir`, `422 file_missing`). The checksum is verified before parsing, the declared version
must match the bundle, and the catalog is activated atomically; any failure answers `422 import_rejected` with the
reason and leaves the active catalog unchanged. Nothing is fetched from the network. Every attempt is audited
(`frameworks.import`, `imported` / `rejected`). No restart is needed. Re-importing the same version with the same
checksum re-activates it. ATLAS is accepted as STIX only (ATLAS YAML needs PyYAML, not supplied).

`deploy/tools/backup.py` archives `state/frameworks/` (imported catalogs and `local_mappings.json`) together with
the database, so a restore brings both back.
Site policy mappings (`local_mappings.json` in the same directory) are likewise written only through the
library (`FrameworkCatalog.put_local_mapping`); the API reads them.

## 10. Retention

Policies: Settings > Retention or `GET/PUT /api/v1/settings/retention/{object_type}` (admin) with
`{"days": N}` or `{"days": null}` to unset. **Unset means kept until deleted by another rule; no period ships**
(site decision, P-007).

| Object type | Governs |
|---|---|
| `checkpoints` | Run data: committed windows and everything derived from them (analytics rows, candidates and reviews, coverage, summaries, correlation results, AI governance reviews, rule replays). When they expire, the run reports `expired`. |
| `findings` | Analyst-selected findings and versions. |
| `retained_evidence` | Preserved evidence excerpts (D-015). |
| `report_versions` | Signed report versions (D-016). |
| `exports` | Export records (an export never outlives its version). |
| `alerts` | Alerts. |
| `aigov_explanations` | AI governance explanations (12B). |
| `aigov_exceptions` | AI governance exception requests and decisions (12C). |

The expiry is computed **when a row is written**. Changing a policy affects new rows only; existing rows keep
the expiry they were written with. The worker deletes expired rows every `ARGUS_PURGE_INTERVAL_SECONDS`
(default 300 s); there is no manual purge command. Sessions and login throttle rows expire on their own timers.

Backups contain everything still present at backup time: retention on the live database does not reach backup
archives. Keep archive retention aligned with the site's policy (site decision).

## 11. Budgets and ceilings

Nothing ships with a production value. Where each is set:

| Budget | Where | Unset |
|---|---|---|
| Scratch per job / total | `ARGUS_SCRATCH_QUOTA_BYTES`, `ARGUS_SCRATCH_TOTAL_BYTES` (compose requires them) | Runs paused `scratch_quota_unset`. |
| Pipeline memory / batch rows | `ARGUS_PIPELINE_MEMORY_BYTES`, `ARGUS_PIPELINE_BATCH_ROWS` | Runs paused `pipeline_limits_unset`. |
| Per-run budgets: queries and transfer per source, rows, tokens, model requests, elapsed time | Entered by the analyst at launch (`argus.contracts.run_plan.Budgets`); raise-only revision with `PATCH /investigations/{id}/budgets` | Not bounded by that budget. |
| Model call and session limits | `discovery.json`, `assistant.json`, `frameworks.json`, `commands.json`, `rules.json`, `summaries.json` | Feature `*_unset`. |
| Provider concurrency, queue, rates | Model provider (section 9.3) | Background calls refused (`inference_limits_unset`). |
| Rule alert ceilings | Per rule at activation; global `ARGUS_ALERTS_RULE_DAILY_CEILING` | Global unset: no rule alert is created. |
| Login throttling | `ARGUS_LOGIN_*` | Engineering safety values (5 / 20 failures, 1 s doubling to 15 min); site may change. |

Measured values per run: `GET /api/v1/investigations/{id}/performance` (`docs/perf/measurement.md`).

## 12. Production publication (owner decisions)

- **D-014**: `ARGUS_ALERTS_PRODUCTION_ENABLED` stays `false` until the deployment owner authorizes production
  publication in writing. While false every alert is a local test-mode draft and production requests answer
  `403 production_publication_disabled` (audited). Even when true, a production alert needs a non-test run and the
  analyst's explicit choice. Check: `GET /api/v1/alerts/publication`.
- **D-020**: rule alerts additionally need an approved rollout (approver is not the author; shadow and replay
  evidence), an active activation, no global pause and room under the per-rule and global daily ceilings. While
  `ARGUS_ALERTS_RULE_DAILY_CEILING` is unset no rule alert is created (matches counted as suppressed
  `global_ceiling_unset`).
- Whatever the settings, the only publisher in this build is local (`LocalOnlyPublisher`): alerts stay in ARGUS;
  no notification, page or external case is sent.
- Who decides is a **site decision** (sign-off owners are not named, D-010). Record the authorization in the site
  change record before changing either variable.

## 13. Daily operation

| Check | How | Action |
|---|---|---|
| Health | `docker compose ps` (`healthy`); `GET /api/v1/health` | Recovery runbook if unhealthy. |
| Deployment self-check | `GET /api/v1/settings/diagnostics` (admin) | Mount not writable, CA missing, schema mismatch. |
| Source status | `GET /api/v1/sources/status` (`sources.read`: analysts and admins): last success / failure code, module status, affected analyses; active investigations only for callers with `investigations.read` (analysts, their own cases). Admins also: `GET /api/v1/settings/sources` (configuration checks and last connection test) and `POST /api/v1/sources/{id}/test` | Runbook "Source disconnected". |
| Module status | `GET /api/v1/modules` | Unexpected `absent`, `incompatible`, `dependency_missing`. |
| Model routes | `GET /api/v1/inference/status` | Runbook "Model unavailable". |
| Paused or failed runs | Investigations list and run control (`GET /investigations/{id}/control`: state, `error_code`, reason) | Runbook job-pause table. Only the run's analyst (case member) can resume; admins cannot read case content. |
| Rule rollout | `GET /api/v1/rollout` (admin, analyst or approver): production flag, global ceiling and pause, today's count, per-rule state, open operational warnings | Acknowledge warnings (`POST /rollout/warnings/{id}/acknowledge`); resuming is for approvers. |
| Purge | Automatic (section 10) | Nothing to run. |
| Backup | `deploy/tools/backup.py` (online-safe) on the site schedule (site decision) | `upgrade_rollback.md` section 2. |

## 14. Monitoring and logs

- `docker compose logs argus`. Logs carry event names, codes, ids, counts and paths; never secrets, tokens,
  prompts, model output, query text, response bodies or record content (`security_configuration.md` section 7).
  Do not raise log levels to DEBUG in production without reviewing the output.
- Worker events (`job.started`, `job.finished`, `job.recovered`, `job.not_started`, `worker.purged`,
  `worker.lease_*`, `worker.scratch_cleaned`), rule events (`rules.shadow`, `rules.rollout*`) and pipeline events
  are logged at INFO through `argus.*` loggers. The app factory (and `python -m argus.worker`) sends `argus.*` at
  INFO and above to stderr, one line per event: `<time> <LEVEL> <logger> <event> key=value ...` with whitelisted
  fields only (ids, states, counts, codes, `error_type`; `argus.worker.logs.ALLOWED_FIELDS`). Unsafe values print
  as `redacted`; exception messages and tracebacks are never printed, only `error_type`.
- Access logs are off by design (`--no-access-log`).
- Audit: every login, denial, setup attempt, approval and out-of-scope access is in the database `audit` table
  (metadata only). There is no audit API; read it from a backup copy, never from the live database while ARGUS
  runs (runbook "Database locked").

## 15. Backups

`deploy/tools/backup.py --root /srv/argus --out /backup/argus --app-version <tag>` writes a consistent archive
(SQLite online backup, `findings/`, `config/`, manifest with hashes) while ARGUS runs. Never included: `secrets/`,
`cursor.key`, `setup-token`, scratch, credential-looking config files. Archives hold case data and audit: store
them like the state mount (mode 0600). Restore and rollback: `upgrade_rollback.md` sections 4-5 and the recovery
runbook. Schedule and archive retention are site decisions.

## 16. Disabling or removing an optional component

| Component | How | Effect |
|---|---|---|
| Any optional module | Remove it from `ARGUS_ENABLED_MODULES`, `docker compose up -d` | Section 8 table; data kept. |
| A single source | Keep its module enabled and remove it from future scopes (scopes are approved per case); or remove its secret file so tests and runs fail closed (`secret_missing`) | Existing runs and findings kept. There is no source delete endpoint. |
| Model calls entirely | Disable `inference` (and `assistant`), or remove the provider's endpoint from `ARGUS_EGRESS_ALLOWLIST` | Model features report `unavailable`; nothing is sent. |
| One model route | Remove the task from the provider's `assignments` / `fallback_for` | `route_not_configured` for that task. |
| Rule alerts | Global pause (`POST /api/v1/rollout/pause`), or unset `ARGUS_ALERTS_RULE_DAILY_CEILING`, or `ARGUS_ALERTS_PRODUCTION_ENABLED=false`, or disable `alerts` (restart) | Disabling `alerts` stops rollout in jobs; disabling `rules` also stops shadow evaluation. |
| External alert intake | Remove `config/external_alerts.json` or the integration entry; restart | Every trigger refused. |
| Separate worker process | `ARGUS_WORKER_IN_PROCESS=true` (default) | One worker inside the API process. |

Site validation still required for this guide: every container step on the target host, a frameworks import with
real snapshots, the module disablement checks repeated on the deployed image (`GET /modules` and one request per
disabled module), and a backup/restore rehearsal with the site's own data volume.
