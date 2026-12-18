# Validation

- [`../../VALIDATION.md`](../../VALIDATION.md): the internal pilot record definition.
- [`internal_validation_checklist.md`](internal_validation_checklist.md): procedure, evidence, storage, owners and status recording for each check, plus the public contract checks that run in this checkout.
- [`pilot_procedure.md`](pilot_procedure.md): site procedure for the 18A pilot (`python -m argus.evaluation.pilot`) and the 18B adjudicated replay (`python -m argus.evaluation.replay_eval`); records stay in the intranet store.
- [`config_comparison.md`](config_comparison.md): site procedure for the 18C held-out configuration comparison (`python -m argus.evaluation.compare_configs collect|compare`); refuses tuning leakage; records stay in the intranet store.
- [`coverage_conformance.md`](coverage_conformance.md): cross-connector coverage matrix (04D) and the site validation procedure per connector.
- [`isolation_release_gate.md`](isolation_release_gate.md): **release gate** (20C). Scope enforcement, injected
  instructions, external model calls, cache leakage, analyst isolation, audit minimization and memory tooling:
  `cd backend && uv run pytest tests/contract/test_isolation_release_gate.py -rxX` (also part of the normal suite,
  marker `release_gate`). A failed check, or any open `20C-D` xfail, blocks release.
- [`release_acceptance.md`](release_acceptance.md): **21A release acceptance**. Traceability of every task and core
  feature to a passing local check or named blocker, connector verification state, observed results of the integrated
  acceptance suite (`cd backend && uv run pytest tests/acceptance -rxX`), explicit exceptions (`21A-D` ids) and the
  release decision rule; kept consistent by `python deploy/tools/acceptance_matrix.py`.
- Checkout hygiene: `cd backend && uv run pytest tests/contract` (scanner: `backend/src/argus/evaluation/hygiene.py`; reviewed false positives: `backend/tests/contract/allowlist.txt`).

Completed records and evidence stay inside the approved intranet environment. This directory holds procedure only.
