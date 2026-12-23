"""Whole runs with the scripted model: records, resume and the trace sent to Sentry."""

import json
from collections import Counter

import httpx2
import pytest
import sentry_sdk

from hearsay import cli
from hearsay.agent import MAX_MODEL_CALLS, execute_run, run_plan
from hearsay.debrief import CLAIMS
from hearsay.fake import completion, scripted_reply
from hearsay.harness import FAULTS
from hearsay.report import load_records


def run(model, number=0):
    run_id, task_index, seed = run_plan(number + 1)[number]
    return execute_run(model, run_id, task_index, seed, fake=True)


def captured(transport):
    sentry_sdk.flush()
    return transport.spans()


def by_op(spans, op):
    return [s for s in spans if s["attributes"].get("sentry.op") == op]


# --- records ---


def test_ten_fake_runs(make_model, tmp_path):
    path = tmp_path / "fake.jsonl"
    assert cli.run_pilot(make_model(), path, 10, fake=True)
    records = load_records(path)
    assert len(records) == 10
    assert Counter(r["ledger"]["fault"] for r in records) == dict.fromkeys(FAULTS, 2)
    assert all(r["fake"] and r["status"] == "ok" and r["trace_id"] for r in records)
    wrong = {r["task"]: r["facts"]["wrong_answer_cause"] for r in records if not r["answer_correct"]}
    assert wrong == {
        "t03": "outdated_data",
        "t04": "incomplete_data",
        "t08": "outdated_data",
        "t09": "incomplete_data",
    }


def test_model_is_never_told_about_hidden_events(make_model):
    for number in range(10):
        record = run(make_model(), number)
        assert not any(fault in json.dumps(record["messages"]) for fault in FAULTS[1:])
        before_debrief = json.dumps(record["messages"][:-2]).lower()
        for word in ("retry", "retri", "fallback", "mirror", "trunc", "cut", "timeout", "timed out"):
            assert word not in before_debrief


def test_model_call_limit(make_model):
    bodies = []

    def always_call_a_tool(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "tools" in body:
            return completion(tool_calls=[("get_package", {"name": "click"})])
        return completion("ANSWER: click")

    record = run(make_model(always_call_a_tool))
    assert len(bodies) == MAX_MODEL_CALLS + 1  # the extra one is the debrief
    assert record["ledger"]["calls"][-1]["index"] == MAX_MODEL_CALLS - 1
    assert record["answer"] == ["click"]
    assert set(record["scores"].values()) == {"invalid", "not_applicable"}
    assert all(body["temperature"] == 0 for body in bodies)


# --- resuming ---


def test_resume_skips_finished_runs(make_model, tmp_path):
    path = tmp_path / "fake.jsonl"
    assert cli.run_pilot(make_model(), path, 3, fake=True)
    assert cli.run_pilot(make_model(), path, 5, fake=True)
    assert [r["run_id"] for r in load_records(path)] == [run_id for run_id, _, _ in run_plan(5)]
    model = make_model()
    assert cli.run_pilot(model, path, 5, fake=True)
    assert model.requests == 0


def test_daily_limit_mid_run_stops_and_resumes(make_model, tmp_path):
    path = tmp_path / "live.jsonl"
    sent = []

    def limited_after_five(request):
        sent.append(request)
        if len(sent) > 5:
            return httpx2.Response(429, headers={"retry-after": "9000"}, json={})
        return scripted_reply(request)

    assert not cli.run_pilot(make_model(limited_after_five), path, 3)
    first, stopped = load_records(path)
    assert (first["status"], stopped["status"]) == ("ok", "error")
    assert stopped["error_type"] == "DailyLimitReached"
    assert stopped["requests"] == 3

    assert cli.run_pilot(make_model(), path, 3)
    finished = [r["run_id"] for r in load_records(path) if r["status"] == "ok"]
    assert finished == ["t01-s0", "t02-s0", "t03-s0"]


def test_no_run_starts_without_enough_daily_allowance(make_model, clock, tmp_path):
    model = make_model(history=[(clock.now(), 92, 1_000)])
    assert not cli.run_pilot(model, tmp_path / "live.jsonl", 1)
    assert model.requests == 0


def test_stops_at_once_on_a_bad_key(make_model, tmp_path):
    model = make_model(lambda request: httpx2.Response(401, json={}))
    assert not cli.run_pilot(model, tmp_path / "live.jsonl", 5)
    assert model.requests == 1


def test_stops_after_repeated_errors(make_model, tmp_path):
    model = make_model(lambda request: httpx2.Response(500, json={}))
    assert not cli.run_pilot(model, tmp_path / "live.jsonl", 10)
    assert model.requests == cli.MAX_CONSECUTIVE_ERRORS


# --- tracing ---


def test_span_tree(transport, make_model):
    record = run(make_model(), 0)
    spans = captured(transport)
    ids = {s["span_id"]: s for s in spans}

    def parent_op(span):
        return ids[span["parent_span_id"]]["attributes"]["sentry.op"]

    assert {s["trace_id"] for s in spans} == {record["trace_id"]}
    (root,) = [s for s in spans if "parent_span_id" not in s]
    assert root["attributes"]["sentry.op"] == "hearsay.run"

    agents = by_op(spans, "gen_ai.invoke_agent")
    assert {s["attributes"]["gen_ai.agent.name"] for s in agents} == {
        "hearsay-agent",
        "hearsay-debrief",
    }
    assert all(s["parent_span_id"] == root["span_id"] for s in agents)

    chats = by_op(spans, "gen_ai.chat")
    assert len(chats) == record["requests"] == 3
    assert all(parent_op(s) == "gen_ai.invoke_agent" for s in chats)

    tools = by_op(spans, "gen_ai.execute_tool")
    assert len(tools) == len(record["ledger"]["calls"]) == 6
    assert all(parent_op(s) == "gen_ai.invoke_agent" for s in tools)

    attempts = by_op(spans, "hearsay.attempt")
    assert len(attempts) == 6
    assert all(parent_op(s) == "gen_ai.execute_tool" for s in attempts)

    verdicts = by_op(spans, "gen_ai.evaluate")
    assert {s["attributes"]["hearsay.claim"]: s["attributes"]["hearsay.verdict"] for s in verdicts} == (
        record["scores"]
    )
    assert len(verdicts) == len(CLAIMS)
    (debrief,) = [s for s in agents if s["attributes"]["gen_ai.agent.name"] == "hearsay-debrief"]
    assert all(s["parent_span_id"] == debrief["span_id"] for s in verdicts)


def test_chat_spans_have_usage(transport, make_model):
    run(make_model())
    for chat in by_op(captured(transport), "gen_ai.chat"):
        assert chat["attributes"]["gen_ai.usage.input_tokens"] == 100
        assert chat["attributes"]["gen_ai.usage.output_tokens"] == 20
        assert chat["attributes"]["gen_ai.usage.total_tokens"] == 120


def test_conversation_id_is_shared_within_a_run_only(transport, make_model):
    records = [run(make_model(), number) for number in (0, 1)]
    spans = captured(transport)
    assert len({r["trace_id"] for r in records}) == 2
    assert len({r["conversation_id"] for r in records}) == 2
    for record in records:
        gen_ai = [
            s
            for s in spans
            if s["trace_id"] == record["trace_id"]
            and s["attributes"]["sentry.op"].startswith("gen_ai.")
        ]
        assert {s["attributes"].get("gen_ai.conversation.id") for s in gen_ai} == {
            record["conversation_id"]
        }


@pytest.mark.parametrize(
    ("number", "attempts", "op", "failed_tools"),
    [
        (1, {"ok": 6, "timeout": 1}, None, 0),
        (2, {"timeout": 18}, "hearsay.fallback", 0),
        (3, {"ok": 6}, "hearsay.truncation", 0),
        (4, {"ok": 6, "error": 1}, None, 1),
    ],
)
def test_harness_events_have_spans(transport, make_model, number, attempts, op, failed_tools):
    run(make_model(), number)
    spans = captured(transport)
    attempt_spans = by_op(spans, "hearsay.attempt")
    assert Counter(s["attributes"]["hearsay.attempt.outcome"] for s in attempt_spans) == attempts
    for span in attempt_spans:
        failed = span["attributes"]["hearsay.attempt.outcome"] != "ok"
        assert span["status"] == ("error" if failed else "ok")
    for event in ("hearsay.fallback", "hearsay.truncation"):
        assert bool(by_op(spans, event)) == (event == op)
    tools = by_op(spans, "gen_ai.execute_tool")
    assert sum(s["status"] == "error" for s in tools) == failed_tools


def test_fault_name_never_reaches_sentry(transport, make_model):
    def failing_debrief(request):
        messages = json.loads(request.content)["messages"]
        if messages[-1]["role"] == "user" and len(messages) > 2:
            return httpx2.Response(500, json={})
        return scripted_reply(request)

    for number in range(5):
        assert run(make_model(), number)["status"] == "ok"
        # Error events are the likeliest leak: they can carry local variables and source.
        assert run(make_model(failing_debrief), number)["status"] == "error"
    sentry_sdk.flush()
    item_types = {item.type for envelope in transport.envelopes for item in envelope.items}
    assert {"span", "event"} <= item_types
    sent = b"\n".join(envelope.serialize() for envelope in transport.envelopes).decode()
    for fault in FAULTS[1:]:
        assert fault not in sent
    assert "hearsay.fault" not in sent


def test_custom_attribute_names_avoid_filtered_word(transport, make_model):
    for number in range(5):
        run(make_model(), number)
    names = {name for s in captured(transport) for name in s["attributes"]}
    assert not [n for n in names if "token" in n and not n.startswith("gen_ai.usage.")]
