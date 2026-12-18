"""21B: every model task a caller routes by is a known task (always listed by /inference/status) and every data
class a caller declares is a known data class."""

import importlib

import pytest

from argus.inference.config import KNOWN_DATA_CLASSES, KNOWN_TASKS

# (module, task constant, data-class constant) of every model caller.
CALLERS = [
    ("argus.api.conversation_routes", "TASK", "DATA_CLASSES"),
    ("argus.assistant.plans", "TASK", "DATA_CLASSES"),
    ("argus.commands.summary", "TASK", "DATA_CLASSES"),
    ("argus.correlation.narrative", "TASK", None),
    ("argus.frameworks.mapping", "TASK", "DATA_CLASSES"),
    ("argus.inference.scoped", "TASK", None),
    ("argus.inference.scoped", "CHALLENGE_TASK", None),
    ("argus.discovery.semantic", "EMBEDDING_TASK", "DATA_CLASS"),
    ("argus.rules.proposal", "TASK", "DATA_CLASSES"),
]


@pytest.mark.parametrize(("module", "task", "classes"), CALLERS)
def test_callers_use_known_tasks_and_data_classes(module, task, classes):
    m = importlib.import_module(module)
    assert getattr(m, task) in KNOWN_TASKS
    if classes:
        declared = getattr(m, classes)
        assert set([declared] if isinstance(declared, str) else declared) <= set(KNOWN_DATA_CLASSES)


def test_proposals_and_questions_are_known():
    assert {"assistant.ask", "rules.proposal"} <= set(KNOWN_TASKS)
    assert "rule_request" in KNOWN_DATA_CLASSES
