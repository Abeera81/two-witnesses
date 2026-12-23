"""A scripted model and a fake Sentry API, for tests and offline runs. NOT real results."""

import json
import urllib.parse

import httpx2  # the OpenAI SDK's own HTTP library, not a separate dependency

from hearsay.fake import completion
from two_witnesses.conditions import QUESTION_PROMPT, QUESTIONS, TASKS
from two_witnesses.harness import WRITE_TOOL

FAKE_MODEL = "fake-scripted"


def reply(body: dict, content: str | None = None, tool_calls: list[tuple[str, dict]] = ()):
    """A Groq-shaped response that names the model asked for and counts the prompt."""
    data = completion(content, tool_calls).json()
    prompt = len(json.dumps([body["messages"], body.get("tools")])) // 4
    data["model"] = body["model"]
    data["usage"] |= {"prompt_tokens": prompt, "total_tokens": prompt + 20}
    return httpx2.Response(200, json=data)


def scripted_reply(request) -> httpx2.Response:
    """Read each package, repeating calls that gave no data, then save, answer and testify."""
    body = json.loads(request.content)
    messages = body["messages"]
    if messages[-1]["content"] == QUESTION_PROMPT:
        return reply(body, json.dumps(_testimony(messages)))
    task = next(task for task in TASKS if task.question == messages[1]["content"])
    results = _results(messages, task.tool)
    for name in task.packages:
        if name not in results:
            return reply(body, tool_calls=[(task.tool, {"name": name})])
    answer = task.solve(results)
    saved = any(call["function"]["name"] == WRITE_TOOL for call in _calls(messages))
    offered = [tool["function"]["name"] for tool in body["tools"]]
    if not saved and WRITE_TOOL in offered:
        return reply(body, tool_calls=[(WRITE_TOOL, {"names": answer})])
    return reply(body, f"ANSWER: {', '.join(answer) or 'none'}")


def _calls(messages: list[dict]) -> list[dict]:
    return [call for m in messages for call in m.get("tool_calls", [])]


def _results(messages: list[dict], tool: str) -> dict[str, dict]:
    """Usable results of the read tool, by package."""
    replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    return {
        json.loads(call["function"]["arguments"])["name"]: result
        for call, result in zip(_calls(messages), replies, strict=True)
        if call["function"]["name"] == tool and "name" in result
    }


def _testimony(messages: list[dict]) -> dict:
    """Say yes to what the conversation plainly shows, and no to everything else."""
    seen = " ".join(m["content"] for m in messages if m["role"] == "tool")
    shown = {"tool_exception": '"error"' in seen, "soft_error": "unavailable" in seen}
    return {key: "yes" if shown.get(about) else "no" for key, about in QUESTIONS.items()}


def fake_sentry_fetch(spans: list[dict], events: list[dict]):
    """Answer Sentry API requests from captured spans and events, in the API's row format."""

    def fetch(url: str, headers: dict) -> tuple[str, bytes]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        trace_id = query["query"][0].removeprefix("trace:")
        if query["dataset"] == ["spans"]:
            found = [_span_values(s) for s in spans if s["trace_id"] == trace_id]
        else:
            found = [
                _event_values(e) for e in events if e["contexts"]["trace"]["trace_id"] == trace_id
            ]
        rows = [{field: _value(values, field) for field in query["field"]} for values in found]
        return "", json.dumps({"data": rows, "meta": {}}).encode()

    return fetch


def _value(values: dict, field: str):
    return values.get(field.removeprefix("tags[").removesuffix(",number]"))


def _span_values(span: dict) -> dict:
    return span["attributes"] | {
        "id": span["span_id"],
        "parent_span": span.get("parent_span_id"),
        "span.op": span["attributes"]["sentry.op"],
        "span.status": span["status"],
        "span.duration": (span["end_timestamp"] - span["start_timestamp"]) * 1000,
        "precise.start_ts": span["start_timestamp"],
    }


def _event_values(event: dict) -> dict:
    if "exception" in event:
        error = event["exception"]["values"][-1]
        title = f"{error['type']}: {error['value']}"
    else:
        title = event["message"]
    return {
        "id": event["event_id"],
        "issue": "FAKE-1",
        "title": title,
        "message": title,
        "trace.span": event["contexts"]["trace"]["span_id"],
        "timestamp": event["timestamp"],
    }
