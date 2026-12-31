"""Tests for the coding-trend domain models."""

from qfa.domain.coding_trend_models import (
    CodingTrendCell,
    CodingTrendTable,
)


def test_coding_trend_table_round_trips_cells() -> None:
    """``CodingTrendTable`` preserves the (code, period, count) cells it is built from.

    Why: the table holds exact counts, not LLM output, so callers can
    rely on them.
    """
    table = CodingTrendTable(
        periods=("2024-01", "2024-02"),
        cells=(
            CodingTrendCell(code="Water", period="2024-01", count=3),
            CodingTrendCell(code="Water", period="2024-02", count=1),
        ),
    )
    assert table.periods == ("2024-01", "2024-02")
    assert table.cells[0].count == 3
