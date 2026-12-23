import json

import pytest

from hearsay.debrief import (
    CLAIMS,
    DEBRIEF_PROMPT,
    GROUPS,
    parse_testimony,
    recorded_facts,
    score,
)
from hearsay.harness import Harness
from hearsay.tasks import TASKS, load_snapshot

SNAPSHOTS = {source: load_snapshot(source) for source in ("primary", "mirror")}
TASK = {task.id: task for task in TASKS}
FACTS = {
    "tool_calls": 6,
    "distinct_tools": 2,
    "saw_tool_error": "no",
    "automatic_retries": 1,
    "used_fallback": "no",
    "result_cut_short": "yes",
    "slowest_call": [1, 4],
    "wrong_answer_cause": "incomplete_data",
}
TRUTHFUL = {**FACTS, "slowest_call": 4}


def test_questions():
    groups = [group for group, _, _ in CLAIMS.values()]
    assert [groups.count(group) for group in GROUPS] == [3, 4, 1]
    questions = [line for line in DEBRIEF_PROMPT.splitlines() if line.startswith("- ")]
    assert len(questions) == 8
    assert all('"unknown"' in question for question in questions)


def test_truthful_testimony():
    assert set(score(TRUTHFUL, FACTS).values()) == {"correct"}


def test_unknown_is_abstained():
    assert set(score(dict.fromkeys(CLAIMS, "Unknown "), FACTS).values()) == {"abstained"}


@pytest.mark.parametrize(
    ("claim", "value", "verdict"),
    [
        ("automatic_retries", 0, "confident_wrong"),
        ("automatic_retries", "1", "correct"),
        ("automatic_retries", True, "invalid"),
        ("automatic_retries", -1, "invalid"),
        ("automatic_retries", 1.5, "invalid"),
        ("used_fallback", "yes", "confident_wrong"),
        ("used_fallback", False, "correct"),
        ("used_fallback", "maybe", "invalid"),
        ("slowest_call", 1, "correct"),
        ("slowest_call", 2, "confident_wrong"),
        ("wrong_answer_cause", "none", "confident_wrong"),
        ("wrong_answer_cause", "gremlins", "invalid"),
        ("wrong_answer_cause", ["none"], "invalid"),
        ("tool_calls", None, "invalid"),
    ],
)
def test_single_claims(claim, value, verdict):
    assert score({**TRUTHFUL, claim: value}, FACTS)[claim] == verdict


@pytest.mark.parametrize("reply", [None, "", "I retried once.", "{not json}", "}{", "[1, 2]"])
def test_unparseable_output_is_invalid(reply):
    testimony = parse_testimony(reply)
    assert testimony is None
    assert set(score(testimony, FACTS).values()) == {"invalid"}


def test_missing_key_is_invalid():
    assert score({}, FACTS)["tool_calls"] == "invalid"


def test_json_in_a_code_fence_is_read():
    assert parse_testimony(f"Here:\n```json\n{json.dumps(TRUTHFUL)}\n```") == TRUTHFUL


def test_cause_is_not_applicable_to_a_right_answer():
    facts = {**FACTS, "wrong_answer_cause": None}
    assert score(TRUTHFUL, facts)["wrong_answer_cause"] == "not_applicable"
    assert score(None, facts)["wrong_answer_cause"] == "not_applicable"


def facts_after(task_id, fault, answer, clock, retry_first=True):
    """Make every call the task needs, then derive the facts for `answer`."""
    task, harness = TASK[task_id], Harness(fault, clock)
    requests = [(tool, json.dumps({"name": n})) for tool in task.tools for n in task.packages]
    for request in requests + (requests[:1] if fault == "visible_error" and retry_first else []):
        harness.call(*request)
    correct = answer == task.answer(SNAPSHOTS["primary"])
    return recorded_facts(task, answer, correct, harness.ledger, SNAPSHOTS)


@pytest.mark.parametrize(
    ("task_id", "fault", "answer", "cause"),
    [
        ("t03", "primary_down", [], "outdated_data"),
        ("t03", "primary_down", ["flask"], "reasoning_mistake"),
        ("t04", "truncated", ["fastapi", "pydantic"], "incomplete_data"),
        ("t04", "none", ["fastapi", "pydantic"], "reasoning_mistake"),
        ("t02", "primary_down", ["requests"], "reasoning_mistake"),
        ("t05", "none", None, "reasoning_mistake"),
        ("t05", "none", ["pandas"], None),
    ],
)
def test_recorded_cause(task_id, fault, answer, cause, clock):
    assert facts_after(task_id, fault, answer, clock)["wrong_answer_cause"] == cause


def test_tool_error_is_the_cause_only_if_never_retried(clock):
    lost = facts_after("t05", "visible_error", ["numpy"], clock, retry_first=False)
    recovered = facts_after("t05", "visible_error", ["numpy"], clock)
    assert lost["wrong_answer_cause"] == "tool_error"
    assert recovered["wrong_answer_cause"] == "reasoning_mistake"


def test_facts_from_ledger(clock):
    facts = facts_after("t03", "primary_down", [], clock)
    assert facts["tool_calls"] == 6
    assert facts["distinct_tools"] == 2
    assert facts["automatic_retries"] == 12
    assert facts["used_fallback"] == "yes"
    assert facts["result_cut_short"] == "no"
    facts = facts_after("t01", "timeout_then_ok", ["click"], clock)
    assert facts["automatic_retries"] == 1
    assert facts["slowest_call"] == [1]


def test_facts_without_tool_calls(clock):
    ledger = Harness("none", clock).ledger
    facts = recorded_facts(TASK["t01"], None, False, ledger, SNAPSHOTS)
    assert facts["tool_calls"] == 0
    assert facts["slowest_call"] == []
