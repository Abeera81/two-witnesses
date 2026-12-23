"""Read a run's trace back from Sentry and write it as compact text for the agent.

Only the solving phase is used. The debrief and its verdict spans hold the recorded
cause, so they are left out twice over: only children of the agent span are followed, and
only the span kinds named below are written.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

API_URL = "https://sentry.io/api/0/organizations/{org}/events/"
STATS_PERIOD = "14d"
PAGE_SIZE = 100
MAX_PAGES = 20

# Our name -> Sentry's field name, at most 20.
# Confirmed by the live trace-arm runs of 2026-12-22. Check any change with
# `hearsay reexamine --arm trace --dry-run`.
FIELDS = {
    "id": "id",
    "parent": "parent_span",
    "op": "span.op",
    "status": "span.status",
    "duration_ms": "span.duration",
    "start": "precise.start_ts",
    "agent": "gen_ai.agent.name",
    "tool": "gen_ai.tool.name",
    "arguments": "gen_ai.tool.call.arguments",
    "outcome": "hearsay.attempt.outcome",
    "source": "hearsay.source",
    "call_source": "hearsay.call.source",
    "error_type": "error.type",
    # Sentry addresses numeric custom attributes with this syntax.
    "call_index": "tags[hearsay.call.index,number]",
    "call_attempts": "tags[hearsay.call.attempts,number]",
    "attempt": "tags[hearsay.attempt.number,number]",
    "kept": "tags[hearsay.items.kept,number]",
    "dropped": "tags[hearsay.items.dropped,number]",
}

# (url, headers) -> (Link header, body)
Fetch = Callable[[str, dict], tuple[str, bytes]]


class SentryApiError(Exception):
    """Sentry's API refused the request or gave an unusable response."""


class TraceIncomplete(Exception):
    """The trace is missing, or lacks spans the run must have produced."""


def http_fetch(url: str, headers: dict) -> tuple[str, bytes]:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.headers.get("Link", ""), response.read()


def _next_cursor(link: str) -> str | None:
    for part in link.split(","):
        if 'rel="next"' in part and 'results="true"' in part:
            cursor = re.search(r'cursor="([^"]+)"', part)
            return cursor.group(1) if cursor else None
    return None


def fetch_spans(trace_id: str, org: str, token: str, fetch: Fetch = http_fetch) -> list[dict]:
    """All spans of a trace, keyed by the names in FIELDS."""
    return fetch_rows("spans", FIELDS, FIELDS["start"], trace_id, org, token, fetch)


def fetch_rows(
    dataset: str,
    fields: dict[str, str],
    sort: str,
    trace_id: str,
    org: str,
    token: str,
    fetch: Fetch = http_fetch,
) -> list[dict]:
    """All rows of a dataset that belong to a trace, keyed by the names in `fields`."""
    parameters = [
        ("dataset", dataset),
        ("query", f"trace:{trace_id}"),
        ("statsPeriod", STATS_PERIOD),
        ("per_page", str(PAGE_SIZE)),
        ("sort", sort),
        *(("field", field) for field in fields.values()),
    ]
    url = API_URL.format(org=urllib.parse.quote(org, safe=""))
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    found: dict[str, dict] = {}
    cursor = None
    for _ in range(MAX_PAGES):
        query = parameters + ([("cursor", cursor)] if cursor else [])
        try:
            link, body = fetch(f"{url}?{urllib.parse.urlencode(query)}", headers)
            rows = json.loads(body)["data"]
        except urllib.error.HTTPError as error:
            detail = error.read(300).decode("utf-8", "replace")
            raise SentryApiError(f"Sentry API returned {error.code}: {detail}") from error
        except OSError as error:
            raise SentryApiError(f"could not reach the Sentry API: {error}") from error
        except (ValueError, KeyError, TypeError) as error:
            raise SentryApiError("the Sentry API response has no readable `data`") from error
        for row in rows:
            item = {name: _clean(row.get(field)) for name, field in fields.items()}
            if item["id"] is None:
                raise SentryApiError(f"a row of {dataset} has no `{fields['id']}` field")
            found[item["id"]] = item
        cursor = _next_cursor(link)
        if cursor is None:
            return list(found.values())
    raise SentryApiError(f"trace {trace_id} has more than {MAX_PAGES} pages of {dataset}")


def _clean(value):
    return None if value == "" else value


def _need(span: dict, name: str):
    if span[name] is None:
        raise TraceIncomplete(f"span {span['id']} has no `{FIELDS[name]}`")
    return span[name]


def trace_text(spans: list[dict], messages: list[dict]) -> str:
    """Describe the solving phase, one line per span, in order.

    `messages` is the conversation the agent saw. It is used only to check that the trace
    has every model and tool call.
    """
    if not spans:
        raise TraceIncomplete("Sentry returned no spans for this trace")
    ids = {span["id"] for span in spans}
    for span in spans:
        if span["parent"] is not None and span["parent"] not in ids:
            raise TraceIncomplete(f"span {span['id']} has a parent that is not in the trace")
    agents = [
        s for s in spans if s["op"] == "gen_ai.invoke_agent" and s["agent"] == "hearsay-agent"
    ]
    if len(agents) != 1:
        raise TraceIncomplete(f"expected one hearsay-agent span, found {len(agents)}")

    def children(parent: dict, *ops: str) -> list[dict]:
        found = [s for s in spans if s["parent"] == parent["id"] and s["op"] in ops]
        return sorted(found, key=lambda s: _need(s, "start"))

    steps = children(agents[0], "gen_ai.chat", "gen_ai.execute_tool")
    tools = [s for s in steps if s["op"] == "gen_ai.execute_tool"]
    indexes = sorted(int(_need(s, "call_index")) for s in tools)
    expected = sum(m["role"] == "tool" for m in messages)
    if indexes != list(range(1, expected + 1)):
        raise TraceIncomplete(f"expected {expected} tool calls, found {len(tools)}")
    replies = sum(m["role"] == "assistant" for m in messages)
    if len(steps) - len(tools) < replies:
        raise TraceIncomplete(
            f"expected at least {replies} model calls, found {len(steps) - len(tools)}"
        )

    lines = []
    for number, step in enumerate(steps, 1):
        if step["op"] == "gen_ai.chat":
            lines.append(f"{number}. model call: {_result(step)}")
            continue
        arguments = f" {step['arguments']}" if step["arguments"] else ""
        lines.append(f"{number}. tool call {_need(step, 'tool')}{arguments}: {_result(step)}")
        lines += _tool_details(
            step, children(step, "hearsay.attempt", "hearsay.fallback", "hearsay.truncation")
        )
    return "\n".join(lines)


def _tool_details(tool: dict, details: list[dict]) -> list[str]:
    attempts = [s for s in details if s["op"] == "hearsay.attempt"]
    if len(attempts) != int(_need(tool, "call_attempts")):
        raise TraceIncomplete(f"tool span {tool['id']} is missing attempt spans")
    fell_back = any(s["op"] == "hearsay.fallback" for s in details)
    if fell_back != (tool["call_source"] == "mirror"):
        raise TraceIncomplete(f"tool span {tool['id']} and its fallback span do not agree")
    lines = []
    for span in details:
        if span["op"] == "hearsay.attempt":
            lines.append(
                f"   - attempt {int(_need(span, 'attempt'))}, source {_need(span, 'source')}: "
                f"{_need(span, 'outcome')}, {_duration(span)}"
            )
        elif span["op"] == "hearsay.fallback":
            lines.append(f"   - fallback to {_need(span, 'source')}: {_duration(span)}")
        else:
            lines.append(
                f"   - shorten result: {int(_need(span, 'kept'))} items kept, "
                f"{int(_need(span, 'dropped'))} dropped"
            )
    return lines


def _duration(span: dict) -> str:
    return f"{float(_need(span, 'duration_ms')):.0f} ms"


def _result(span: dict) -> str:
    error = f" ({span['error_type']})" if span["error_type"] else ""
    return f"{_need(span, 'status')}{error}, {_duration(span)}"
