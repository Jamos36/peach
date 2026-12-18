"""21A acceptance suites reuse helpers that live next to the unit tests (tests/) and in this directory."""

import sys
from pathlib import Path

for _p in (Path(__file__).resolve().parent, Path(__file__).resolve().parents[1]):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def pytest_configure(config):
    config.addinivalue_line("markers", "acceptance: 21A integrated local acceptance (docs/validation/"
                                       "release_acceptance.md)")
