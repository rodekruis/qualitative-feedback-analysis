"""Rewrite record mentions in LLM output as EspoCRM hyperlinks.

This is *output* post-processing, not prompt assembly: the LLM answers in
prose that names records by their ``id``, and this turns those mentions
into links the analyst can click. It lives in its own module because more
than one use case needs it — the analyse result and the aggregate summary
both go back to EspoCRM — and neither of those services should have to
import the other to reach it.

:func:`format_record_citations` is the analyse entry point: it also moves
long ``Records:`` lists to the end of the answer. Summaries keep calling
:func:`hyperlink_form_references`. Mixed-source analyses first pass through
:func:`annotate_source_citation_checks`.
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from qfa.domain.models import (
    AnalysisRecord,
    CommunityMeetingRecordModel,
    FeedbackRecordModel,
)
from qfa.services.prompts import SOURCE_LABELS, includes_both_sources

MAX_INLINE_RECORD_IDS = 5
"""A ``Records:`` line with more ids than this moves to the end of the answer."""

_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(?P<title>.*?)\s*#*\s*$")
_POINT_HEADING = re.compile(r"^\s{0,3}###\s")

OVERFLOW_HEADING = "Records per point"
"""Title of the closing section that holds the long lists (English in every language)."""

_CITATION_LINE = re.compile(
    r"^(?P<lead>\s*(?:[-*+]\s+)?)(?:\*\*|__)?(?P<label>[^\W\d_][^:\uff1a\n]{0,39}?)"
    r"(?:\*\*|__)?\s*(?P<colon>[:\uff1a])\s*(?:\*\*|__)?\s*(?P<ids>\S.*?)\s*$"
)

_RECORDS_LINE = re.compile(
    r"^(?P<lead>\s*(?:[-*+]\s+)?)(?:\*\*|__)?\s*Records(?:\*\*|__)?\s*[:\uff1a]",
    re.IGNORECASE,
)
_MARKDOWN_LINK = re.compile(r"\[(?P<text>[^\]]*)\]\([^)]*\)")
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TOKEN = re.compile(r"[^\s,;()\[\]`*]+")
_POINTER_SUFFIX = f'*See "{OVERFLOW_HEADING}" at the end.*'
_NO_MATCHING_RECORDS = "**Records:** no matching records."
_SOURCE_LINE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?\s*Sources(?:\*\*|__)?"
    r"\s*[:\uff1a]\s*(?:\*\*|__)?\s*(?P<label>.*?)\s*$",
    re.IGNORECASE,
)
_SOURCE_CHECK_MISMATCH = (
    "**Source check:** Source label does not match the cited record types."
)
_SOURCE_CHECK_UNVERIFIED = (
    "**Source check:** Could not verify the source label against cited record IDs."
)


def hyperlink_form_references(
    text: str,
    feedback_records: tuple[FeedbackRecordModel | CommunityMeetingRecordModel, ...],
    espo_feedback_base_url: str | None,
    espo_meeting_base_url: str | None = None,
) -> str:
    """Rewrite feedback and meeting-record mentions as EspoCRM hyperlinks.

    When the analysis/summary text names a feedback record by its ``id``
    (e.g. ``Form-07762``), rewrite that mention as
    ``[Form-07762](espo_feedback_base_url/url_id)`` so it renders as a
    clickable link back to the record in EspoCRM. Meeting records use
    ``espo_meeting_base_url``. Only complete record IDs are matched, so
    unrelated numbers in the analysis are never rewritten. No-op when the
    matching base URL is not provided; per-record
    no-op when that record has no ``url_id``. Matches are boundary-safe so one record's id
    cannot match as a substring of another's (e.g. ``Form-1`` vs
    ``Form-10``), and existing Markdown links are left unchanged.
    """
    apply_links = _link_applier(
        feedback_records, espo_feedback_base_url, espo_meeting_base_url
    )
    return apply_links(text)


def _link_applier(
    records: tuple[FeedbackRecordModel | CommunityMeetingRecordModel, ...],
    espo_feedback_base_url: str | None,
    espo_meeting_base_url: str | None,
) -> Callable[[str], str]:
    """Return a function that links known ids in a text; build the map once."""
    if not espo_feedback_base_url and not espo_meeting_base_url:
        return lambda text: text
    links: dict[str, str] = {}
    for record in records:
        base_url = (
            espo_meeting_base_url
            if isinstance(record, CommunityMeetingRecordModel)
            else espo_feedback_base_url
        )
        if not record.id or not record.url_id or not base_url:
            continue
        link = f"[{record.id}]({base_url.rstrip('/')}/{record.url_id})"
        links[record.id] = link

    if not links:
        return lambda text: text

    references = "|".join(
        re.escape(reference) for reference in sorted(links, key=len, reverse=True)
    )
    pattern = re.compile(rf"(?<![\w\[-])({references})(?![\w])")
    return lambda text: pattern.sub(lambda match: links[match.group(1)], text)


def annotate_source_citation_checks(
    text: str, records: tuple[AnalysisRecord, ...]
) -> str:
    """Flag mixed-source labels that disagree with, or cannot be checked against, citations.

    A matching label does not establish that the cited records support the claim.
    Unlabelled sections are not checked; if every label is missing, warn once.
    Single-source outputs are unchanged.
    """
    if not includes_both_sources(records):
        return text

    id_kinds: dict[str, set[bool]] = {}
    for record in records:
        if record.id:
            id_kinds.setdefault(record.id, set()).add(
                isinstance(record, CommunityMeetingRecordModel)
            )
    kinds = {
        record_id: next(iter(types))
        for record_id, types in id_kinds.items()
        if len(types) == 1
    }

    sections: list[list[str]] = []
    current: list[str] = []
    for line in text.split("\n"):
        if _HEADING.match(line) and current:
            sections.append(current)
            current = []
        current.append(line)
    sections.append(current)

    output: list[str] = []
    has_labels = any(
        _SOURCE_LINE.match(line) for section in sections for line in section
    )
    warned_missing_labels = False
    for index, section in enumerate(sections):
        sources = [
            match for line in section if (match := _SOURCE_LINE.match(line)) is not None
        ]
        record_lines = [
            (line_index, line)
            for line_index, line in enumerate(section)
            if _RECORDS_LINE.match(line) is not None
        ]
        is_intro = index == 0 and len(sections) > 1 and not _HEADING.match(section[0])
        if is_intro and not sources and not record_lines:
            output.extend(section)
            continue
        if not sources:
            if has_labels or warned_missing_labels:
                output.extend(section)
                continue
            warned_missing_labels = True

        warning = _SOURCE_CHECK_UNVERIFIED
        if (
            len(sources) == 1
            and len(record_lines) == 1
            and (citation := _parse_citation_line(record_lines[0][1], kinds))
            is not None
        ):
            label = " ".join(
                sources[0]["label"].strip().strip("*_").strip().rstrip(".").split()
            ).casefold()
            feedback, meetings, unmatched = _count_by_kind(citation.ids, kinds)
            if label in SOURCE_LABELS and not unmatched:
                if label.startswith("both, "):
                    expected = (True, True)
                elif label == "feedback only":
                    expected = (True, False)
                elif label == "meetings only":
                    expected = (False, True)
                else:
                    expected = None
                if expected is not None:
                    warning = (
                        None
                        if (bool(feedback), bool(meetings)) == expected
                        else _SOURCE_CHECK_MISMATCH
                    )

        if warning is not None:
            insertion = record_lines[0][0] if record_lines else len(section)
            while insertion > 0 and not section[insertion - 1].strip():
                insertion -= 1
            section.insert(insertion, warning)
        output.extend(section)
    return "\n".join(output)


def format_record_citations(
    text: str,
    records: tuple[FeedbackRecordModel | CommunityMeetingRecordModel, ...],
    espo_feedback_base_url: str | None,
    espo_meeting_base_url: str | None = None,
) -> str:
    """Link record ids in an analysis and move long ``Records:`` lists to the end.

    A citation line is a short label, a colon, and a comma-separated list of
    single-token items, at least one of which is the ``id`` of a request
    record. The label word is not checked, so ``Registros:`` and
    ``**Records:**`` count too. A line with more than
    :data:`MAX_INLINE_RECORD_IDS` ids is replaced by a pointer line with the
    count, and its linked list goes under ``### Records per point`` at the end
    (see :func:`_pointer_line`). Shorter lines keep their ids inline. Every
    citation line gets a bold label, and ids in normal sentences are only
    linked. Unknown ids stay plain text, so an invented id stays visible.
    A line labelled ``Records`` with no request id anywhere after the label
    becomes ``**Records:** no matching records.`` (#429). A bare ``Records:``
    label stays, because its ids can be on the lines below. Other labels are
    not rewritten, so ``Location: Lisbon`` stays.

    Plain Markdown only: EspoCRM escapes raw HTML in Text fields, so a
    ``<details>`` fold shows as literal text. Counts are in English in every
    output language and never contain record text or ids. Each id appears once
    in the answer.
    """
    apply_links = _link_applier(records, espo_feedback_base_url, espo_meeting_base_url)
    kinds = {
        record.id: isinstance(record, CommunityMeetingRecordModel)
        for record in records
        if record.id
    }
    lines: list[str] = []
    moved: list[tuple[str, str, str]] = []
    heading = ""
    mixed_sources = includes_both_sources(records)
    for line in text.split("\n"):
        if heading_match := _HEADING.match(line):
            heading = heading_match["title"]
        if mixed_sources and (
            _SOURCE_LINE.match(line)
            or line in (_SOURCE_CHECK_MISMATCH, _SOURCE_CHECK_UNVERIFIED)
        ):
            lines.append(line)
            continue
        citation = _parse_citation_line(line, kinds)
        if citation is None:
            records_line = _split_records_line(line)
            if (
                records_line is not None
                and records_line[1]
                and not any(token in kinds for token in records_line[1])
            ):
                lines.append(f"{records_line[0]}{_NO_MATCHING_RECORDS}")
            else:
                lines.append(apply_links(line))
        elif len(citation.ids) <= MAX_INLINE_RECORD_IDS:
            lines.append(
                f"{citation.lead}**{citation.label}{citation.colon}** "
                f"{apply_links(citation.rest)}"
            )
        else:
            count = _count_label(*_count_by_kind(citation.ids, kinds))
            lines.append(_pointer_line(count))
            moved.append(
                (heading or "Records", count, apply_links(", ".join(citation.ids)))
            )
    if moved:
        lines.append(_overflow_section(moved))
    return "\n".join(lines)


class _CitationLine(NamedTuple):
    lead: str
    label: str
    colon: str
    rest: str
    ids: list[str]


def _parse_citation_line(line: str, kinds: dict[str, bool]) -> _CitationLine | None:
    """Parse a citation line, or return ``None`` if ``line`` is not one.

    ``kinds`` maps each request record id to ``True`` for a community meeting.
    ``ids`` is deduplicated, in order of first appearance.
    """
    match = _CITATION_LINE.match(line)
    if match is None:
        return None
    ids = list(dict.fromkeys(i.strip() for i in match["ids"].rstrip(".").split(",")))
    if not all(item and len(item.split()) == 1 for item in ids):
        return None
    if not any(item in kinds for item in ids):
        return None
    return _CitationLine(
        match["lead"], match["label"].strip("*_ "), match["colon"], match["ids"], ids
    )


def _split_records_line(line: str) -> tuple[str, list[str]] | None:
    """Split a line labelled ``Records`` into its list marker and the words after the label.

    Returns ``None`` for any other line, and for the pointer line of a moved
    list. Any separator works, so ``Form-1 and Form-2`` gives both ids.
    """
    match = _RECORDS_LINE.match(line)
    if match is None or line.endswith(_POINTER_SUFFIX):
        return None
    return match["lead"], _tokens(line[match.end() :])


def _tokens(text: str) -> list[str]:
    """Words in ``text``, with a linked id read as its link text."""
    words = _TOKEN.findall(_MARKDOWN_LINK.sub(r"\g<text>", text))
    return [word for word in (w.strip("._:") for w in words) if word]


def _cited_tokens(section: list[str]) -> list[str]:
    """Words on the ``Records`` lines of one section.

    A bare ``Records:`` label takes the rest of the section, so a list with
    one id per line below the label counts.
    """
    tokens: list[str] = []
    for index, line in enumerate(section):
        records_line = _split_records_line(line)
        if records_line is None:
            continue
        tokens.extend(records_line[1])
        if not records_line[1]:
            for below in section[index + 1 :]:
                tokens.extend(_tokens(_LIST_MARKER.sub("", below)))
    return tokens


class CitationGaps(NamedTuple):
    """How far one answer strays from the ``Records:`` format (#429).

    The field names are also the Langfuse score names.
    """

    points_without_records: int
    """Points with no ``Records:`` line that cites a request record."""

    unknown_record_ids: int
    """Distinct words with a digit on ``Records:`` lines that match no request record."""


def count_citation_gaps(text: str, records: tuple[AnalysisRecord, ...]) -> CitationGaps:
    """Count the format gaps in a raw answer, before :func:`format_record_citations`.

    A point is a ``###`` section, the heading the prompt asks for. Text before
    the first point is not a point, but its made-up ids count. An answer
    without ``###`` headings is one point. Only lines labelled ``Records``
    count, the label the prompt asks for in every language. A word without a
    digit, such as ``none``, is not counted as a made-up id.
    """
    known = {record.id for record in records if record.id}
    sections: list[list[str]] = [[]]
    for line in text.split("\n"):
        if _POINT_HEADING.match(line):
            sections.append([])
        sections[-1].append(line)

    missing = 0
    unknown: set[str] = set()
    for index, section in enumerate(sections):
        tokens = _cited_tokens(section)
        is_point = index > 0 or len(sections) == 1
        if is_point and not any(token in known for token in tokens):
            missing += 1
        unknown.update(
            token
            for token in tokens
            if token not in known and any(char.isdigit() for char in token)
        )
    return CitationGaps(missing, len(unknown))


def _count_by_kind(ids: list[str], kinds: dict[str, bool]) -> tuple[int, int, int]:
    """Count ``ids`` as ``(feedback, meetings, unmatched)``."""
    meetings = sum(1 for item in ids if kinds.get(item) is True)
    feedback = sum(1 for item in ids if kinds.get(item) is False)
    return feedback, meetings, len(ids) - meetings - feedback


def _count_label(feedback: int, meetings: int, unmatched: int) -> str:
    """Count text, e.g. ``4 feedback records, 2 community meetings``."""
    if not unmatched and not (feedback and meetings):
        return f"{feedback + meetings} records"
    parts = [
        (feedback, "feedback record", "feedback records"),
        (meetings, "community meeting", "community meetings"),
        (unmatched, "unmatched id", "unmatched ids"),
    ]
    return ", ".join(
        f"{count} {one if count == 1 else many}" for count, one, many in parts if count
    )


def _pointer_line(label: str) -> str:
    """Line that replaces a long ``Records:`` list inside its point.

    With :func:`_overflow_section`, the only place that knows the shape of a
    moved list, so a change of shape touches only these two functions.
    """
    return f"**Records:** {label}. {_POINTER_SUFFIX}"


def _overflow_section(moved: list[tuple[str, str, str]]) -> str:
    """Closing section with one ``####`` block per moved list.

    A ``---`` rule sets it apart: Markdown collapses extra blank lines.

    Each entry is ``(point heading, count label, linked ids)``.
    """
    blocks = "".join(
        f"\n#### {heading} ({label})\n{ids}\n" for heading, label, ids in moved
    )
    return f"\n---\n\n### {OVERFLOW_HEADING}\n{blocks}".rstrip("\n")
