"""Domain models for the coding-trend table.

Free of any import from :mod:`qfa.domain.models`, which imports
:class:`CodingTrendTable`; the reverse import would be circular.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: Supported granularities for the coding-trend table's period bucketing.
#:
#: Lives in :mod:`qfa.domain.coding_trend_models` (rather than alongside
#: the bucketing logic in :mod:`qfa.services.coding_trends`) so that
#: settings and request models — which sit outside ``qfa.services`` —
#: can reference the type without creating a layering loop.
TrendPeriod = Literal["day", "week", "month"]


class CodingTrendCell(BaseModel):
    """One (code, period, count) cell of the coding-trend table."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(description="Coding label (per the coding framework).")
    period: str = Field(
        description=(
            "Time period bucket label. Shape depends on the granularity:"
            " ``YYYY-MM-DD`` for day, ``YYYY-Www`` (ISO week) for week,"
            " ``YYYY-MM`` for month."
        )
    )
    count: int = Field(
        ge=0, description="Number of records coded with this code in this period."
    )


class CodingTrendTable(BaseModel):
    """Deterministic, non-LLM count of codes over time periods.

    Built from feedback-record metadata. When metadata is absent the table is
    omitted (``None`` at call sites).
    """

    model_config = ConfigDict(frozen=True)

    periods: tuple[str, ...] = Field(
        description="Sorted, de-duplicated period buckets covered by the table.",
    )
    cells: tuple[CodingTrendCell, ...] = Field(
        description="Per-(code, period) counts. Empty when no codes were found.",
    )
