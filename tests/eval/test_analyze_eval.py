"""Tests for the pure helpers in ``eval/analyze_eval.py``.

No test here calls the network: the task itself (``_make_analyze``) is
only checked for its ``async`` shape, since exercising an HTTP call
would need a live backend. Fake Langfuse items are
``SimpleNamespace(input=..., metadata=...)``, matching how the real
``DatasetItem`` is read.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import analyze_eval
from analyze_eval import (
    _make_analyze,
    _read_judge_model,
    build_request_body,
    load_records,
    outcome_of,
    read_judge_scores,
    resolve_records,
    save_answers,
)


def _case(records_dataset: str, records_version: str) -> SimpleNamespace:
    return SimpleNamespace(
        metadata={
            "records_dataset": records_dataset,
            "records_version": records_version,
        }
    )


def _record_item(record_id: str, content: str, created: str) -> SimpleNamespace:
    return SimpleNamespace(
        input={"id": record_id, "content": content, "metadata": {"created": created}}
    )


@dataclass
class _FakeDataset:
    items: list[Any]


@dataclass
class _FakeLangfuse:
    """Records each ``get_dataset`` call so a test can assert on the calls made."""

    datasets: dict[tuple[str, datetime], _FakeDataset]
    calls: list[tuple[str, datetime]] = field(default_factory=list)

    def get_dataset(self, name: str, *, version: datetime) -> _FakeDataset:
        self.calls.append((name, version))
        return self.datasets[(name, version)]


def test_load_records_fetches_each_records_dataset_version_pair_once() -> None:
    version = datetime(2026, 9, 29, 9, 12, 44, 512000, tzinfo=UTC)
    version_str = version.isoformat()
    item_a = _record_item("en-0001", "hello", "2026-07-01T00:00:00Z")
    item_b = _record_item("en-0002", "world", "2026-07-02T00:00:00Z")
    fake = _FakeLangfuse(
        {("feedback/records-en-v1", version): _FakeDataset([item_a, item_b])}
    )
    cases = [
        _case("feedback/records-en-v1", version_str),
        _case("feedback/records-en-v1", version_str),  # same pair: fetched once
    ]

    records = load_records(fake, cases)

    assert fake.calls == [("feedback/records-en-v1", version)]
    assert records == {
        ("feedback/records-en-v1", version_str): {
            "en-0001": item_a.input,
            "en-0002": item_b.input,
        }
    }


def test_resolve_records_keeps_order_and_raises_on_an_unknown_id() -> None:
    records = {"en-0001": {"id": "en-0001"}, "en-0002": {"id": "en-0002"}}

    assert resolve_records(records, ["en-0002", "en-0001"]) == [
        {"id": "en-0002"},
        {"id": "en-0001"},
    ]

    with pytest.raises(KeyError, match="en-0099"):
        resolve_records(records, ["en-0099"])


def test_build_request_body_sends_only_the_allowed_keys() -> None:
    records = [
        {
            "id": "en-0001",
            "content": "hello",
            "metadata": {"created": "2026-07-01T00:00:00Z", "coding_level_1": "Food"},
        }
    ]

    body = build_request_body("Summarise", "single_pass", "English", records)

    assert body == {
        "prompt": "Summarise",
        "mode": "single_pass",
        "output_language": "English",
        "feedback_records": [
            {
                "id": "en-0001",
                "content": "hello",
                "metadata": {"created": "2026-07-01T00:00:00Z"},
            }
        ],
    }
    assert "anonymize" not in body
    assert "espo_feedback_base_url" not in body
    assert "url_id" not in body
    assert "coding_level_1" not in body["feedback_records"][0]["metadata"]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        pytest.param(200, {}, "ok", id="200"),
        pytest.param(413, None, "payload_too_large", id="413"),
        pytest.param(
            422,
            {"error": {"code": "content_policy_violation"}},
            "content_filtered",
            id="422-content-policy-violation",
        ),
        pytest.param(
            422,
            {"error": {"code": "validation_error"}},
            "error",
            id="422-validation-error",
        ),
        pytest.param(500, None, "error", id="500"),
    ],
)
def test_outcome_of(status: int, body: dict[str, Any] | None, expected: str) -> None:
    assert outcome_of(status, body) == expected


def test_make_analyze_returns_a_coroutine_function() -> None:
    """A sync task would make Langfuse run every case one at a time."""
    task = _make_analyze("http://example.test", "key", {})

    assert inspect.iscoroutinefunction(task)


def _item_result(prompt_id: str, output: dict[str, Any]) -> SimpleNamespace:
    item = SimpleNamespace(
        input={"prompt_id": prompt_id, "record_ids": ["en-0001", "en-0002"]},
        metadata={"language": "en"},
        expected_output={"family": "needs", "required": ["food"]},
    )
    return SimpleNamespace(item=item, output=output)


def test_save_answers_writes_one_line_per_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(analyze_eval, "ANSWERS_DIR", tmp_path / "analyze-runs")
    item_results = [
        _item_result(
            "P02",
            {
                "outcome": "ok",
                "analysis": "## Food\nen-0001.",
                "faithfulness": 0.9,
                "uncertainty_explanation": "en-0002 is weakly grounded.",
            },
        ),
        _item_result("P03", {"outcome": "payload_too_large", "status": 413}),
    ]

    path = save_answers(item_results, "cases-frequent-en-v1-full-20260929-120000")

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines[0] == {
        "case": "P02-en",
        "outcome": "ok",
        "analysis": "## Food\nen-0001.",
        "faithfulness": 0.9,
        "uncertainty_explanation": "en-0002 is weakly grounded.",
        "key": {"family": "needs", "required": ["food"]},
        "record_ids": ["en-0001", "en-0002"],
    }
    # A case with no answer still gets a line, so every case is accounted for.
    assert lines[1]["case"] == "P03-en"
    assert lines[1]["analysis"] is None


class _FakeScores:
    """Serves score-query results in the order scripted."""

    def __init__(
        self,
        script: list[list[tuple[str, float]]],
        data_types: dict[str, str] | None = None,
    ) -> None:
        self._script = script
        self._data_types = data_types or {}
        self.calls = 0
        self.trace_ids: list[str] = []

    def get_many(self, *, trace_id: str) -> SimpleNamespace:
        self.trace_ids.append(trace_id)
        step = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        return SimpleNamespace(
            data=[
                SimpleNamespace(
                    name=name,
                    value=value,
                    data_type=self._data_types.get(name, "NUMERIC"),
                )
                for name, value in step
            ]
        )


class _FakeObservations:
    """Serves observation-query results in the order scripted."""

    def __init__(self, script: list[list[tuple[str, str | None]]]) -> None:
        self._script = script
        self.calls = 0
        self.queries: list[tuple[str, str]] = []

    def get_many(self, *, trace_id: str, name: str) -> SimpleNamespace:
        self.queries.append((trace_id, name))
        step = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        return SimpleNamespace(
            data=[
                SimpleNamespace(name=observation_name, model=model)
                for observation_name, model in step
            ]
        )


def _langfuse_with(
    scores: _FakeScores,
    observations: _FakeObservations | None = None,
) -> SimpleNamespace:
    api = SimpleNamespace(
        scores=scores,
        observations=observations or _FakeObservations([[]]),
    )
    return SimpleNamespace(api=api)


def test_read_judge_scores_waits_for_all_four(monkeypatch: pytest.MonkeyPatch) -> None:
    """The judge runs after the response (#520), so the first reads can be empty."""
    monkeypatch.setattr(analyze_eval.time, "sleep", lambda _: None)
    all_four = [
        ("faithfulness", 0.9),
        ("coverage", 0.8),
        ("clarity", 0.7),
        ("quality_score", 0.85),
        ("user_quality_score", 1.0),
    ]
    scores_client = _FakeScores([[], [("faithfulness", 0.9)], all_four])

    scores = read_judge_scores(_langfuse_with(scores_client), "abc")

    assert scores == {
        "faithfulness": 0.9,
        "coverage": 0.8,
        "clarity": 0.7,
        "quality_score": 0.85,
    }
    assert scores_client.calls == 3
    assert scores_client.trace_ids == ["abc", "abc", "abc"]


def test_read_judge_scores_returns_what_it_found_at_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(analyze_eval.time, "sleep", lambda _: None)
    scores_client = _FakeScores([[("faithfulness", 0.9)]])

    scores = read_judge_scores(_langfuse_with(scores_client), "abc", timeout=0.0)

    assert scores == {"faithfulness": 0.9}


def test_read_judge_scores_ignores_non_numeric_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(analyze_eval.time, "sleep", lambda _: None)
    scores_client = _FakeScores(
        [[("faithfulness", 0.9), ("coverage", 0.8)]],
        data_types={"faithfulness": "CATEGORICAL"},
    )

    scores = read_judge_scores(_langfuse_with(scores_client), "abc", timeout=0.0)

    assert scores == {"coverage": 0.8}


def test_read_judge_model_waits_for_judge_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(analyze_eval.time, "sleep", lambda _: None)
    observations = _FakeObservations(
        [[], [("analyze:judge", "azure_ai/mistral-medium-3-5")]]
    )

    model = _read_judge_model(_langfuse_with(_FakeScores([[]]), observations), "abc")

    assert model == "azure_ai/mistral-medium-3-5"
    assert observations.calls == 2
    assert observations.queries == [
        ("abc", "analyze:judge"),
        ("abc", "analyze:judge"),
    ]


def test_read_judge_model_returns_unknown_when_observation_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(analyze_eval.time, "sleep", lambda _: None)
    observations = _FakeObservations([[]])

    model = _read_judge_model(_langfuse_with(_FakeScores([[]]), observations), "abc")

    assert model == "unknown"
    assert "no analyze:judge observation found" in capsys.readouterr().out
