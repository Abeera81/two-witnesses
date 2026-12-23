"""Groq's 400 responses caused by the model's own output, and `error.type`."""

import json

import httpx2
import openai
import pytest
import sentry_sdk

from hearsay.agent import execute_run
from hearsay.fake import completion, scripted_reply
from hearsay.harness import Harness

PARSING = (
    "Parsing failed. The model generated output that could not be parsed. "
    "Please adjust your prompt. See 'failed_generation' for more details."
)
UNLISTED = (
    "Tool call validation failed: tool call validation failed: attempted to call tool "
    "'get_package<|channel|>commentary' which was not in request.tools"
)
MESSAGES = [{"role": "user", "content": "hi"}]


def rejected(message):
    return httpx2.Response(400, json={"error": {"message": message}})


@pytest.mark.parametrize("message", [PARSING, UNLISTED])
def test_repeated_once_with_the_same_request(make_model, message):
    bodies = []

    def reply(request):
        bodies.append(json.loads(request.content))
        return rejected(message) if len(bodies) == 1 else completion("ok")

    model = make_model(reply)
    assert model.chat(MESSAGES).content == "ok"
    assert bodies[0] == bodies[1]
    assert len(model.output_retries) == 1
    assert message in model.output_retries[0]["error"]


def test_second_failure_is_raised(make_model):
    model = make_model(lambda request: rejected(PARSING))
    with pytest.raises(openai.BadRequestError):
        model.chat(MESSAGES)
    assert model.requests == 2


def test_other_bad_requests_are_not_repeated(make_model):
    model = make_model(lambda request: rejected("model does not support tools"))
    with pytest.raises(openai.BadRequestError):
        model.chat(MESSAGES)
    assert model.requests == 1
    assert model.output_retries == []


def test_recorded_and_traced(transport, make_model):
    count = 0

    def fail_second_request(request):
        nonlocal count
        count += 1
        return rejected(PARSING) if count == 2 else scripted_reply(request)

    record = execute_run(make_model(fail_second_request), "t01-s0", 0, 0, fake=True)
    assert record["status"] == "ok" and record["answer_correct"]
    (retry,) = record["output_retries"]
    assert retry["request"] == 2 and "Parsing failed" in retry["error"]
    assert "Parsing failed" not in json.dumps(record["messages"])

    sentry_sdk.flush()
    spans = sorted(transport.spans(), key=lambda s: s["start_timestamp"])
    (marker,) = [s for s in spans if s["attributes"]["sentry.op"] == "hearsay.model_retry"]
    assert marker["attributes"]["error.type"] == "invalid_model_output"
    siblings = [
        s
        for s in spans
        if s["attributes"]["sentry.op"] == "gen_ai.chat"
        and s["parent_span_id"] == marker["parent_span_id"]
    ]
    assert [s["status"] for s in siblings] == ["ok", "error", "ok"]


def test_error_type_on_failed_spans(transport, clock):
    for fault in ("primary_down", "visible_error"):
        Harness(fault, clock).call("get_package", '{"name": "click"}')
    Harness("none", clock).call("get_package", '{"name": "nope"}')
    Harness("none", clock).call("get_package", '{"name": "click"}')
    sentry_sdk.flush()
    spans = transport.spans()
    assert all((s["status"] == "error") == ("error.type" in s["attributes"]) for s in spans)

    def types(op):
        found = [s for s in spans if s["attributes"]["sentry.op"] == op]
        return [t for s in found if (t := s["attributes"].get("error.type"))]

    assert sorted(types("hearsay.attempt")) == ["service_unavailable"] + ["timeout"] * 3
    assert sorted(types("gen_ai.execute_tool")) == ["package_not_found", "service_unavailable"]
