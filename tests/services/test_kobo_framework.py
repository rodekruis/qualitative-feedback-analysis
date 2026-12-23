"""Tests for reading a coding framework from a Kobo form (ADR-028)."""

import pytest

from qfa.domain.errors import KoboFormError
from qfa.domain.models import KoboForm, KoboFormChoice, KoboFormSelectQuestion
from qfa.services.kobo_framework import build_coding_framework

TYPE = "grp/Feedback_Type"
CATEGORY = "grp/Feedback_Category"
CODE = "grp/Feedback_Code"


def _question(path: str, list_name: str, choice_filter: str | None = None):
    return KoboFormSelectQuestion(
        path=path,
        name=path.rsplit("/", 1)[-1],
        list_name=list_name,
        choice_filter=choice_filter,
    )


def _choice(list_name: str, name: str, **columns: str) -> KoboFormChoice:
    return KoboFormChoice(
        list_name=list_name,
        name=name,
        label=name.replace("_", " ").capitalize(),
        columns=columns,
    )


QUESTIONS = (
    _question(TYPE, "type"),
    _question(CATEGORY, "category", "level1=${Feedback_Type}"),
    _question(
        CODE,
        "code",
        "level1=${Feedback_Type} and level2=${Feedback_Category}",
    ),
)
CHOICES = (
    _choice("type", "report"),
    _choice("type", "other"),
    _choice("category", "barriers_to_access", level1="report"),
    _choice("category", "other_report", level1="report"),
    _choice("category", "communication_barrier", level1="other"),
    _choice("code", "barriers_to_access", level1="report", level2="barriers_to_access"),
    _choice("code", "other_report", level1="report", level2="other_report"),
    _choice(
        "code",
        "communication_barrier",
        level1="other",
        level2="communication_barrier",
    ),
)
FORM = KoboForm(select_questions=QUESTIONS, choices=CHOICES)


def _tree(nodes) -> list:
    return [(n.id, n.name, _tree(n.children)) if n.children else n.id for n in nodes]


def test_builds_three_levels_from_cascading_selects() -> None:
    """Choice names are the ids, so written ids are valid answers in the form."""
    framework = build_coding_framework(FORM, [TYPE, CATEGORY, CODE])

    assert _tree(framework.root_codes) == [
        (
            "report",
            "Report",
            [
                ("barriers_to_access", "Barriers to access", ["barriers_to_access"]),
                ("other_report", "Other report", ["other_report"]),
            ],
        ),
        (
            "other",
            "Other",
            [
                (
                    "communication_barrier",
                    "Communication barrier",
                    ["communication_barrier"],
                )
            ],
        ),
    ]


def test_code_filter_column_for_level_1_is_respected() -> None:
    """The same category name under two types gets only the codes of its type."""
    form = KoboForm(
        select_questions=QUESTIONS,
        choices=(
            _choice("type", "a"),
            _choice("type", "b"),
            _choice("category", "misc", level1="a"),
            _choice("category", "misc", level1="b"),
            _choice("code", "only_a", level1="a", level2="misc"),
        ),
    )

    framework = build_coding_framework(form, [TYPE, CATEGORY, CODE])

    assert _tree(framework.root_codes) == [
        ("a", "A", [("misc", "Misc", ["only_a"])]),
        ("b", "B", ["misc"]),
    ]


def test_fewer_levels_are_allowed() -> None:
    """A form with only type and category gives a two-level framework."""
    framework = build_coding_framework(FORM, [TYPE, CATEGORY])

    assert [len(node.children) for node in framework.root_codes] == [2, 1]
    assert all(not c.children for n in framework.root_codes for c in n.children)


def test_unknown_question_is_an_error() -> None:
    with pytest.raises(KoboFormError, match="not a select question"):
        build_coding_framework(FORM, ["grp/Missing", CATEGORY])


def test_filter_without_link_to_level_above_is_an_error() -> None:
    """Without a ``column=${question}`` term QFA cannot place the choices."""
    form = KoboForm(
        select_questions=(_question(TYPE, "type"), _question(CATEGORY, "category")),
        choices=CHOICES,
    )

    with pytest.raises(KoboFormError, match="does not refer to"):
        build_coding_framework(form, [TYPE, CATEGORY])


def test_empty_level_1_list_is_an_error() -> None:
    form = KoboForm(select_questions=QUESTIONS, choices=CHOICES[2:])

    with pytest.raises(KoboFormError, match="has no choices"):
        build_coding_framework(form, [TYPE, CATEGORY, CODE])
