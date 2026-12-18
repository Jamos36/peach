"""Contract suites reuse the adapter fakes and worker helpers that live next to the unit tests (tests/)."""

import sys
from pathlib import Path

_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)


def pytest_configure(config):
    # 20C: the isolation release gate runs in the normal suite; `-m release_gate` selects it alone.
    config.addinivalue_line("markers", "release_gate: isolation release gate (20C); a failure blocks release")
