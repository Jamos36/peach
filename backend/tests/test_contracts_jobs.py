import pytest

from argus.contracts import ALLOWED_TRANSITIONS, IllegalTransition, JobState, transition


def test_happy_path():
    s = JobState.draft
    for nxt in (JobState.estimated, JobState.queued, JobState.running, JobState.complete):
        s = transition(s, nxt)
    assert s is JobState.complete


@pytest.mark.parametrize(
    "src,dst",
    [
        (JobState.draft, JobState.running),
        (JobState.queued, JobState.complete),
        (JobState.complete, JobState.running),
        (JobState.cancelled, JobState.queued),
        (JobState.running, JobState.draft),
    ],
)
def test_illegal_transitions_raise(src, dst):
    with pytest.raises(IllegalTransition):
        transition(src, dst)


def test_pause_resume_and_retry_paths():
    assert transition(JobState.running, JobState.paused) is JobState.paused
    assert transition(JobState.paused, JobState.running) is JobState.running
    assert transition(JobState.paused, JobState.queued) is JobState.queued
    assert transition(JobState.failed, JobState.queued) is JobState.queued
    assert transition(JobState.partial, JobState.queued) is JobState.queued


def test_terminal_states_and_table_covers_every_state():
    assert set(ALLOWED_TRANSITIONS) == set(JobState)
    assert ALLOWED_TRANSITIONS[JobState.complete] == frozenset()
    assert ALLOWED_TRANSITIONS[JobState.cancelled] == frozenset()
