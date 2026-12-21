"""Pydantic models used by the MCP tool signatures."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class QueryTransactionParams(BaseModel):
    """Parameters accepted by :func:`query_transactions` and
    :func:`get_spending_by_category`.

    Attributes:
        dataset_id: Optional dataset ID to scope the query to a specific
            dataset's ES alias.  When ``None``, the query targets the
            global ``financial-transactions-active`` alias (single-dataset
            deployments).  Multi-dataset deployments should always pass
            an explicit dataset_id.
        start_date: Inclusive start date in ``YYYY-MM-DD`` format.
        end_date: Inclusive end date in ``YYYY-MM-DD`` format.
        type: Transaction type -- ``"Expense"``, ``"Income"``, or
            ``"Transfer"``.
        category: Category filter, e.g. ``"Food & Drink"``, ``"Loan"``.
        source_account: Source / account filter, e.g. ``"BNI"``.
        source_name: Legacy alias for :attr:`source_account`.  Kept so
            existing MCP clients that still pass ``source_name`` do not
            break; a :meth:`model_validator` folds the two together
            (``source_account`` wins when both are supplied).
        aggregation: Group results by ``"daily"``, ``"weekly"``, or
            ``"monthly"``.
        limit: Maximum number of raw records to return (default 50,
            minimum 1, maximum 10000).  Out-of-range values and ``None``
            are rejected by validation; they never silently fall back to
            the default.
    """

    # Dataset scoping
    dataset_id: Optional[str] = None

    # Query filters
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    type: Optional[str] = None
    category: Optional[str] = None
    source_account: Optional[str] = None
    # Legacy alias kept for backwards compatibility with existing MCP
    # clients that were written against the old parameter name.
    source_name: Optional[str] = None
    aggregation: Optional[str] = None
    limit: int = Field(default=50, ge=1, le=10000)

    @model_validator(mode="after")
    def _fold_and_validate(self) -> "QueryTransactionParams":
        """Fold ``source_name`` into ``source_account`` and reject inverted date ranges.

        Both checks run at model-construction time, before any Elasticsearch
        call can occur.  Equal dates, single-endpoint ranges, and
        fully-omitted ranges are all accepted.
        """
        if self.source_name and not self.source_account:
            self.source_account = self.source_name
            self.source_name = None
        if (
            self.start_date is not None
            and self.end_date is not None
            and self.start_date > self.end_date
        ):
            raise ValueError(
                "start_date must not be after end_date "
                f"(got start_date={self.start_date!r}, end_date={self.end_date!r})"
            )
        return self

    @property
    def effective_source_account(self) -> Optional[str]:
        """The source-account filter to actually query on."""
        return self.source_account

    @field_validator("start_date", "end_date")
    @classmethod
    def validate_date(cls, v: Optional[str]) -> Optional[str]:
        """Ensure dates are in ``YYYY-MM-DD`` format."""
        if v is None:
            return v
        try:
            datetime.strptime(v, "%Y-%m-%d")
            return v
        except ValueError:
            raise ValueError("Invalid date format. Use YYYY-MM-DD")

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: Optional[str]) -> Optional[str]:
        """Ensure ``type`` is one of the canonical values when provided."""
        valid = ("Expense", "Income", "Transfer")
        if v is not None and v not in valid:
            raise ValueError(f"type must be one of: {valid}")
        return v

    @field_validator("aggregation")
    @classmethod
    def validate_aggregation(cls, v: Optional[str]) -> Optional[str]:
        """Ensure ``aggregation`` is one of the supported intervals."""
        valid = ("daily", "weekly", "monthly", None)
        if v not in valid:
            raise ValueError(f"aggregation must be one of: {valid[:-1]}")
        return v
