# Configuration comparison procedure (18C)

Site procedure for comparing approved configuration versions on held-out adjudicated cases. **Procedure only.** Every input, collection and result stays in the approved intranet validation store (`internal_validation_checklist.md`, Storage). The repository may hold the record reference, statuses, counts and dates. Nothing here is run with synthetic subjects, generated activity or invented incidents. If a real input is missing, the metric is `unknown` or the check is `unavailable` (D-008, D-011). Until the site record exists, 18C stays `site_pending`.

The harness is `python -m argus.evaluation.compare_configs`. It reuses the 18A/18B guards. It refuses operator files and output inside this checkout or any git working tree, reads the session token from a file or `$ARGUS_SESSION_TOKEN`, and never overwrites an earlier record.

Local evidence (no site data): `cd backend && uv run pytest tests/test_evaluation_compare.py`.

## Prerequisites

- 18B replay records for the rule revisions being compared (evidence accuracy and alert burden per revision come from 18B; 18C records and verifies the revision hashes).
- 08C and 09C deployed (challenge, reconciliation). 19A usage available for token counts (`/usage`).
- The adjudicated case list, with each case's family and split, fixed **before** any configuration is collected. Record who assigned the split and when.

## 1. Fix the split before looking at results

Each case is `tuning` (used, or available, when the configurations were tuned) or `held_out`. Also declare anything else that was used in tuning: `tuning.families` and `tuning.periods`.

The harness refuses the whole comparison (`leakage`, listing the case indices) unless every held-out case either:

- starts (its scope interval and every adjudicated period) at or after the end of every tuning period, including the tuning cases' intervals and periods (**later-period split**), or
- belongs to a family that was never used in tuning (**disjoint family**).

Negative cases have no family, so they qualify only by later period. A case listed on both sides is refused. If nothing is declared as tuning (no tuning cases, families or periods), the harness refuses with `tuning_undeclared`.

**Unseen families** (`unseen_families`) are families flagged as never used in tuning. A flagged family that appears in tuning is refused (`unseen_family_used_in_tuning`). Unknown-pattern discovery is evaluated only on held-out positive cases of flagged families. With none, it is reported `not_evaluable` with the reason.

## 2. Collect each configuration

A deployment holds one discovery configuration at a time and reads the analytics configuration when a run starts. So collect each configuration separately:

1. Install the approved `analytics.json` and `discovery.json` for the configuration (`deploy/` guide; same envelope: `approved`, `approved_by`, `version`, `config`). Restart if the discovery file changed.
2. Run, or re-run, the held-out case scopes under it (test runs, same subjects, sources and intervals as adjudicated). Note the run ids per case.
3. Collect promptly. Candidates are computed from the run's expiring deviations.

Create the record key once per comparison, in the store and outside any checkout: `head -c 32 /dev/urandom > /store/.../record.key` (at least 32 bytes; `chmod 600`). Every collection and the comparison input name the same key file. Subject references are kept only as HMAC-SHA256 digests under this key, so they cannot be tested against guessed names without it. A comparison refuses collections made under another key (`record_key_mismatch`).

Spec (JSON, in the store):

```json
{"label": "cfg-a", "record_key_file": "/store/.../record.key", "analytics_file": "/store/.../analytics.json", "discovery_file": "/store/.../discovery.json",
 "rules": [{"rule_id": "...", "revision": 1, "revision_hash": "<sha256>"}], "job_ids": ["..."]}
```

```bash
python -m argus.evaluation.compare_configs collect --spec /store/.../cfg-a.spec.json --out /store/records \
  --base-url https://argus.internal --session-file /store/.../analyst.token [--ca-bundle /path/ca.pem]
```

The collection is read-only. The client has no write allowlist and requests no model review. It reads only the statistics-only candidate list. For each run, it records:

- the ranked candidate windows: rank, the subject as a keyed digest (record key), the period and the count of gap days;
- an analytics check: the parameters the run recorded against the approved file. The result is `match`, `mismatch` with the differing fields, or `unavailable`;
- a partial discovery check: `review_top_k` and `max_candidates` only, because the deployment does not expose its discovery configuration. The operator remains responsible for the installed file;
- `/usage` token totals and the 09C reconciliation summary.

It also records the record key id (not the key), the configuration hashes and version labels, the file SHA-256s, the rule revisions (`verified`, `hash_mismatch` or `unavailable`) and `GET /version`. It writes `<label>.collection.json` and `.md`.

## 3. Compare (offline)

Input (JSON, in the store; schema in `backend/src/argus/evaluation/compare_configs.py`):

```json
{"comparison_ref": "IVR-<site>-<n>", "selection_description": "<how the cases were selected>",
 "tuning": {"families": [], "periods": []}, "unseen_families": [], "min_cases_per_family": null,
 "cases": [{"case_ref": "...", "adjudication_ref": "...", "family": "...", "split": "held_out",
            "selection_method": "...", "label": "positive", "periods": [{"start": "...Z", "end": "...Z", "subject_refs": []}],
            "interval": {"start": "...Z", "end": "...Z"}, "job_ids": {"cfg-a": ["..."], "cfg-b": ["..."]}}],
 "configurations": [{"label": "cfg-a", "collection_file": "/store/records/cfg-a.collection.json"}],
 "budget": {"kind": "top_k_per_subject", "k": 1}, "minutes_per_window": null, "tolerance_days": 0,
 "review_log_file": null, "record_key_file": "/store/.../record.key"}
```

The budget, tolerance and minutes are placeholders. The reviewer sets them **before** collection (P-007). Budget kinds:

- `top_k_per_subject`: K windows per subject;
- `top_k_per_case`: K windows per case scope;
- `minutes_per_case`: `minutes` divided by `minutes_per_window`, rounded down, gives K windows per case scope.

`review_log_file` is optional. It lists analyst review sessions, taken from analyst timestamps, as `[{"case_ref", "configuration", "started_at", "ended_at"}]`.

```bash
python -m argus.evaluation.compare_configs compare --input /store/.../comparison.json --out /store/records
```

Writes `<comparison_ref>.comparison.json` and `.md`. Case and adjudication references, labels and subject references do not leave the process. The record uses case indices.

| Published item | Definition and denominator |
|---|---|
| Label counts | Per split, family and label (`unknown` for unlabeled) |
| Selection bias | The operator's description. Counts per selection method and split. Held-out cases per family. Families below the reviewer's `min_cases_per_family` (`not assessed` when unset). Tuning families and unseen families without held-out cases |
| Precision at review budget | Relevant windows within budget / windows within budget. Also / budget slots (K × case scopes, or K × subjects with at least one window). Labeled held-out cases only |
| Missed cases | Of positive held-out cases with adjudicated periods: no relevant window within budget, and at any rank |
| Relevant | Window of a positive case that overlaps an adjudicated period (of its listed subjects, when the period lists any) after widening by `tolerance_days` on each side. Half-open intervals |
| Review minutes | Per case scope: measured from the review log, else windows within budget × `minutes_per_window`, else unknown. The total is given only when every scope has a basis; otherwise the state is `partial` or `unknown` |
| Tokens | `/usage` sums over the collected runs. `unknown` if any run lacks usage. `lower bound` if any request was unmeasured |
| Coverage | 09C reconciliation states, subject-days and omitted subject-days over runs. Windows with gap days |
| Unknown-pattern discovery | Missed cases and precision on held-out positive cases of unseen families, or `not_evaluable` |
| Versioned results | Results version, input and collection SHA-256s, analytics and discovery version labels and config hashes, rule revision hashes and their verification, application and contract versions. Flags application versions that differ across collections |

Metrics are given twice:

- **paired**: cases evaluable under every configuration. Use these for the comparison;
- **unpaired**: each configuration's own evaluable cases.

A case is excluded from a configuration, and counted by reason, when:

- its runs were not collected (`not_collected`);
- its runs were made under another analytics configuration (`analytics_mismatch`, `analytics_unavailable`);
- its candidates were unavailable (`candidates_unavailable`).

Unlabeled cases and positive cases without periods are excluded from the label-based metrics and counted.

## 4. Record and claims

Record in the internal record: the comparison reference, the split assignment reference, the label counts, the selection bias section, each metric with its denominator, exclusions, and the versioned results.

Every record carries this statement: *sample only, no generalization*. Do not quote a metric without its denominator. Do not extend a result to other periods, families, subjects or deployments. Do not present a difference between configurations as significant: the harness computes no significance test. Small paired sets stay small.

## What stays site-only

Everything that needs real data stays at the site:

- installing and approving the configurations, and running the case scopes;
- the adjudicated cases, families, split assignment and review log;
- collection against the deployment, the comparison and the reviewer's sign-off.

Locally, only the harness logic is tested, with structural fixtures.
