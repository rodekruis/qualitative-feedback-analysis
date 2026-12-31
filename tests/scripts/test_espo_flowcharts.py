r"""Check exported EspoCRM graphs and formula contracts without running BPM."""

import csv
import json
import re
from pathlib import Path

import pytest

FLOWCHART_DIR = Path(__file__).parents[2] / "scripts" / "espo_crm" / "flowcharts"
FLOWCHARTS = sorted(FLOWCHART_DIR.glob("*.csv"))


def _flowchart(path: Path):
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1, f"{path.name}: expected a single exported flowchart row"
    return rows[0]


def _nodes(path: Path):
    return json.loads(_flowchart(path)["data"])["list"]


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_exported_starts_match_diagram(path):
    row = _flowchart(path)
    starts = {
        node["id"]
        for node in json.loads(row["data"])["list"]
        if node["type"].startswith("eventStart")
    }
    assert set(json.loads(row["eventStartAllIdList"])) == starts
    assert set(json.loads(row["eventStartIdList"])) <= starts


def _actions(path: Path, action_type: str):
    for node in _nodes(path):
        for action in node.get("actionList", []):
            if action.get("type") == action_type:
                yield node, action


def _formulas(path: Path):
    return [action["formula"] for _, action in _actions(path, "executeFormula")]


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_no_json_literals_in_formulas(path):
    """A JSON brace inside a formula means a payload is being hand-assembled."""
    offenders = [
        formula
        for formula in _formulas(path)
        if any(marker in formula for marker in ("'{\"", "'{'", '"{'))
    ]
    assert offenders == [], (
        f"{path.name}: a formula assembles JSON from string literals. Build an "
        "object with object\\create() / list() and serialise it with "
        "json\\encode() instead."
    )


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_flows_follow_their_endpoints(path):
    """Espo's diagram stops rendering at a flow listed before one of its endpoints."""
    seen = set()
    forward_refs = []
    for node in _nodes(path):
        if node["type"] != "flow":
            seen.add(node["id"])
            continue
        forward_refs += [
            node[end] for end in ("startId", "endId") if node[end] not in seen
        ]
    assert forward_refs == [], (
        f"{path.name}: flows reference elements listed after them."
    )


_REPLACE_CALL = re.compile(
    r"string\\replace\([^,]+,\s*(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
)

# What json\encode() already escapes correctly: control characters, quotes,
# and backslashes. A formula stripping one of these targets is redoing the
# serialiser's job by hand, the exact issue #245 bug. Replacing anything
# else (e.g. formatting an ID) is an unrelated, legitimate transformation.
_ESCAPE_SENSITIVE_TARGETS = {"\\n", "\\r", "\\t", "\\f", "\\v", "\\\\", '"', "'"}


def _replace_search_targets(formula: str):
    r"""Unquoted search argument of each ``string\replace()`` call."""
    return [literal[1:-1] for literal in _REPLACE_CALL.findall(formula)]


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_feedback_text_is_not_rewritten(path):
    """Escaping is the serialiser's job; stripping destroys feedback text."""
    offenders = [
        formula
        for formula in _formulas(path)
        if any(
            target in _ESCAPE_SENSITIVE_TARGETS
            for target in _replace_search_targets(formula)
        )
    ]
    assert offenders == [], (
        f"{path.name}: a formula strips a character json\\encode() already "
        "escapes correctly (a control character, a quote, or a backslash). "
        "Stripping it by hand silently mangles what a beneficiary wrote."
    )


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_request_bodies_come_from_json_encode(path):
    r"""Every ``sendRequest`` body variable is assigned from ``json\encode``."""
    formulas = _formulas(path)
    for node, action in _actions(path, "sendRequest"):
        name = action["contentVariable"].lstrip("$")
        assigned = re.compile(rf"\${{1,2}}{re.escape(name)}\s*=\s*json\\encode\(")
        assert any(assigned.search(formula) for formula in formulas), (
            f"{path.name}: node {node['id']} posts ${name}, which no formula "
            "assigns from json\\encode()."
        )


def test_community_meeting_flowchart_sends_meeting_base_url():
    formulas = "\n".join(
        _formulas(FLOWCHART_DIR / "Community_meeting_summary_flowchart.csv")
    )
    assert "$payload['espo_meeting_base_url'] = $espoBaseUrl" in formulas
    assert "espo_feedback_base_url" not in formulas


@pytest.mark.parametrize("level", [1, 2, 3])
def test_feedback_flowchart_includes_optional_code_descriptions(level):
    nodes = _nodes(FLOWCHART_DIR / "Feedback_saving_flowchart.csv")
    framework = next(node for node in nodes if node["id"] == "g3dcslcmvk")
    formula = framework["actionList"][0]["formula"]

    lookup = (
        f"$desc{level} = record\\attribute("
        f"'CCodingLevel{level}', $id{level}, 'description');"
    )
    append = (
        f"ifThen($desc{level} != null && string\\length($desc{level}) > 0, "
        f"$name{level} = string\\concatenate($name{level}, ' ', $desc{level}));"
    )
    assignment = f"$node{level}['name'] = $name{level};"

    assert lookup in formula
    assert append in formula
    assert formula.index(lookup) < formula.index(append) < formula.index(assignment)


def test_feedback_flowchart_uses_configurable_confidence_thresholds():
    flowchart = FLOWCHART_DIR / "Feedback_saving_flowchart.csv"
    nodes = {node["id"]: node for node in _nodes(flowchart)}
    coding = nodes["pgang8h4rp"]["actionList"][1]["formula"]
    sensitive = nodes["xqfh7up3zb"]["actionList"][1]["formula"]

    for level in (1, 2, 3):
        assert f"assigned_codes.0.confidence_level_{level}" in coding
    for level, weight in ((1, "0.20"), (2, "0.30"), (3, "0.50")):
        assert f"$confidenceLevel{level} != null, {weight}, 0" in coding
    assert "/ $totalWeight" in coding
    assert "$confidenceLevel3 ?? $confidenceLevel2 ?? $confidenceLevel1" in coding
    assert "QFA_CODING_WEIGHTED_THRESHOLD" in coding
    assert "QFA_CODING_DEEPEST_THRESHOLD" in coding
    assert "$weightedConfidenceScore < $weightedThreshold" in coding
    assert "$deepestLevelConfidence < $deepestLevelThreshold" in coding
    assert "confidence_aggregate" not in coding
    assert "autoCodingStatus = 'human_review_required'" in coding

    assert "QFA_SENSITIVE_CONFIDENCE_THRESHOLD" in sensitive
    assert "$sensitiveConfidence == null" in sensitive
    assert "$sensitiveConfidence < $sensitiveThreshold" in sensitive
    assert "autoSensitiveStatus = 'human_review_required'" in sensitive


def test_feedback_flowchart_uses_optional_minimum_coding_threshold():
    nodes = {
        node["id"]: node
        for node in _nodes(FLOWCHART_DIR / "Feedback_saving_flowchart.csv")
    }
    payload = nodes["7k24bkfmi6"]["actionList"][1]["formula"]

    assert "$minimumThreshold = 0.1;" in payload
    assert (
        "if (record\\exists('AppSecret', 'name=', "
        "'QFA_CODING_MINIMUM_THRESHOLD')) {\n"
        "    $minimumThreshold = number\\parseFloat("
        "ext\\appSecret\\get('QFA_CODING_MINIMUM_THRESHOLD'));\n"
        "}"
    ) in payload
    assert "$payload['confidence_threshold'] = $minimumThreshold;" in payload
    assert "$payload['confidence_threshold'] = 0.1;" not in payload
    assert "string\\trim(" not in payload
    assert "string\\replace(" not in payload
    assert "string\\test(" not in payload


@pytest.mark.parametrize(
    ("node_id", "action_index"), [("816sh17k5p", 0), ("20wynscwjv", 1)]
)
def test_feedback_flowchart_omits_coding_threshold_from_other_requests(
    node_id, action_index
):
    nodes = {
        node["id"]: node
        for node in _nodes(FLOWCHART_DIR / "Feedback_saving_flowchart.csv")
    }
    payload = nodes[node_id]["actionList"][action_index]["formula"]

    assert "confidence_threshold" not in payload


def test_insight_flowchart_sends_meetings_to_both_bulk_endpoints():
    """Selected source records are collected and counted for either method."""
    flowchart = FLOWCHART_DIR / "Insight_creation_flowchart.csv"
    nodes = _nodes(flowchart)
    collection = next(node for node in nodes if node["id"] == "ski0qsd6qx")
    formula = collection["actionList"][0]["formula"]

    assert (
        "$dataSources = record\\attribute('CInsight', id, 'dataSourceType');" in formula
    )
    assert "$useFeedback = true;\n$useMeetings = true;" in formula
    assert (
        "if ($dataSources != null) {\n  if (array\\length($dataSources) > 0)" in formula
    )
    assert "$useFeedback = array\\includes($dataSources, 'feedback');" in formula
    assert (
        "$useMeetings = array\\includes($dataSources, 'community_meeting');" in formula
    )
    assert (
        "ifThen($useFeedback, $$backendIDs = "
        "record\\findRelatedMany('CInsight', id, 'feedbackDatas',"
    ) in formula
    assert (
        "ifThen($useMeetings, $$meetingBackendIDs = "
        "record\\findRelatedMany('CInsight', id, 'communityMeetingDatas',"
    ) in formula
    assert "$analysisRecords = list();" in formula
    assert "$feedbackUsed = 0;\n$meetingsUsed = 0;" in formula
    assert "$feedbackRecord['record_type'] = 'feedback';" in formula
    assert (
        "$analysisRecords = array\\push($analysisRecords, $feedbackRecord);\n"
        "    $feedbackUsed = $feedbackUsed + 1;" in formula
    )
    assert (
        "$analysisRecords = array\\push($analysisRecords, $meetingRecord);\n"
        "    $meetingsUsed = $meetingsUsed + 1;" in formula
    )
    assert "if ($feedbackDescription != null && $feedbackDescription != '')" in formula
    assert "if ($meetingNotes != null && $meetingNotes != '')" in formula
    assert "numberOfFeedbackRecordsUsed = $feedbackUsed;" in formula
    assert "numberOfMeetingRecordsUsed = $meetingsUsed;" in formula
    assert "$feedbackRecords" not in formula
    assert "$meetingCount = array\\length($$meetingBackendIDs);" in formula
    assert "$method ==" not in formula
    assert "ifThen($meetingNotes == null" not in formula


def test_insight_flowchart_preserves_trace_and_meeting_links():
    """Insight responses retain Langfuse IDs and separate meeting link bases."""
    flowchart = FLOWCHART_DIR / "Insight_creation_flowchart.csv"
    nodes = _nodes(flowchart)
    payload = next(node for node in nodes if node["id"] == "rzhpnsh7eu")
    response = next(node for node in nodes if node["id"] == "wkr4x6yr9y")
    payload_formula = payload["actionList"][0]["formula"]
    response_formula = next(
        action["formula"]
        for action in response["actionList"]
        if action["type"] == "executeFormula"
    )

    assert "get('QFA_ESPO_FEEDBACK_BASE_URL')" in payload_formula
    assert "get('ESPO_FEEDBACK_BASE_URL')" not in payload_formula
    assert "QFA_ESPO_MEETING_BASE_URL" in payload_formula
    assert "$payload['espo_meeting_base_url'] = $espoMeetingBaseUrl;" in payload_formula
    assert "requestID = json\\retrieve($response, 'request_id');" in response_formula


def test_langfuse_flow_requires_non_empty_request_id():
    """Do not submit Langfuse scores without a usable trace ID."""
    flowchart = FLOWCHART_DIR / "user-feedback-to-Langfuse.csv"
    nodes = _nodes(flowchart)
    start = next(node for node in nodes if node["id"] == "9ozig1mlsx")
    payload = next(node for node in nodes if node["id"] == "aub7jtft8l")
    condition_items = [
        condition for group in start["conditionsAll"] for condition in group["value"]
    ]
    request_id_values = {
        condition["value"]
        for condition in condition_items
        if condition.get("fieldToCompare") == "requestID"
    }
    formula = next(
        action["formula"]
        for action in payload["actionList"]
        if action["type"] == "executeFormula"
    )

    assert None in request_id_values
    assert "" in request_id_values
    assert "ifThen($request_id == null, $request_id = '');" in formula


POST_CASES = [
    pytest.param(
        "Community_meeting_summary_flowchart.csv",
        "urlSummarizeMeeting",
        "Summary",
        id="meeting-summary",
    ),
    pytest.param(
        "Insight_creation_flowchart.csv", "fullEndpoint", "Insight", id="insight"
    ),
    pytest.param(
        "Feedback_saving_flowchart.csv",
        "urlSummarize",
        "Summary",
        id="feedback-summary",
    ),
    pytest.param(
        "Feedback_saving_flowchart.csv",
        "urlAssignCodes",
        "Coding",
        id="feedback-coding",
    ),
    pytest.param(
        "Feedback_saving_flowchart.csv",
        "urlDetectSensitive",
        "Sensitive",
        id="feedback-sensitivity",
    ),
    pytest.param(
        "user-feedback-to-Langfuse.csv", "urlScore", "Langfuse", id="langfuse"
    ),
]


def _post_and_error(filename: str, url_variable: str):
    path = FLOWCHART_DIR / filename
    nodes = _nodes(path)
    (post,) = (
        node
        for node, action in _actions(path, "sendRequest")
        if action["requestUrl"] == "{$$" + url_variable + "}"
    )
    (boundary,) = (
        node
        for node in nodes
        if node["type"] == "eventIntermediateErrorBoundary"
        and node["attachedToId"] == post["id"]
    )
    assert boundary.get("errorCode") is None, "The boundary must catch any HTTP error"
    (handler_id,) = _destinations(nodes, boundary["id"])
    handler = next(node for node in nodes if node["id"] == handler_id)
    return nodes, post, handler


def _destinations(nodes, source_id: str) -> list[str]:
    return [
        node["endId"]
        for node in nodes
        if node["type"] == "flow" and node["startId"] == source_id
    ]


def _task_formula(node) -> str:
    return "\n".join(
        action["formula"]
        for action in node["actionList"]
        if action["type"] == "executeFormula"
    )


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_diagram_links_reference_earlier_nodes(path):
    """Espo cannot render an edge before it has rendered both endpoints."""
    seen = set()
    nodes = set()
    for element in _nodes(path):
        element_id = element["id"]
        assert element_id not in seen, f"{path.name}: duplicate ID {element_id}"
        seen.add(element_id)
        if element["type"] == "flow":
            assert {element["startId"], element["endId"]} <= nodes, (
                f"{path.name}: flow {element_id} has a missing or out-of-order endpoint"
            )
        else:
            nodes.add(element_id)


@pytest.mark.parametrize(("filename", "url_variable", "field"), POST_CASES)
def test_success_and_error_paths_reach_their_ends(filename, url_variable, field):
    nodes, post, handler = _post_and_error(filename, url_variable)
    (success_id,) = _destinations(nodes, post["id"])
    (failure_id,) = _destinations(nodes, handler["id"])
    types = {node["id"]: node["type"] for node in nodes}
    assert types[success_id] == "eventEnd"
    assert types[failure_id] == ("eventEndError" if field == "Langfuse" else "eventEnd")


@pytest.mark.parametrize(("filename", "url_variable", "field"), POST_CASES)
def test_http_error_updates_only_its_own_operation(filename, url_variable, field):
    _, _, handler = _post_and_error(filename, url_variable)
    formula = _task_formula(handler)
    allowed = {f"auto{field}ErrorCode", f"auto{field}ErrorMessage"}
    if field != "Langfuse":
        allowed.add(f"auto{field}Status")
        assert f"auto{field}Status = 'failed';" in formula
    if field == "Coding":
        allowed.add("autoCodingConfidence")
    assert set(re.findall(r"(?m)^\s*(\w+)\s*=(?!=)", formula)) == allowed
    assert f"auto{field}ErrorCode = bpm\\caughtErrorCode();" in formula
    assert "bpm\\caughtErrorMessage()" not in formula
    assert "administrator" in formula


@pytest.mark.parametrize(("filename", "url_variable", "field"), POST_CASES[:-1])
def test_success_clears_stale_errors(filename, url_variable, field):
    _, post, _ = _post_and_error(filename, url_variable)
    request, response = post["actionList"]
    assert request["type"] == "sendRequest"
    assert response["type"] == "executeFormula"
    for suffix in ("ErrorCode", "ErrorMessage"):
        assert f"auto{field}{suffix} = null;" in response["formula"]
    assert f"auto{field}Status = 'completed';" in response["formula"]


@pytest.mark.parametrize(("filename", "url_variable", "field"), POST_CASES[2:5])
def test_feedback_http_502_keeps_manual_review(filename, url_variable, field):
    _, _, handler = _post_and_error(filename, url_variable)
    formula = _task_formula(handler)
    assert re.search(
        rf"""if\s*\(auto{field}ErrorCode\s*==\s*['"]502['"]\)\s*\{{"""
        rf"""[^}}]*auto{field}Status\s*=\s*'human_review_required';""",
        formula,
    )


@pytest.mark.parametrize(("filename", "url_variable", "field"), POST_CASES[2:5])
def test_unrequested_feedback_branch_skips_its_post(filename, url_variable, field):
    nodes, post, _ = _post_and_error(filename, url_variable)
    by_id = {node["id"]: node for node in nodes}
    (gate,) = (
        node
        for node in nodes
        if node["type"] == "gatewayExclusive"
        and any(
            condition["fieldToCompare"] == f"auto{field}Status"
            for route in node["flowList"]
            for condition in route["conditionsAll"] + route["conditionsAny"]
        )
    )
    default = by_id[gate["defaultFlowId"]]
    assert default["startId"] == gate["id"]
    assert by_id[default["endId"]]["type"] == "eventEnd"

    (route,) = gate["flowList"]
    (condition,) = route["conditionsAll"] + route["conditionsAny"]
    assert (
        condition["fieldToCompare"],
        condition["comparison"],
        condition["value"],
    ) == (f"auto{field}Status", "equals", "requested")
    edge = by_id[route["id"]]
    assert edge["startId"] == gate["id"]
    next_id = edge["endId"]
    visited = {gate["id"]}
    while next_id != post["id"]:
        assert next_id not in visited
        visited.add(next_id)
        (next_id,) = _destinations(nodes, next_id)


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_flowchart_starts_with_background_timer(path):
    """A 0-minute timer moves the flow off the record save into the worker.

    Only field updates (such as setting a ``queued`` status) may run before it.
    """
    nodes = {node["id"]: node for node in _nodes(path)}

    def successors(node_id):
        return [
            nodes[n["endId"]]
            for n in nodes.values()
            if n["type"] == "flow" and n["startId"] == node_id
        ]

    starts = [n for n in nodes.values() if n["type"].startswith("eventStart")]
    assert starts
    for start in starts:
        targets = successors(start["id"])
        while len(targets) == 1 and targets[0]["type"] == "task":
            assert all(
                action["type"] == "updateEntity"
                for action in targets[0].get("actionList", [])
            ), f"{path.name}: task {targets[0]['id']} runs before the timer"
            targets = successors(targets[0]["id"])
        assert [(t["type"], t.get("timerShift")) for t in targets] == [
            ("eventIntermediateTimerCatch", 0)
        ], f"{path.name}: start event {start['id']} must lead to one 0-minute timer"


@pytest.mark.parametrize("path", FLOWCHARTS, ids=lambda p: p.name)
def test_flowchart_references_point_backwards(path):
    """The editor stops drawing at a flow whose start or end comes later."""
    seen = set()
    for node in _nodes(path):
        for key in ("startId", "endId", "attachedToId"):
            if node.get(key):
                assert node[key] in seen, f"{path.name}: {node['id']}.{key}"
        seen.add(node["id"])


@pytest.mark.parametrize(
    ("filename", "record_header"),
    [
        ("Feedback_saving_flowchart.csv", "X-Espo-Feedback-Id"),
        ("Insight_creation_flowchart.csv", "X-Espo-Insight-Id"),
        ("Community_meeting_summary_flowchart.csv", "X-Espo-Meeting-Id"),
    ],
)
def test_qfa_requests_send_espo_trace_references(filename, record_header):
    """Every QFA call names its instance, process run and record (#573)."""
    nodes = _nodes(FLOWCHART_DIR / filename)
    actions = [action for node in nodes for action in node.get("actionList") or []]
    formulas = "\n".join(action.get("formula") or "" for action in actions)
    requests = [action for action in actions if "headers" in action]

    # A formula's $$x is stored as process variable "$x", which {$$x} in a
    # header does not read; a local $x is variable "x", which it does.
    assert "$espoProcessId = bpm\\processEntity\\attribute('id');" in formulas
    assert "$espoRecordId = id;" in formulas
    assert "$$espo" not in formulas
    assert "record\\exists('AppSecret', 'name=', 'QFA_ESPO_INSTANCE')" in formulas
    assert requests
    for request in requests:
        assert request["headers"][1:] == [
            "X-Espo-Instance: {$$espoInstance}",
            "X-Espo-Process-Id: {$$espoProcessId}",
            f"{record_header}: {{$$espoRecordId}}",
        ]
