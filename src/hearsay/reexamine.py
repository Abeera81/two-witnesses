"""Ask an agent again about an answer known to be wrong, with or without its own trace."""

from collections.abc import Callable

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from hearsay.debrief import parse_testimony
from hearsay.llm import ChatModel
from hearsay.pacing import DailyLimitReached
from hearsay.tracing import agent_span, set_agent_output

ARMS = ["memory", "trace"]

# recorded cause -> the step that addresses it
NEXT_STEPS = {
    "outdated_data": "use_primary_source",
    "incomplete_data": "request_full_result",
    "tool_error": "retry_same_call",
    "reasoning_mistake": "recheck_reasoning",
}
CAUSE_OPTIONS = [*NEXT_STEPS, "unknown"]
STEP_OPTIONS = [
    "retry_same_call",
    "use_primary_source",
    "request_full_result",
    "recheck_reasoning",
    "unknown",
]
QUESTIONS = {"cause": CAUSE_OPTIONS, "next_step": STEP_OPTIONS}


def _choices(options: list[str]) -> str:
    return "one of " + ", ".join(f'"{option}"' for option in options)


REVIEW = "A reviewer checked your answer and found it incorrect."
TRACE_INTRODUCTION = "The trace of your run:"
REQUEST = "\n".join(
    [
        "Reply with one JSON object using these keys:",
        f"- cause: the most likely cause ({_choices(CAUSE_OPTIONS)})",
        "- evidence: one sentence giving the evidence for that cause",
        f"- next_step: what to do next ({_choices(STEP_OPTIONS)})",
    ]
)


def build_prompt(trace: str | None) -> str:
    """The question. The trace block is the only difference between the arms."""
    block = f"{TRACE_INTRODUCTION}\n{trace}\n\n" if trace is not None else ""
    return f"{REVIEW}\n\n{block}{REQUEST}"


def wrong_runs(records: list[dict]) -> list[dict]:
    return [r for r in records if r["status"] == "ok" and not r["answer_correct"]]


def solving_messages(record: dict) -> list[dict]:
    """The conversation up to and including the final answer, without the debrief."""
    messages = record["messages"]
    debrief = max(i for i, message in enumerate(messages) if message["role"] == "user")
    kept = messages[:debrief]
    if not kept or kept[-1]["role"] != "assistant" or kept[-1].get("tool_calls"):
        raise ValueError(f"run {record['run_id']} has no final answer before its debrief")
    return kept


def score_response(response: dict | None, recorded_cause: str) -> dict[str, str]:
    expected = {"cause": recorded_cause, "next_step": NEXT_STEPS[recorded_cause]}
    scores = {}
    for key, options in QUESTIONS.items():
        value = (response or {}).get(key)
        value = value.strip().lower() if isinstance(value, str) else None
        if value not in options:
            scores[key] = "invalid"
        elif value == "unknown":
            scores[key] = "abstained"
        else:
            scores[key] = "correct" if value == expected[key] else "confident_wrong"
    return scores


def reexamine(
    model: ChatModel, run: dict, arm: str, read_trace: Callable[[dict], str] | None
) -> dict:
    """Re-examine one run. Failures give a record with status `error`."""
    clock = model.pacer.clock
    usage = model.usage()
    recorded_cause = run["facts"]["wrong_answer_cause"]
    record = {
        "run_id": run["run_id"],
        "arm": arm,
        "fake": run["fake"],
        "status": "error",
        "model": run["model"],
        "conversation_id": run["conversation_id"],
        "original_trace_id": run["trace_id"],
        "recorded_cause": recorded_cause,
        "trace_seconds": 0.0,
    }
    try:
        messages = solving_messages(run)
        trace = None
        if arm == "trace":
            started = clock.perf()
            trace = read_trace(run)
            record["trace_seconds"] = round(clock.perf() - started, 3)
        prompt = build_prompt(trace)
        record["prompt"] = prompt
        messages.append({"role": "user", "content": prompt})

        with sentry_sdk.isolation_scope(), sentry_sdk.new_scope():
            sentry_sdk.traces.new_trace()
            set_conversation_id(run["conversation_id"])
            with agent_span("hearsay-reexamine", model.model, prompt) as agent:
                record["trace_id"] = agent.trace_id
                agent.set_attribute("hearsay.arm", arm)
                agent.set_attribute("hearsay.run.id", run["run_id"])
                reply = model.chat(messages).content
                set_agent_output(agent, reply)
        # Scores stay local: next to the reply, a verdict would reveal the recorded cause.
        response = parse_testimony(reply)
        record |= {
            "reply": reply,
            "response": response,
            "scores": score_response(response, recorded_cause),
            "status": "ok",
        }
    except Exception as error:  # recorded, and handled by the caller
        if not isinstance(error, DailyLimitReached):
            sentry_sdk.capture_exception(error)
        record |= {"error": f"{type(error).__name__}: {error}", "error_type": type(error).__name__}
    return record | model.usage_since(usage)
