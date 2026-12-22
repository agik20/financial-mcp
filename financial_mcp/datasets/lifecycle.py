"""Dataset lifecycle state machine.

Defines the legal state transitions for a dataset.  Invalid transitions
raise :class:`InvalidTransition` rather than being silently accepted.
"""

from typing import Dict, FrozenSet, Set

from financial_mcp.datasets.models import DatasetStatus

# Map of state -> set of states it may legally move to.
_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    DatasetStatus.CREATED: frozenset({
        DatasetStatus.PROFILING,
        DatasetStatus.MAPPING_REQUIRED,
        DatasetStatus.VALIDATED,
        DatasetStatus.ACTIVE,  # F-060.1: direct first ingestion via run_ingest()
        DatasetStatus.DELETING,
    }),
    DatasetStatus.PROFILING: frozenset({
        DatasetStatus.MAPPING_REQUIRED,
        DatasetStatus.VALIDATED,
        DatasetStatus.FAILED,
        DatasetStatus.CREATED,   # back out without mapping
    }),
    DatasetStatus.MAPPING_REQUIRED: frozenset({
        DatasetStatus.VALIDATED,
        DatasetStatus.FAILED,
        DatasetStatus.CREATED,
    }),
    DatasetStatus.VALIDATED: frozenset({
        DatasetStatus.INGESTING,
        DatasetStatus.CREATED,
        DatasetStatus.DELETING,
    }),
    DatasetStatus.INGESTING: frozenset({
        DatasetStatus.ACTIVE,
        DatasetStatus.FAILED,
        DatasetStatus.VALIDATED,  # back to validated on failure
    }),
    DatasetStatus.ACTIVE: frozenset({
        DatasetStatus.INGESTING,   # re-ingest
        DatasetStatus.DELETING,
    }),
    DatasetStatus.FAILED: frozenset({
        DatasetStatus.VALIDATED,   # retry after fixing
        DatasetStatus.CREATED,
        DatasetStatus.DELETING,
    }),
    DatasetStatus.DELETING: frozenset({
        DatasetStatus.DELETED,
    }),
    DatasetStatus.DELETED: frozenset(),  # terminal
}


class InvalidTransition(Exception):
    """Raised when a dataset is asked to move to an illegal state."""

    def __init__(self, current: str, target: str) -> None:
        super().__init__(f"Cannot move dataset from {current!r} to {target!r}")
        self.current = current
        self.target = target


def can_transition(current: str, target: str) -> bool:
    return target in _TRANSITIONS.get(current, frozenset())


def assert_transition(current: str, target: str) -> None:
    if not can_transition(current, target):
        raise InvalidTransition(current, target)


def allowed_transitions(current: str) -> Set[str]:
    return set(_TRANSITIONS.get(current, frozenset()))
