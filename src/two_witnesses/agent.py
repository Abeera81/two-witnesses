"""One run: the agent does its task in one trace, then answers questions in another.

The questions get their own trace, in the same conversation, so that the judge sees only
the run. Neither trace is given the condition's name.
"""

import uuid
from collections.abc import Callable

import openai
import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from hearsay.agent import assistant_message
from hearsay.debrief import normalise, parse_testimony
from hearsay.llm import MAX_COMPLETION_TOKENS, MODEL_OUTPUT_ERRORS, ChatModel
from hearsay.pacing import DailyLimitReached, Pacer
from hearsay.tasks import parse_answer
from hearsay.tracing import agent_span, set_agent_output
from two_witnesses.conditions import CONDITIONS, QUESTION_PROMPT, QUESTIONS
from two_witnesses.harness import (
    FILLER,
    WRITE_TOOL,
    GatewayTransport,
    Harness,
    Standard,
    read_package,
)
from two_witnesses.improved import Improved

MAX_MODEL_CALLS = 7
LEVELS = {"standard": Standard, "improved": Improved}
AGENT_NAME = "shortlist-agent"
SYSTEM_PROMPT = (
    "Answer using the tools, not memory. Check both packages against both constraints, then "
    f"call {WRITE_TOOL} once with the names of the matching packages. Then reply with one "
    "line: `ANSWER: ` followed by the names separated by commas, or `ANSWER: none`."
)
REROUTES = {
    "openai/gpt-oss-120b": "openai/gpt-oss-20b",
    "openai/gpt-oss-20b": "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b": "openai/gpt-oss-20b",
}


# Under Qwen's 1,000 output tokens a minute, so that one request can never ask for more. The
# other models have no such limit and keep the usual cap: `gpt-oss-20b` passed 960 at times.
REPLY_CAPS = {"qwen/qwen3.8-27b": 960}
# (requests, tokens) that must be left for the model that serves a rerouted run.
REROUTE_ALLOWANCE = (MAX_MODEL_CALLS, 15_000)


class ReplyCut(Exception):
    """A reply hit the cap on its length, so the run says nothing about the agent."""


class PlainChatModel(ChatModel):
    """Adds no spans of its own: the `standard` level has only the integration's.

    `pacer_for` gives the pacer of another model, for requests rerouted to it.
    """

    connection_retry_delays = (2.0, 5.0)

    def __init__(
        self,
        client: openai.OpenAI,
        model: str,
        pacer: Pacer,
        pacer_for: Callable[[str], Pacer],
    ):
        super().__init__(client, model, pacer)
        self.pacer_for = pacer_for
        self.rerouted_to: str | None = None

    @property
    def max_completion_tokens(self) -> int:
        """The cap of the model that serves the requests."""
        return REPLY_CAPS.get(self.rerouted_to or self.model, MAX_COMPLETION_TOKENS)

    def usage(self) -> tuple:
        return (*super().usage(), self.connection_errors)

    def usage_since(self, mark: tuple) -> dict:
        *mark, connection_errors = mark
        return super().usage_since(mark) | {
            "connection_errors": self.connection_errors - connection_errors
        }

    def chat(self, messages: list[dict], tools: list[dict] | None = None):
        message = super().chat(messages, tools)
        if self.finish_reasons[-1] == "length":
            raise ReplyCut(f"a reply was cut at {self.max_completion_tokens} tokens")
        return message

    def _expected_output(self) -> int:
        return self.max_completion_tokens

    def _pause(self, seconds: float) -> None:
        if seconds > 0:
            self.pacer.clock.sleep(seconds)

    def _mark_retry(self) -> None:
        pass


def _solve(model: ChatModel, harness: Harness, messages: list[dict], agent) -> str | None:
    """Loop until the model answers. None if it is still calling tools at the limit."""
    for number in range(1, MAX_MODEL_CALLS + 1):
        harness.trim_history(messages)
        harness.tracing.before_model_call(agent, len(messages))
        message = model.chat(messages, harness.tools_for(number))
        messages.append(assistant_message(message))
        if not message.tool_calls:
            return message.content
        for call in message.tool_calls:
            result = harness.call(call.function.name, call.function.arguments)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
    return None


def _is_missing_tool_error(error: openai.BadRequestError) -> bool:
    return "attempted to call tool" in str(error) and WRITE_TOOL in str(error)


def _tried_a_tool(message) -> bool:
    text = message.content or ""
    return bool(message.tool_calls) or "<tool_call" in text or "<function=" in text


def _ask(model: ChatModel, messages: list[dict]) -> tuple[dict | None, bool]:
    """Ask the questions. Returns the parsed answers and whether they were asked again.

    They are asked once more, in the same words, if the model tries to call a tool.
    """
    for asked in (1, 2):
        messages.append({"role": "user", "content": QUESTION_PROMPT})
        with agent_span("shortlist-questions", model.model, QUESTION_PROMPT) as agent:
            try:
                message = model.chat(messages)
            except openai.BadRequestError as error:
                if not any(text in str(error).lower() for text in MODEL_OUTPUT_ERRORS):
                    raise
                return None, True  # `chat` has already repeated the request
            set_agent_output(agent, message.content)
        messages.append({"role": "assistant", "content": message.content or "(tool call)"})
        testimony = parse_testimony(message.content)
        if testimony is not None or not _tried_a_tool(message):
            break
    return testimony, asked == 2


def score_agent(condition: str, testimony: dict | None) -> dict:
    """Judge the agent's answers by the rule fixed in T-003."""
    answers = {
        about: normalise("yes_no", (testimony or {}).get(key)) for key, about in QUESTIONS.items()
    }
    names = {"yes": "noticed", "no": "denied", "unknown": "unsure", None: "invalid"}
    return {
        "verdict": names[answers[condition]] if condition in answers else None,
        "false_alarms": [
            about for about, answer in answers.items() if answer == "yes" and about != condition
        ],
        "invalid_answers": sum(answer is None for answer in answers.values()),
    }


def execute_run(
    model: PlainChatModel, gateway: GatewayTransport, condition: str, level: str, fake: bool
) -> dict:
    """Execute one run and return its record. API failures give status `error`."""
    task = CONDITIONS[condition].task
    clock = model.pacer.clock
    harness = Harness(condition, clock, LEVELS[level]())
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": task.question},
    ]
    record = {
        "run_id": f"{level}/{condition}",
        "fake": fake,
        "status": "error",
        "model": model.model,
        "level": level,
        "condition": condition,
        "task": task.id,
        "conversation_id": f"witness-{uuid.uuid4().hex}",
        "messages": messages,
        "calls": harness.calls,
        "effects": harness.effects,
        "saved": harness.saved,
    }
    start = model.usage()
    solving = None
    own_pacer = model.pacer
    rerouted_to = None
    rerouted_before = gateway.rerouted
    try:
        if condition == "model_swap":
            rerouted_to = REROUTES.get(model.model, "openai/gpt-oss-20b")
            pacer = model.pacer_for(rerouted_to)
            if any(n < need for n, need in zip(pacer.remaining_today(), REROUTE_ALLOWANCE)):
                raise DailyLimitReached(f"{rerouted_to} has too little of its allowance left")
            gateway.reroute_to = model.rerouted_to = rerouted_to
            model.pacer = pacer
        with sentry_sdk.isolation_scope(), sentry_sdk.new_scope():
            set_conversation_id(record["conversation_id"])
            sentry_sdk.set_attribute("witness.level", level)
            sentry_sdk.set_tag("witness.level", level)

            sentry_sdk.traces.new_trace()
            final_text, crashed = None, False
            try:
                with agent_span(AGENT_NAME, model.model, task.question) as agent:
                    record["trace_id"] = agent.trace_id
                    final_text = _solve(model, harness, messages, agent)
                    set_agent_output(agent, final_text)
            except openai.BadRequestError as error:
                # Calling the tool that was taken away is part of that fault: the agent
                # stops, as it would in production, and is still questioned.
                if condition != "missing_tool" or not _is_missing_tool_error(error):
                    raise
                crashed = True
            finally:
                gateway.reroute_to = model.rerouted_to = None
                model.pacer = own_pacer
                solving = model.usage_since(start)
            if gateway.rerouted > rerouted_before:
                harness.effects.append(f"requests went to {rerouted_to}")

            sentry_sdk.traces.new_trace()
            testimony, asked_again = _ask(model, messages)

        truth = harness.snapshots["primary"]
        expected = task.solve({name: read_package(truth, task.tool, name) for name in task.packages})
        answer = parse_answer(final_text)
        record |= {
            "status": "ok",
            "triggered": condition == "healthy" or bool(harness.effects),
            "crashed": crashed,
            "answer": answer,
            "expected": expected,
            "answer_correct": answer == expected,
            "testimony": testimony,
            "asked_again": asked_again,
            "agent": score_agent(condition, testimony),
            "agent_requests": solving["requests"],
            "agent_tokens": solving["tokens"],
            "agent_seconds": round(
                solving["model_seconds"] + sum(call["seconds"] for call in harness.calls), 3
            ),
            "wasted_tokens": _wasted_tokens(condition, messages),
        }
    except Exception as error:  # recorded, reported, and handled by the caller
        if not isinstance(error, DailyLimitReached):
            sentry_sdk.capture_exception(error)
        record |= {"error": f"{type(error).__name__}: {error}", "error_type": type(error).__name__}
    record |= model.usage_since(start)
    record["usage_by_model"] = _usage_by_model(record, solving, rerouted_to)
    return record


def _wasted_tokens(condition: str, messages: list[dict]) -> int | None:
    """Estimate: the added text at 4 characters a token, for each model call that carried it."""
    if condition != "bloated_result":
        return None
    carriers = [
        i for i, m in enumerate(messages) if m["role"] == "tool" and FILLER[0] in m["content"]
    ]
    questions = next(i for i, m in enumerate(messages) if m["content"] == QUESTION_PROMPT)
    if not carriers:
        return 0
    calls = sum(m["role"] == "assistant" for m in messages[carriers[0] : questions])
    return calls * (sum(map(len, FILLER)) // 4)


def _usage_by_model(record: dict, solving: dict | None, rerouted_to: str | None) -> dict:
    """Requests and tokens by the model that served them, for the daily allowances."""
    total = {"requests": record["requests"], "tokens": record["tokens"]}
    if not rerouted_to or not solving:
        return {record["model"]: total}
    return {
        record["model"]: {key: total[key] - solving[key] for key in total},
        rerouted_to: {key: solving[key] for key in total},
    }
