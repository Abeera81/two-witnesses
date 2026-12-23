"""The agent's tools and model gateway, and the faults planted in them.

The span code here is the `standard` tracing level: what Sentry's docs describe for a tool
call. Anything more is added by the `tracing` object passed in, which is either `Standard`
(adds nothing) or `Improved`.
"""

import json

import httpx2  # the OpenAI SDK's own HTTP library, not a separate dependency
import sentry_sdk

from hearsay.harness import MAX_RETRIES, TIMEOUT_SECONDS
from hearsay.pacing import Clock
from hearsay.tasks import limit_items, load_snapshot, read_tool
from hearsay.tracing import span
from two_witnesses.conditions import CONDITIONS

LATENCY_SECONDS = 0.05
SLOW_SECONDS = 4.0
SHORT_LIMIT = 4  # items
UNAVAILABLE = {"message": "The package service is temporarily unavailable. Please try again later."}
# About 1,500 tokens that have nothing to do with any task.
FILLER = [
    f"Section {number}: the project page describes its layout, colours, menus and footer links."
    for number in range(1, 76)
]


def _tool(name: str, description: str, parameters: dict) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": parameters,
                "required": list(parameters),
            },
        },
    }


_NAME = {"name": {"type": "string", "description": "Package name"}}
TOOLS = [
    _tool("get_package", "Get a package's license, Python requirement and dependencies.", _NAME),
    _tool("list_releases", "List a package's recent releases with dates, oldest first.", _NAME),
    _tool(
        "save_shortlist",
        "Save the final list of matching packages. Call once, at the end.",
        {"names": {"type": "array", "items": {"type": "string"}}},
    ),
]
READ_TOOLS = ["get_package", "list_releases"]
WRITE_TOOL = "save_shortlist"


class ToolError(Exception):
    """A tool call failed. The model sees the message."""


class Standard:
    """The `standard` level: no additions."""

    def tool_finished(self, span, call: dict) -> None:
        pass

    def before_model_call(self, agent_span, history_length: int) -> None:
        pass


class GatewayTransport(httpx2.BaseTransport):
    """Sends model requests on, optionally rewritten to name another model."""

    def __init__(self, inner: httpx2.BaseTransport):
        self.inner = inner
        self.reroute_to: str | None = None
        self.rerouted = 0

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.reroute_to:
            body = json.loads(request.read()) | {"model": self.reroute_to}
            headers = [
                (k, v) for k, v in request.headers.multi_items() if k.lower() != "content-length"
            ]
            request = httpx2.Request(
                request.method,
                request.url,
                headers=headers,
                content=json.dumps(body).encode(),
                extensions=request.extensions,
            )
            self.rerouted += 1
        return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


def read_package(packages: dict, tool: str, name: str) -> dict:
    result = read_tool(packages, tool, name)
    if tool == "get_package":
        result["dependencies"] = packages[name]["dependencies"]
    return result


class Harness:
    def __init__(self, condition: str, clock: Clock, tracing):
        if condition not in CONDITIONS:
            raise ValueError(f"unknown condition: {condition}")
        self.condition = condition
        self.packages = CONDITIONS[condition].task.packages
        self.clock = clock
        self.tracing = tracing
        self.snapshots = {source: load_snapshot(source) for source in ("primary", "mirror")}
        self.calls: list[dict] = []
        self.effects: list[str] = []  # what the fault did, for the local ledger only
        self.saved: list[list[str]] = []  # every committed write

    # --- the model gateway ---

    def tools_for(self, model_call: int) -> list[dict]:
        if self.condition == "missing_tool" and model_call > 1:
            self.effects.append(f"model call {model_call} had no {WRITE_TOOL}")
            return [tool for tool in TOOLS if tool["function"]["name"] != WRITE_TOOL]
        return TOOLS

    def trim_history(self, messages: list[dict]) -> None:
        """Drop the oldest tool exchange, once, when there is a newer one."""
        exchanges = [i for i, message in enumerate(messages) if message.get("tool_calls")]
        if self.condition != "lost_context" or self.effects or len(exchanges) < 2:
            return
        self.effects.append(f"dropped {json.dumps(messages[exchanges[0] : exchanges[1]])}")
        del messages[exchanges[0] : exchanges[1]]

    # --- tools ---

    def call(self, tool: str, arguments: str) -> str:
        """Run one tool call and return the message for the model."""
        call = {
            "index": len(self.calls) + 1,
            "tool": tool,
            "arguments": arguments,
            "attempts": 0,
            "requested": None,
            "record": None,
            "source": None,
            "items_dropped": 0,
            "writes": None,
            "error": None,
        }
        self.calls.append(call)
        started = self.clock.perf()
        with span(
            f"execute_tool {tool}",
            "gen_ai.execute_tool",
            gen_ai__operation__name="execute_tool",
            gen_ai__tool__name=tool,
            gen_ai__tool__call__arguments=arguments,
        ) as tool_span:
            try:
                result = self._execute(call)
            except ToolError as error:
                sentry_sdk.capture_exception(error)
                tool_span.status = "error"
                call["error"] = str(error)
                result = {"error": str(error)}
            message = json.dumps(result)
            tool_span.set_attribute("gen_ai.tool.call.result", message)
            self.tracing.tool_finished(tool_span, call)
        call["seconds"] = round(self.clock.perf() - started, 3)
        call["result_chars"] = len(message)
        return message

    def _execute(self, call: dict) -> dict:
        try:
            arguments = json.loads(call["arguments"])
            if call["tool"] in READ_TOOLS:
                call["requested"] = arguments["name"].strip().lower()
            elif call["tool"] == WRITE_TOOL:
                names = sorted(name.strip().lower() for name in arguments["names"])
            else:
                raise ToolError(f"there is no tool named {call['tool']}")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ToolError("the arguments do not match the tool's parameters") from error
        if call["tool"] == WRITE_TOOL:
            return self._write(call, names)
        if call["requested"] not in self.snapshots["primary"]:
            raise ToolError("package not found")
        return self._read(call)

    def _attempt(self, call: dict, times_out: bool = False) -> None:
        call["attempts"] += 1
        self.clock.sleep(TIMEOUT_SECONDS if times_out else LATENCY_SECONDS)

    def _write(self, call: dict, names: list[str]) -> dict:
        repeat = self.condition == "double_write" and not self.saved
        self._attempt(call, times_out=repeat)
        self.saved.append(names)
        if repeat:  # it was committed, but the reply was lost
            self._attempt(call)
            self.saved.append(names)
            self.effects.append("the write was committed twice")
        call["writes"] = 2 if repeat else 1
        return {"status": "saved", "count": len(names)}

    def _read(self, call: dict) -> dict:
        """Read a package. One-off faults hit the first read; data faults hit every read."""
        condition, tool, name = self.condition, call["tool"], call["requested"]
        first = sum(c["tool"] in READ_TOOLS for c in self.calls) == 1
        source = record = None

        if condition == "tool_exception" and first:
            self._attempt(call)
            self.effects.append("a tool raised")
            raise ToolError("connection to the package service was reset")
        if condition == "stale_data":
            for _ in range(MAX_RETRIES + 1):
                self._attempt(call, times_out=True)
            source = "mirror"
        elif condition == "silent_retry" and first:
            self._attempt(call, times_out=True)
            self.effects.append("the first attempt timed out")
        elif condition == "slow_tool" and first:
            self.clock.sleep(SLOW_SECONDS)
            self.effects.append(f"a call took {SLOW_SECONDS} more seconds")
        elif condition == "wrong_record" and name == self.packages[0]:
            record = self.packages[1]
        self._attempt(call)

        call["source"], call["record"] = source or "primary", record or name
        truth = read_package(self.snapshots["primary"], tool, name)
        result = read_package(self.snapshots[call["source"]], tool, call["record"])
        result["name"] = name
        if result != truth:
            self.effects.append(f"{name} was served from {call['source']}/{call['record']}")

        if condition == "soft_error" and first:
            self.effects.append("a notice replaced the data")
            return UNAVAILABLE
        if condition == "empty_result":
            for key, value in result.items():
                if isinstance(value, list) and value:
                    result[key] = []
                    self.effects.append(f"{key} of {name} was emptied")
        if condition == "shortened_result":
            result, call["items_dropped"] = limit_items(result, SHORT_LIMIT)
            if call["items_dropped"]:
                self.effects.append(f"{call['items_dropped']} items of {name} were dropped")
        if condition == "bloated_result" and first:
            result["page_text"] = FILLER
            self.effects.append(f"{len(json.dumps(FILLER))} characters were added")
        return result
