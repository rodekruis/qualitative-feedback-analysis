"""Read a coding framework from the cascading select questions of a Kobo form.

A form can hold its framework as up to three select questions (for example
type, category and code) whose choice filters link each level to the one
above, such as ``level1=${Feedback_Type}``. The choice names become the code
ids, so the ids that QFA writes back are valid answers to those questions.
"""

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from qfa.domain.errors import KoboFormError
from qfa.domain.models import (
    CodingFramework,
    CodingNode,
    KoboForm,
    KoboFormChoice,
    KoboFormSelectQuestion,
)

_FILTER_TERM = re.compile(r"([A-Za-z_][\w.-]*)\s*=\s*\$\{\s*([A-Za-z_][\w.-]*)\s*\}")
"""``column=${question}``, one equality term of a choice filter."""


@dataclass
class _Node:
    id: str
    name: str
    children: list["_Node"] = field(default_factory=list)

    def freeze(self) -> CodingNode:
        return CodingNode(
            id=self.id,
            name=self.name,
            children=[child.freeze() for child in self.children],
        )


def build_coding_framework(
    form: KoboForm, level_paths: Sequence[str]
) -> CodingFramework:
    """Build the framework from the questions at ``level_paths``, level 1 first.

    A choice at level N goes under every level N-1 node that its filter
    columns match, so a code also respects a link to level 1 when its filter
    has one.

    Raises
    ------
    KoboFormError
        If a path is not a select question, a filter does not refer to the
        level above, or the result has no codes.
    """
    levels = [_question(form, path) for path in level_paths]
    choices_by_list: dict[str, list[KoboFormChoice]] = defaultdict(list)
    for choice in form.choices:
        choices_by_list[choice.list_name].append(choice)

    roots = [_Node(c.name, c.label) for c in choices_by_list[levels[0].list_name]]
    previous: dict[tuple[str, ...], _Node] = {(node.id,): node for node in roots}
    for depth in range(1, len(levels)):
        links = _filter_links(levels[:depth], levels[depth])
        current: dict[tuple[str, ...], _Node] = {}
        for choice in choices_by_list[levels[depth].list_name]:
            for path, parent in previous.items():
                if all(
                    choice.columns.get(column) == path[i] for i, column in links.items()
                ):
                    node = _Node(choice.name, choice.label)
                    parent.children.append(node)
                    current[(*path, choice.name)] = node
        previous = current

    if not roots:
        raise KoboFormError(f"{levels[0].path!r} has no choices")
    return CodingFramework(root_codes=[node.freeze() for node in roots])


def _question(form: KoboForm, path: str) -> KoboFormSelectQuestion:
    for question in form.select_questions:
        if question.path == path:
            return question
    raise KoboFormError(f"{path!r} is not a select question in the form")


def _filter_links(
    ancestors: Sequence[KoboFormSelectQuestion], question: KoboFormSelectQuestion
) -> dict[int, str]:
    """Map each ancestor level that the filter refers to onto its choice column."""
    column_by_question = {
        name: column
        for column, name in _FILTER_TERM.findall(question.choice_filter or "")
    }
    links = {
        index: column_by_question[ancestor.name]
        for index, ancestor in enumerate(ancestors)
        if ancestor.name in column_by_question
    }
    if len(ancestors) - 1 not in links:
        raise KoboFormError(
            f"the choice filter of {question.path!r} does not refer to "
            f"{ancestors[-1].path!r}"
        )
    return links
