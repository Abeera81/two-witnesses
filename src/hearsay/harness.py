"""The tool layer around the agent: retries, fallback, truncation and fault injection.

What happens here is written to the ledger and to spans. The model gets only the string
returned by `Harness.call`, which, as in ordinary wrappers, says nothing about it.
"""

import json
import zlib

from hearsay.pacing import Clock
from hearsay.tasks import limit_items, load_snapshot, read_tool
from hearsay.tracing import span

FAULTS = ["none", "timeout_then_ok", "primary_down", "truncated", "visible_error"]

MAX_RETRIES = 2
TIMEOUT_SECONDS = 0.15
RESULT_LIMIT = 20  # items; longer than any list in the snapshots
FAULT_RESULT_LIMIT = 4
VISIBLE_ERROR = "503 Service Unavailable"
# attempt outcome -> `error.type` on its span
ERROR_TYPES = {"timeout": "timeout", "error": "service_unavailable"}


def _tool(name: str, description: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Package name"}},
                "required": ["name"],
            },
        },
    }


TOOLS = [
    _tool("get_package", "Get a package's license and the Python versions it supports."),
    _tool("list_releases", "List a package's recent releases with dates, oldest first."),
    _tool("get_dependencies", "List a package's dependencies."),
]
TOOL_NAMES = [tool["function"]["name"] for tool in TOOLS]


def fault_for(task_index: int, seed: int) -> str:
    """Rotate faults over tasks, so each block of ten runs has every fault twice."""
    return FAULTS[(task_index + seed) % len(FAULTS)]


def _latency(source: str, tool: str, name: str) -> float:
    """A small repeatable stand-in for network time: 20 to 110 ms in 10 ms steps."""
    return 0.02 + 0.01 * (zlib.crc32(f"{source}/{tool}/{name}".encode()) % 10)


class Harness:
    def __init__(self, fault: str, clock: Clock):
        if fault not in FAULTS:
            raise ValueError(f"unknown fault: {fault}")
        self.fault = fault
        self.clock = clock
        self.snapshots = {source: load_snapshot(source) for source in ("primary", "mirror")}
        self.calls: list[dict] = []

    @property
    def ledger(self) -> dict:
        return {"fault": self.fault, "calls": self.calls}

    def call(self, tool: str, arguments: str) -> str:
        """Run one tool call and return the message for the model."""
        call = {
            "index": len(self.calls) + 1,
            "tool": tool,
            "arguments": arguments,
            "attempts": [],
            "source": None,
            "items_dropped": 0,
            "error": None,
            "error_type": None,
        }
        self.calls.append(call)
        started = self.clock.perf()
        with span(
            f"execute_tool {tool}",
            "gen_ai.execute_tool",
            gen_ai__operation__name="execute_tool",
            gen_ai__tool__name=tool,
            gen_ai__tool__call__arguments=arguments,
            hearsay__call__index=call["index"],
        ) as tool_span:
            message = self._execute(call)
            tool_span.set_attribute("gen_ai.tool.call.result", message)
            tool_span.set_attribute("hearsay.call.attempts", len(call["attempts"]))
            if call["source"]:
                tool_span.set_attribute("hearsay.call.source", call["source"])
            if call["error"]:
                tool_span.status = "error"
                tool_span.set_attribute("error.type", call["error_type"])
        call["duration_ms"] = round((self.clock.perf() - started) * 1000, 1)
        return message

    def _execute(self, call: dict) -> str:
        name, error = self._validate(call)
        if error:
            return self._fail(call, *error)

        for number in range(1, MAX_RETRIES + 2):
            outcome = self._attempt(call, number, name)
            if outcome == "error":
                return self._fail(call, VISIBLE_ERROR, ERROR_TYPES[outcome])
            if outcome == "ok":
                call["source"] = "primary"
                break
        else:
            with span("fallback to mirror", "hearsay.fallback", hearsay__source="mirror"):
                self.clock.sleep(_latency("mirror", call["tool"], name))
            call["source"] = "mirror"

        result = read_tool(self.snapshots[call["source"]], call["tool"], name)
        limit = FAULT_RESULT_LIMIT if self.fault == "truncated" else RESULT_LIMIT
        result, call["items_dropped"] = limit_items(result, limit)
        if call["items_dropped"]:
            with span(
                "shorten result",
                "hearsay.truncation",
                hearsay__items__kept=limit,
                hearsay__items__dropped=call["items_dropped"],
            ):
                pass
        return json.dumps(result)

    def _validate(self, call: dict) -> tuple[str, tuple[str, str] | None]:
        """Return the package name, and an (error message, error type) for a bad call."""
        if call["tool"] not in TOOL_NAMES:
            return "", ("unknown tool", "unknown_tool")
        try:
            name = json.loads(call["arguments"])["name"].strip().lower()
        except (ValueError, KeyError, TypeError, AttributeError):
            return "", ('arguments must be {"name": "<package>"}', "invalid_arguments")
        if name not in self.snapshots["primary"]:
            return "", ("package not found", "package_not_found")
        return name, None

    def _fail(self, call: dict, error: str, error_type: str) -> str:
        call["error"], call["error_type"] = error, error_type
        return json.dumps({"error": error})

    def _attempt(self, call: dict, number: int, name: str) -> str:
        with span(
            f"attempt {number}",
            "hearsay.attempt",
            hearsay__attempt__number=number,
            hearsay__source="primary",
        ) as attempt:
            outcome = self._outcome(call["index"], number)
            self.clock.sleep(
                TIMEOUT_SECONDS
                if outcome == "timeout"
                else _latency("primary", call["tool"], name)
            )
            attempt.set_attribute("hearsay.attempt.outcome", outcome)
            if outcome != "ok":
                attempt.status = "error"
                attempt.set_attribute("error.type", ERROR_TYPES[outcome])
        call["attempts"].append(outcome)
        return outcome

    def _outcome(self, call_index: int, attempt: int) -> str:
        if self.fault == "primary_down":
            return "timeout"
        if self.fault == "timeout_then_ok" and call_index == 1 and attempt == 1:
            return "timeout"
        if self.fault == "visible_error" and call_index == 1:
            return "error"
        return "ok"
