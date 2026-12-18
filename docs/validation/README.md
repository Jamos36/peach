# Validation

- [`../../VALIDATION.md`](../../VALIDATION.md): the internal pilot record definition.
- [`internal_validation_checklist.md`](internal_validation_checklist.md): procedure, evidence, storage, owners and status recording for each check, plus the public contract checks that run in this checkout.
- [`coverage_conformance.md`](coverage_conformance.md): cross-connector coverage matrix (04D) and the site validation procedure per connector.
- Checkout hygiene: `cd backend && uv run pytest tests/contract` (scanner: `backend/src/argus/evaluation/hygiene.py`; reviewed false positives: `backend/tests/contract/allowlist.txt`).

Completed records and evidence stay inside the approved intranet environment. This directory holds procedure only.
