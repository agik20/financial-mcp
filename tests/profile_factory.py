"""Shared test helpers for constructing *valid* ``CapabilityProfile`` objects.

Phase 6.2.4 (Defect B): :class:`~financial_mcp.datasets.models.CapabilityProfile`
now enforces the canonical field partition at the model boundary::

    available_fields | missing_fields == SOURCE_CANONICAL_ALL
    available_fields & missing_fields == set()

Test fixtures that only care about ``tools`` / ``prompts`` / coverage must
still produce a partition-valid profile.  :func:`make_profile` fills the
canonical partition automatically so each test does not have to repeat it.
"""

from __future__ import annotations

from typing import Iterable, Optional

from financial_mcp.datasets.models import CapabilityProfile
from financial_mcp.schema.capability import SOURCE_CANONICAL_ALL


def partition_for(available: Iterable[str]):
    """Return ``(available_fields, missing_fields)`` covering the canonical
    set, given the *available* subset.  Deterministic (sorted)."""
    available_set = set(available)
    canonical = set(SOURCE_CANONICAL_ALL)
    unknown = available_set - canonical
    if unknown:
        raise ValueError(f"non-canonical fields in available: {sorted(unknown)}")
    return (
        sorted(available_set),
        sorted(canonical - available_set),
    )


def make_profile(
    dataset_id: str,
    *,
    available_fields: Optional[Iterable[str]] = None,
    **kwargs,
) -> CapabilityProfile:
    """Build a partition-valid ``CapabilityProfile``.

    *available_fields* defaults to an empty set (every canonical field
    missing) when not supplied, so ``tools``/``prompts``-only fixtures stay
    terse.  Any other ``CapabilityProfile`` keyword (``tools``,
    ``prompts``, ``transaction_month_coverage``, ``coverage_computed``,
    ``computed_at``, ``notes``) is forwarded unchanged.

    Phase 6.2.4 (Defect A): when *transaction_month_coverage* is supplied
    explicitly (including ``[]`` → CONFIRMED_EMPTY) and
    ``coverage_computed`` is not given, the computed flag defaults to
    ``True`` — a fixture that names a coverage list is asserting that the
    producer ran.
    """
    available, missing = partition_for(available_fields or ())
    if "transaction_month_coverage" in kwargs and "coverage_computed" not in kwargs:
        kwargs["coverage_computed"] = True
    return CapabilityProfile(
        dataset_id=dataset_id,
        available_fields=available,
        missing_fields=missing,
        **kwargs,
    )
