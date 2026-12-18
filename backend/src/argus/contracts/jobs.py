from enum import StrEnum


class JobState(StrEnum):
    draft = "draft"
    estimated = "estimated"
    queued = "queued"
    running = "running"
    complete = "complete"
    partial = "partial"
    paused = "paused"
    failed = "failed"
    cancelled = "cancelled"


_S = JobState
ALLOWED_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    _S.draft: frozenset({_S.estimated, _S.cancelled}),
    _S.estimated: frozenset({_S.draft, _S.queued, _S.cancelled}),  # draft = revise scope/budget
    _S.queued: frozenset({_S.running, _S.paused, _S.cancelled}),
    _S.running: frozenset({_S.complete, _S.partial, _S.paused, _S.failed, _S.cancelled}),
    _S.paused: frozenset({_S.queued, _S.running, _S.cancelled}),  # resume
    _S.failed: frozenset({_S.queued, _S.cancelled}),  # retry from last durable boundary
    _S.partial: frozenset({_S.queued}),  # scoped resume of remaining windows
    _S.complete: frozenset(),
    _S.cancelled: frozenset(),
}


class IllegalTransition(ValueError):
    pass


def transition(current: JobState, target: JobState) -> JobState:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise IllegalTransition(f"job cannot move from {current} to {target}")
    return target
