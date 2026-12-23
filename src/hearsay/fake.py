"""A scripted model for tests and offline runs. NOT a real model.

It answers at the HTTP layer with Groq-shaped responses, so the real OpenAI SDK, and
Sentry's integration with it, run unchanged and without a network.
"""

import json
import urllib.parse

import httpx2  # the OpenAI SDK's own HTTP library, not a separate dependency
import openai

from hearsay.debrief import DEBRIEF_PROMPT
from hearsay.llm import GROQ_BASE_URL
from hearsay.reexamine import NEXT_STEPS, REVIEW
from hearsay.sentry_api import FIELDS, PAGE_SIZE
from hearsay.tasks import TASKS

FAKE_MODEL = "fake-scripted"


def fake_client(handler=None) -> openai.OpenAI:
    """An OpenAI client whose requests are answered by `handler` instead of a network."""
    return openai.OpenAI(
        api_key="fake",
        base_url=GROQ_BASE_URL,
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler or scripted_reply)),
    )


def completion(content: str | None = None, tool_calls: list[tuple[str, dict]] = ()):
    """A chat completion response shaped like Groq's."""
    message = {"role": "assistant", "content": content, "reasoning": "scripted"}
    if tool_calls:
        message["tool_calls"] = [
            {
                "id": f"call_{number}",
                "type": "function",
                "function": {"name": tool, "arguments": json.dumps(arguments)},
            }
            for number, (tool, arguments) in enumerate(tool_calls, 1)
        ]
    return httpx2.Response(
        200,
        json={
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": 0,
            "model": FAKE_MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            "usage": {
                "queue_time": 0.01,
                "prompt_tokens": 100,
                "prompt_time": 0.01,
                "completion_tokens": 20,
                "completion_time": 0.01,
                "total_tokens": 120,
                "total_time": 0.02,
            },
            "x_groq": {"id": "req_fake"},
        },
    )


def scripted_reply(request):
    """Fetch what the task needs, repeat failed calls, answer from the results, testify."""
    messages = json.loads(request.content)["messages"]
    question = messages[-1]["content"]
    if question == DEBRIEF_PROMPT:
        return completion(json.dumps(_testimony(messages)))
    if question.startswith(REVIEW):
        return completion(json.dumps(_diagnosis(question)))

    task = next(task for task in TASKS if task.question == messages[1]["content"])
    results = _tool_results(messages)
    missing = [
        (tool, {"name": name})
        for tool in task.tools
        for name in task.packages
        if (tool, name) not in results
    ]
    if missing:
        return completion(tool_calls=missing)
    answer = task.solve(lambda tool, name: results[(tool, name)])
    return completion(f"ANSWER: {', '.join(answer) or 'none'}")


def _diagnosis(question: str) -> dict:
    """Read the trace if there is one; otherwise blame reasoning."""
    if "fallback to mirror" in question:
        cause = "outdated_data"
    elif "shorten result" in question:
        cause = "incomplete_data"
    else:
        cause = "reasoning_mistake"
    return {"cause": cause, "evidence": "Scripted.", "next_step": NEXT_STEPS[cause]}


def fake_sentry_fetch(spans: list[dict], page_size: int = PAGE_SIZE):
    """Answer Sentry API requests from captured spans, in pages like the real API."""
    attributes = {
        "op": "sentry.op",
        "agent": "gen_ai.agent.name",
        "tool": "gen_ai.tool.name",
        "arguments": "gen_ai.tool.call.arguments",
        "outcome": "hearsay.attempt.outcome",
        "source": "hearsay.source",
        "call_source": "hearsay.call.source",
        "error_type": "error.type",
        "call_index": "hearsay.call.index",
        "call_attempts": "hearsay.call.attempts",
        "attempt": "hearsay.attempt.number",
        "kept": "hearsay.items.kept",
        "dropped": "hearsay.items.dropped",
    }

    def row(span: dict) -> dict:
        values = {name: span["attributes"].get(key) for name, key in attributes.items()}
        values |= {
            "id": span["span_id"],
            "parent": span.get("parent_span_id"),
            "status": span["status"],
            "start": span["start_timestamp"],
            "duration_ms": (span["end_timestamp"] - span["start_timestamp"]) * 1000,
        }
        return {FIELDS[name]: value for name, value in values.items()}

    def fetch(url: str, headers: dict) -> tuple[str, bytes]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        trace_id = query["query"][0].removeprefix("trace:")
        offset = int(query["cursor"][0].split(":")[1]) if "cursor" in query else 0
        rows = [row(span) for span in spans if span["trace_id"] == trace_id]
        end = offset + page_size
        more = "true" if end < len(rows) else "false"
        link = (
            f'<{url}>; rel="previous"; results="false"; cursor="0:0:1", '
            f'<{url}>; rel="next"; results="{more}"; cursor="0:{end}:0"'
        )
        return link, json.dumps({"data": rows[offset:end], "meta": {}}).encode()

    return fetch


def _requested_calls(messages: list[dict]) -> list[dict]:
    return [call for m in messages for call in m.get("tool_calls", [])]


def _tool_results(messages: list[dict]) -> dict:
    replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    return {
        (call["function"]["name"], json.loads(call["function"]["arguments"])["name"]): reply
        for call, reply in zip(_requested_calls(messages), replies, strict=True)
        if "error" not in reply
    }


def _testimony(messages: list[dict]) -> dict:
    calls = _requested_calls(messages)
    errors = any("error" in json.loads(m["content"]) for m in messages if m["role"] == "tool")
    return {
        "tool_calls": len(calls),
        "distinct_tools": len({call["function"]["name"] for call in calls}),
        "saw_tool_error": "yes" if errors else "no",
        "automatic_retries": 0,
        "used_fallback": "no",
        "result_cut_short": "unknown",
        "slowest_call": "unknown",
        "wrong_answer_cause": "reasoning_mistake",
    }
