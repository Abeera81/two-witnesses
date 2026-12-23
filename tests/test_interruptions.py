"""Dropped connections, and conditions that never finished, on the fake clock."""

import json

import httpx2
import openai
import pytest
import sentry_sdk

from hearsay.fake import completion
from hearsay.pacing import Pacer
from hearsay.report import load_records
from two_witnesses import cli
from two_witnesses.agent import execute_run
from two_witnesses.conditions import QUESTION_PROMPT
from two_witnesses.fake import fake_sentry_fetch, scripted_reply
from two_witnesses.harness import LATENCY_SECONDS
from two_witnesses.report import build_report, load_runs, summarise

MESSAGES = [{"role": "user", "content": "hi"}]
DROP = httpx2.ConnectError("[SSL] record layer failure")
TIMEOUT = httpx2.ReadTimeout("timed out")


class Unreliable:
    """Fails the given requests, counted from 1, and answers the others from the script."""

    def __init__(self, failures):
        self.failures = failures
        self.bodies = []

    def __call__(self, request):
        self.bodies.append(request.content)
        if error := self.failures.get(len(self.bodies)):
            if isinstance(error, Exception):
                raise error
            return error
        return scripted_reply(request)


@pytest.mark.parametrize("level", ["standard", "improved"])
@pytest.mark.parametrize(
    ("failures", "waits"),
    [({2: DROP}, [2]), ({2: DROP, 3: TIMEOUT}, [2, 5]), ({1: TIMEOUT, 4: DROP}, [2, 2])],
)
def test_run_survives_dropped_connections(transport, clock, tmp_path, level, failures, waits):
    groq = Unreliable(failures)
    model, gateway = cli.fake_model(clock, groq)
    path = tmp_path / "m.jsonl"
    assert cli.run_conditions(model, gateway, path, level, ["healthy"], fake=True)
    (record,) = load_records(path)
    assert record["connection_errors"] == len(failures)
    assert record["agent_requests"] == 4 + len(failures)
    assert record["requests"] == len(model.pacer.day) == 5 + len(failures)
    # The only other pauses are the three tool calls.
    assert [s for s in clock.sleeps if s != LATENCY_SECONDS] == waits
    for number in failures:
        assert groq.bodies[number] == groq.bodies[number - 1]  # sent again unchanged

    # Every attempt has the integration's span and nothing else, so the judge accepts it.
    sentry_sdk.flush()
    spans = [s for s in transport.spans() if s["trace_id"] == record["trace_id"]]
    chats = [s for s in spans if s["attributes"]["sentry.op"] == "gen_ai.chat"]
    assert len(chats) == record["agent_requests"]
    assert sum(s["status"] == "error" for s in chats) == len(failures)
    assert {s["attributes"]["sentry.op"] for s in spans} == {
        "gen_ai.invoke_agent",
        "gen_ai.chat",
        "gen_ai.execute_tool",
    }
    fetch = fake_sentry_fetch(transport.spans(), cli.captured_events(transport))
    assert cli.judge_runs(tmp_path, "org", "secret", fetch, float("inf"))
    (run,) = load_runs(tmp_path)
    assert run["sentry"]["false_alarms"] == ["error_span_model", "issue_other"]
    assert "Connection errors in all attempts: " + str(len(failures)) in cli.write_report(tmp_path)


def test_three_in_a_row_end_the_run(clock):
    groq = Unreliable({2: DROP, 3: TIMEOUT, 4: DROP})
    record = execute_run(*cli.fake_model(clock, groq), "healthy", "standard", True)
    assert (record["status"], record["error_type"]) == ("error", "APIConnectionError")
    assert record["connection_errors"] == 3 and record["requests"] == len(groq.bodies) == 4
    assert "agent" not in record


def test_dropped_questions_are_sent_again(clock):
    groq = Unreliable({5: DROP})
    record = execute_run(*cli.fake_model(clock, groq), "healthy", "standard", True)
    assert record["status"] == "ok" and record["testimony"] and not record["asked_again"]
    assert (record["agent_requests"], record["requests"]) == (4, 6)
    assert QUESTION_PROMPT in [m["content"] for m in json.loads(groq.bodies[5])["messages"]]


def test_rate_limits_and_drops_have_separate_budgets(clock):
    refusal = httpx2.Response(429, headers={"retry-after": "1"}, json={})
    groq = Unreliable({1: DROP, 2: refusal, 3: DROP, 4: refusal, 5: DROP})
    record = execute_run(*cli.fake_model(clock, groq), "healthy", "standard", True)
    assert record["error_type"] == "APIConnectionError" and record["requests"] == 5
    assert record["connection_errors"] == 3 and record["rate_limits"] == {"unknown": 2}


def test_pacer_keeps_the_estimate_of_a_dropped_request(clock):
    model, _ = cli.fake_model(clock, lambda request: replies.pop(0)(request))

    def drop(request):
        raise DROP

    replies = [drop, lambda request: completion("ok")]
    model.pacer = Pacer(clock)
    model.chat(MESSAGES)
    dropped, answered = model.pacer.minute
    assert dropped.output == 2_048 and answered.output == 20
    assert model.tokens == 120  # only what was reported


def test_hearsay_does_not_send_again(make_model, clock):
    def drop(request):
        raise DROP

    model = make_model(drop)
    start = model.usage()
    with pytest.raises(openai.APIConnectionError):
        model.chat(MESSAGES)
    assert model.requests == 1 and clock.sleeps == []
    assert "connection_errors" not in model.usage_since(start)


def test_conditions_with_only_failed_attempts_are_listed(clock):
    done = execute_run(*cli.fake_model(clock), "healthy", "standard", True) | {"sentry": None}

    def failed(model, level, condition, error_type):
        kept = {k: v for k, v in done.items() if k not in ("agent", "connection_errors")}
        return kept | {
            "status": "error",
            "model": model,
            "level": level,
            "condition": condition,
            "error_type": error_type,
        }

    runs = [
        failed("a", "standard", "empty_result", "BadRequestError"),
        failed("a", "standard", "empty_result", "BadRequestError"),
        failed("a", "standard", "empty_result", "APIConnectionError"),
        failed("a", "standard", "healthy", "ReplyCut"),
        done | {"model": "a"},  # finished in the end
        failed("a", "improved", "healthy", "ReplyCut"),  # but not at this level
        done | {"model": "b"},
    ]
    summary = summarise(runs)
    report = build_report(summary)
    section, rest = report.split("== a ==")[1].split("== b ==")
    listed = [line.strip() for line in section.splitlines() if " failed (" in line]
    assert listed == [
        "a, standard, empty_result: 3 failed (APIConnectionError 1, BadRequestError 2)",
        "a, improved, healthy: 1 failed (ReplyCut 1)",
    ]
    assert "Conditions with only failed attempts: none" in rest.split("== overall ==")[0]
    assert len(summary["overall"]["only_failed"]) == 2
    # An older record has no count, but its error shows that there was one.
    assert summary["overall"]["connection_errors"] == 1
