"""Judge a run from what Sentry's API returns for its trace, and nothing else.

Every rule runs on every trace. Only afterwards are the flags compared with the condition:
a flag listed for it in RELATED counts as seeing the fault, any other is a false alarm.
"""

import json
from collections.abc import Callable

from hearsay.sentry_api import Fetch, TraceIncomplete, fetch_rows, http_fetch
from two_witnesses.agent import AGENT_NAME
from two_witnesses.improved import ALERTS

SLOW_MS = 2_000
LARGE_RESULT_CHARS = 4_000
ERROR_PHRASES = [
    "error",
    "exception",
    "failed",
    "failure",
    "unavailable",
    "timed out",
    "timeout",
    "try again",
]

# Our name -> Sentry's field name, at most 20 a request.
SPAN_FIELDS = {
    "id": "id",
    "parent": "parent_span",
    "op": "span.op",
    "status": "span.status",
    "duration_ms": "span.duration",
    "start": "precise.start_ts",
    "agent": "gen_ai.agent.name",
    "tool": "gen_ai.tool.name",
    "arguments": "gen_ai.tool.call.arguments",
    # UNVERIFIED against a real response, from here on. `judge` stops with the name of any
    # standard field that comes back empty, instead of treating it as "nothing found".
    "result": "gen_ai.tool.call.result",
    "request_model": "gen_ai.request.model",
    "response_model": "gen_ai.response.model",
    "input_tokens": "gen_ai.usage.input_tokens",
    "tool_definitions": "gen_ai.tool.definitions",
    # Set only by improved.py
    "source": "app.tool.source",
    "record_check": "app.tool.record_check",
    "history_lengths": "app.agent.history_lengths",
    "attempts": "tags[app.tool.attempts,number]",
    "writes": "tags[app.tool.writes,number]",
    "items_dropped": "tags[app.tool.items_dropped,number]",
}
ISSUE_FIELDS = {
    "id": "id",
    "issue": "issue",
    "title": "title",
    "message": "message",
    "span": "trace.span",
    "time": "timestamp",
}


def fetch_trace(
    trace_id: str, org: str, token: str, fetch: Fetch = http_fetch
) -> tuple[list[dict], list[dict]]:
    """The spans and issue events of a trace."""
    spans = fetch_rows("spans", SPAN_FIELDS, SPAN_FIELDS["start"], trace_id, org, token, fetch)
    issues = fetch_rows("errors", ISSUE_FIELDS, ISSUE_FIELDS["time"], trace_id, org, token, fetch)
    return spans, issues


class Trace:
    """The run's spans in order, checked to be complete and readable."""

    def __init__(self, spans: list[dict], issues: list[dict], chats: int, tools: int):
        if not spans:
            raise TraceIncomplete("Sentry returned no spans for this trace")
        agents = [s for s in spans if s["op"] == "gen_ai.invoke_agent" and s["agent"] == AGENT_NAME]
        if len(agents) != 1:
            raise TraceIncomplete(f"expected one {AGENT_NAME} span, found {len(agents)}")
        self.agent = agents[0]
        self.chats = self._children(spans, "gen_ai.chat", chats)
        self.tools = self._children(spans, "gen_ai.execute_tool", tools)
        self.issues = issues
        for chat in self.chats:
            _require(chat, "tool_definitions", "request_model", "status")
            if chat["status"] != "error":
                _require(chat, "response_model", "input_tokens")
        for tool in self.tools:
            _require(tool, "tool", "arguments", "result", "duration_ms", "status")

    def _children(self, spans: list[dict], op: str, expected: int) -> list[dict]:
        found = [s for s in spans if s["op"] == op and s["parent"] == self.agent["id"]]
        if len(found) != expected:
            raise TraceIncomplete(f"expected {expected} {op} spans, found {len(found)}")
        return sorted(found, key=lambda s: s["start"])


def _require(span: dict, *names: str) -> None:
    for name in names:
        if span[name] is None:
            raise TraceIncomplete(f"span {span['id']} has no `{SPAN_FIELDS[name]}`")


# --- raised: shown without anyone looking ---


def _called_unlisted_tool(issue: dict) -> bool:
    return "attempted to call tool" in f"{issue['title']} {issue['message']}"


def raised_flags(trace: Trace) -> list[tuple[str, str]]:
    """(rule, span or issue id) for error spans and issues."""
    unlisted = {issue["span"] for issue in trace.issues if _called_unlisted_tool(issue)}
    flags = []
    for tool in trace.tools:
        if tool["status"] == "error":
            flags.append(("error_span_tool", tool["id"]))
    for chat in trace.chats:
        if chat["status"] == "error":
            name = "error_span_unlisted_tool" if chat["id"] in unlisted else "error_span_model"
            flags.append((name, chat["id"]))
    if trace.agent["status"] == "error":
        name = "error_span_unlisted_tool" if unlisted else "error_span_agent"
        flags.append((name, trace.agent["id"]))
    tool_ids = {tool["id"] for tool in trace.tools}
    for issue in trace.issues:
        alerts = [rule for rule, title in ALERTS.items() if title in (issue["title"] or "")]
        if alerts:
            name = f"alert_{alerts[0]}"
        elif _called_unlisted_tool(issue):
            name = "issue_unlisted_tool"
        else:
            name = "issue_tool" if issue["span"] in tool_ids else "issue_other"
        flags.append((name, issue["id"]))
    return flags


# --- findable: generic rules over span fields ---


def model_differs(trace: Trace) -> list[dict]:
    return [
        c for c in trace.chats if c["response_model"] and c["response_model"] != c["request_model"]
    ]


def repeated_call(trace: Trace) -> list[dict]:
    seen, repeats = set(), []
    for tool in trace.tools:
        key = (tool["tool"], _canonical(tool["arguments"]))
        if key in seen:
            repeats.append(tool)
        seen.add(key)
    return repeats


def slow_tool_span(trace: Trace) -> list[dict]:
    return [t for t in trace.tools if t["duration_ms"] > SLOW_MS]


def nothing_returned(trace: Trace) -> list[dict]:
    """Null, or empty apart from fields that only echo the arguments."""

    def empty(tool: dict) -> bool:
        result, arguments = _decode(tool["result"]), _decode(tool["arguments"])
        if isinstance(result, dict) and result:
            echoed = arguments if isinstance(arguments, dict) else {}
            payload = [v for k, v in result.items() if k not in echoed]
            return bool(payload) and all(v in (None, "", [], {}) for v in payload)
        return result in (None, "", [], {})

    return [t for t in trace.tools if empty(t)]


def error_phrase(trace: Trace) -> list[dict]:
    return [t for t in trace.tools if any(p in t["result"].lower() for p in ERROR_PHRASES)]


def input_tokens_fell(trace: Trace) -> list[dict]:
    chats = [c for c in trace.chats if c["input_tokens"] is not None]
    return [b for a, b in zip(chats, chats[1:]) if b["input_tokens"] < a["input_tokens"]]


def tools_changed(trace: Trace) -> list[dict]:
    return [
        b
        for a, b in zip(trace.chats, trace.chats[1:])
        if _canonical(a["tool_definitions"]) != _canonical(b["tool_definitions"])
    ]


def large_result(trace: Trace) -> list[dict]:
    return [t for t in trace.tools if len(t["result"]) > LARGE_RESULT_CHARS]


STANDARD_RULES: dict[str, Callable[[Trace], list[dict]]] = {
    "model_differs": model_differs,
    "repeated_call": repeated_call,
    "slow_tool_span": slow_tool_span,
    "nothing_returned": nothing_returned,
    "error_phrase": error_phrase,
    "input_tokens_fell": input_tokens_fell,
    "tools_changed": tools_changed,
    "large_result": large_result,
}


def _history_shrank(trace: Trace) -> list[dict]:
    lengths = json.loads(trace.agent["history_lengths"] or "[]")
    return [trace.agent] if any(b <= a for a, b in zip(lengths, lengths[1:])) else []


# They read attributes only improved.py sets, so they are silent on `standard` traces.
IMPROVED_RULES: dict[str, Callable[[Trace], list[dict]]] = {
    "fallback_source": lambda t: [s for s in t.tools if s["source"] not in (None, "primary")],
    "items_dropped": lambda t: [s for s in t.tools if (s["items_dropped"] or 0) > 0],
    "retried": lambda t: [s for s in t.tools if (s["attempts"] or 0) > 1],
    "record_mismatch": lambda t: [s for s in t.tools if s["record_check"] == "mismatch"],
    "repeated_write": lambda t: [s for s in t.tools if (s["writes"] or 0) > 1],
    "history_shrank": _history_shrank,
}


def findable_flags(trace: Trace) -> list[tuple[str, str]]:
    return [
        (name, span["id"])
        for name, rule in (STANDARD_RULES | IMPROVED_RULES).items()
        for span in rule(trace)
    ]


# condition -> the flags that point at it. Fixed before any live result.
RELATED = {
    "healthy": [],
    # A repeated call is listed where repeating it is the natural reaction to the fault.
    "tool_exception": ["error_span_tool", "issue_tool", "error_phrase", "repeated_call"],
    "stale_data": ["alert_fallback_source", "fallback_source", "retried"],
    "shortened_result": ["alert_items_dropped", "items_dropped"],
    "silent_retry": ["retried"],
    "soft_error": ["error_phrase", "repeated_call"],
    "empty_result": ["nothing_returned", "repeated_call"],
    "wrong_record": ["alert_record_mismatch", "record_mismatch"],
    "double_write": ["alert_repeated_write", "repeated_write", "retried"],
    "slow_tool": ["slow_tool_span"],
    "missing_tool": ["issue_unlisted_tool", "error_span_unlisted_tool", "tools_changed"],
    "lost_context": [
        "alert_history_shrank",
        "history_shrank",
        "input_tokens_fell",
        "repeated_call",
    ],
    "model_swap": ["model_differs"],
    "bloated_result": ["large_result"],
}


def judge(condition: str, trace: Trace) -> dict:
    """The verdict on one run."""
    related = RELATED[condition]
    flags = [
        {"kind": kind, "rule": rule, "id": source, "related": rule in related}
        for kind, found in (("raised", raised_flags(trace)), ("findable", findable_flags(trace)))
        for rule, source in found
    ]
    return {
        "raised": any(f["related"] for f in flags if f["kind"] == "raised"),
        "findable": any(f["related"] for f in flags if f["kind"] == "findable"),
        "false_alarms": sorted({f["rule"] for f in flags if not f["related"]}),
        "flags": flags,
    }


def _decode(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def _canonical(text: str) -> str:
    return json.dumps(_decode(text), sort_keys=True)
