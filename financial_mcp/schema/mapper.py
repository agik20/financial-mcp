"""Source-to-canonical column mapping.

The mapper takes a :class:`~financial_mcp.schema.profiler.FileProfile` and
produces a :class:`ColumnMapping` that records which source column maps to
each canonical field.  Ambiguous mappings (two source columns both matching
the same canonical alias, or a required canonical field with no source
column) are surfaced explicitly rather than silently resolved.
"""

from dataclasses import dataclass, field as dc_field
from typing import Any, Dict, List, Optional

from financial_mcp.schema.aliases import ALIAS_TABLE, match_aliases, normalise_name
from financial_mcp.schema.profiler import FileProfile


@dataclass
class MappingIssue:
    canonical: str
    issue: str  # "ambiguous" | "missing_required" | "unmapped"
    detail: str = ""


@dataclass
class ColumnMapping:
    """Maps source column names -> canonical field names.

    ``source_to_canonical``: {source column name: canonical field}
    ``canonical_to_source``: {canonical field: source column name or None}
    ``issues``: list of :class:`MappingIssue` that must be resolved before
    the mapping can be persisted for a dataset.
    ``auto``: True when no issues remain.
    """

    source_to_canonical: Dict[str, str] = dc_field(default_factory=dict)
    canonical_to_source: Dict[str, Optional[str]] = dc_field(default_factory=dict)
    issues: List[MappingIssue] = dc_field(default_factory=list)
    auto: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_to_canonical": self.source_to_canonical,
            "canonical_to_source": self.canonical_to_source,
            "issues": [
                {"canonical": i.canonical, "issue": i.issue, "detail": i.detail}
                for i in self.issues
            ],
            "auto": self.auto,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ColumnMapping":
        mapping = cls(
            source_to_canonical=d.get("source_to_canonical", {}),
            canonical_to_source=d.get("canonical_to_source", {}),
            auto=d.get("auto", False),
        )
        for i in d.get("issues", []):
            mapping.issues.append(MappingIssue(**i))
        return mapping


# Canonical fields that must be present for any dataset to be ingestible.
REQUIRED_CANONICAL: List[str] = [
    "transaction_date",
    "amount",
    "transaction_type",
]

# Canonical fields that are optional (may be missing; capability profile
# will mark dependent tools as partial/unsupported when absent).
OPTIONAL_CANONICAL: List[str] = [
    "description",
    "category",
    "sub_category",
    "source_account",
    "destination_account",
    "signed_amount",
    "pay_cycle",
    "transaction_id",
    "parent_category",
]


def auto_map(profile: FileProfile) -> ColumnMapping:
    """Build the best-effort automatic mapping for *profile*.

    A source column is mapped to a canonical field when exactly one
    canonical field's alias set contains it.  When a source column matches
    multiple canonical alias sets (e.g. "type" matches transaction_type
    AND is not ambiguous with anything else here) it is mapped to the most
    specific canonical name.  Two source columns matching the same
    canonical field produces an ``ambiguous`` issue.
    """
    matched = match_aliases(profile.header)
    mapping = ColumnMapping()

    # Reverse: source column -> list of canonicals it matches
    source_matches: Dict[str, List[str]] = {h: [] for h in profile.header}
    for canon, sources in matched.items():
        for src in sources:
            source_matches[src].append(canon)

    for src, canons in source_matches.items():
        if len(canons) == 1:
            mapping.source_to_canonical[src] = canons[0]
        elif len(canons) > 1:
            # Prefer the exact-name match over alias match when one exists.
            norm = normalise_name(src)
            exact = [c for c in canons if normalise_name(c) == norm]
            if len(exact) == 1:
                mapping.source_to_canonical[src] = exact[0]
            else:
                mapping.issues.append(
                    MappingIssue(
                        canonical=canons[0],
                        issue="ambiguous",
                        detail=(
                            f"source column {src!r} matches canonical fields "
                            f"{canons}; explicit mapping required"
                        ),
                    )
                )

    # Build canonical_to_source from the resolved source_to_canonical
    for canon in list(ALIAS_TABLE.keys()):
        sources = [s for s, c in mapping.source_to_canonical.items() if c == canon]
        mapping.canonical_to_source[canon] = sources[0] if sources else None
        if len(sources) > 1:
            mapping.issues.append(
                MappingIssue(
                    canonical=canon,
                    issue="ambiguous",
                    detail=f"multiple source columns {sources} map to {canon!r}",
                )
            )

    # Flag missing required canonical fields
    for req in REQUIRED_CANONICAL:
        if mapping.canonical_to_source.get(req) is None:
            mapping.issues.append(
                MappingIssue(
                    canonical=req,
                    issue="missing_required",
                    detail=f"required canonical field {req!r} has no source column",
                )
            )

    mapping.auto = len(mapping.issues) == 0
    return mapping


def resolve_ambiguities(
    mapping: ColumnMapping,
    user_choices: Dict[str, str],
) -> ColumnMapping:
    """Apply explicit user overrides: {source_column: canonical_field}.

    After resolution, the mapping is re-checked for remaining issues.
    A mapping with no remaining issues is marked ``auto=True`` (meaning:
    fully resolved, no action required).
    """
    for src, canon in user_choices.items():
        if canon == "":
            # explicit unmapped
            mapping.source_to_canonical.pop(src, None)
        else:
            if src in mapping.source_to_canonical:
                del mapping.source_to_canonical[src]
            mapping.source_to_canonical[src] = canon
    # rebuild canonical_to_source
    for canon in list(ALIAS_TABLE.keys()):
        sources = [s for s, c in mapping.source_to_canonical.items() if c == canon]
        mapping.canonical_to_source[canon] = sources[0] if sources else None
    # clear resolved issues; re-detect
    mapping.issues = []
    source_matches: Dict[str, List[str]] = {h: [] for h in list(mapping.source_to_canonical.keys())}
    for src, canon in mapping.source_to_canonical.items():
        source_matches.setdefault(src, []).append(canon)
    for canon, srcs in [
        (c, [s for s, cc in mapping.source_to_canonical.items() if cc == c])
        for c in ALIAS_TABLE
    ]:
        if len(srcs) > 1:
            mapping.issues.append(
                MappingIssue(canonical=canon, issue="ambiguous",
                            detail=f"multiple source columns {srcs} map to {canon!r}")
            )
    for req in REQUIRED_CANONICAL:
        if mapping.canonical_to_source.get(req) is None:
            mapping.issues.append(
                MappingIssue(canonical=req, issue="missing_required",
                            detail=f"required canonical field {req!r} has no source column")
            )
    mapping.auto = len(mapping.issues) == 0
    return mapping


def apply_mapping(row: Dict[str, Any], mapping: ColumnMapping) -> Dict[str, Any]:
    """Return a new dict with keys renamed from source column names to
    canonical field names, using *mapping*.  Keys not in the mapping are
    passed through unchanged.
    """
    out: Dict[str, Any] = {}
    for key, val in row.items():
        canon = mapping.source_to_canonical.get(key, key)
        out[canon] = val
    return out
