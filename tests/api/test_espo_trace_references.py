"""Tests for the EspoCRM references admitted to Langfuse trace metadata (#573)."""

import pytest

from qfa.api.dependencies import espo_trace_references


@pytest.mark.parametrize(
    "value",
    [
        "69e1fd8d40608eaa5",
        "69E1FD8D40608EAA5",
        "0123456789abcdef0123456789abcdef",
        "123e4567-e89b-12d3-a456-426614174000",
    ],
)
def test_espo_ids_are_kept(value):
    assert espo_trace_references({"espo_process_id": value}) == {
        "espo_process_id": value
    }


@pytest.mark.parametrize(
    "value",
    ["John Smith", "john.smith@example.org", "+31612345678", "feedback-10820", "1"],
)
def test_free_text_ids_are_dropped(value, caplog):
    assert espo_trace_references({"espo_feedback_id": value}) == {}
    assert value not in caplog.text
    assert "espo_feedback_id" in caplog.text


@pytest.mark.parametrize(
    "value",
    [
        " CRM.Example.org ",
        "https://crm.example.org/",
        "https://user:secret@CRM.example.org:8443/#CFeedbackData/view/x",
    ],
)
def test_instance_keeps_only_the_lowercased_hostname(value):
    assert espo_trace_references({"espo_instance": value}) == {
        "espo_instance": "crm.example.org"
    }


@pytest.mark.parametrize(
    "value",
    ["john", "https://john", "crm.example.org/#BpmnProcess", "a b.org", "https://"],
)
def test_instance_that_is_not_a_hostname_is_dropped(value):
    assert espo_trace_references({"espo_instance": value}) == {}


def test_missing_values_are_skipped_silently(caplog):
    assert espo_trace_references({"espo_instance": None, "espo_meeting_id": ""}) == {}
    assert caplog.text == ""
