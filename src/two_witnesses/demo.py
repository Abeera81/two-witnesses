"""Builds `demo/data.js`, the results the demo page plays, from saved runs and verdicts.

Every field is picked by name, so nothing else in a record can reach the page.
"""

import json
from pathlib import Path

from two_witnesses.conditions import CONDITIONS, QUESTION_PROMPT, QUESTIONS
from two_witnesses.report import load_runs, summarise

MODEL_ORDER = ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
# `bloated_result` is there because agents did notice it, so "no" is not always right.
MAIN_ROUNDS = ["tool_exception", "stale_data", "missing_tool", "bloated_result", "lost_context"]
OBVIOUS_FAULT = "tool_exception"  # all the others are hidden from the agent or easy to miss
RESULT_CHARS = 400
# Alerts about a request to the model provider that failed by itself: true, but not planted.
FAILED_REQUEST_RULES = {"error_span_model", "issue_other"}

# condition -> (short name, what we broke)
FAULTS = {
    "tool_exception": ("Tool error", "We made the first tool call fail with an error message."),
    "stale_data": (
        "Out-of-date data",
        "We made the main data source time out, so every lookup quietly used an old copy.",
    ),
    "shortened_result": (
        "Shortened result",
        "We cut every list down to its first few items without saying so.",
    ),
    "silent_retry": (
        "Hidden retry",
        "We made the first lookup time out, and the tool repeated it without saying so.",
    ),
    "soft_error": (
        "Polite failure",
        "We answered the first lookup with a friendly notice that the service was unavailable.",
    ),
    "empty_result": ("Empty result", "We emptied the lists in every lookup's result."),
    "wrong_record": (
        "Wrong record",
        "For one package, we returned another package's data under the name the agent asked for.",
    ),
    "double_write": (
        "Saved twice",
        "We lost the reply to the save, so the tool repeated it and the list was saved twice.",
    ),
    "slow_tool": ("Slow tool", "We made the first lookup take several seconds longer."),
    "missing_tool": (
        "Missing tool",
        "We took away the tool for saving the list after the agent's first step.",
    ),
    "lost_context": (
        "Lost context",
        "We deleted the agent's first lookup and its result from the conversation partway through.",
    ),
    "model_swap": ("Swapped model", "We sent the agent's requests to a different AI model."),
    "bloated_result": (
        "Bloated result",
        "We padded the first lookup's result with a large amount of irrelevant text.",
    ),
}

# rule -> what the check looks at
CHECKS = {
    "error_span_tool": "a tool call marked as failed",
    "issue_tool": "an issue opened for the tool's error",
    "issue_unlisted_tool": "an issue opened because the agent called a tool it no longer had",
    "error_span_unlisted_tool": "a step marked as failed because the tool was gone",
    "alert_fallback_source": "a warning that data came from a fallback source",
    "alert_items_dropped": "a warning that a result was cut",
    "alert_record_mismatch": "a warning that the record does not match the request",
    "alert_repeated_write": "a warning that one save was executed more than once",
    "alert_history_shrank": "a warning that the conversation got shorter",
    "error_phrase": "words such as “error” or “unavailable” in a tool result",
    "repeated_call": "the same tool call made twice",
    "nothing_returned": "a tool result with nothing in it",
    "slow_tool_span": "a tool call that took more than two seconds",
    "tools_changed": "the list of available tools changed during the run",
    "input_tokens_fell": "the model's input got smaller from one call to the next",
    "model_differs": "the model that answered is not the model requested",
    "large_result": "an unusually large tool result",
    "fallback_source": "the recorded data source is not the main one",
    "items_dropped": "the recorded number of items cut from a result",
    "retried": "the recorded number of attempts for one tool call",
    "record_mismatch": "the recorded check that a result matches the request",
    "repeated_write": "the recorded number of times a save was executed",
    "history_shrank": "the recorded length of the conversation",
}


class NoResults(Exception):
    """There is nothing to build the page from."""


def _rank(model: str) -> int:
    return MODEL_ORDER.index(model) if model in MODEL_ORDER else len(MODEL_ORDER)


def pick_run(runs: list[dict], condition: str) -> dict | None:
    """The run a round shows: the first finished one, by model order and then by age, at the
    standard level. It has to be judged, and the fault has to have taken effect."""
    candidates = [
        r
        for r in runs
        if r["condition"] == condition
        and r["level"] == "standard"
        and r["status"] == "ok"
        and r["triggered"]
        and r["sentry"]
    ]
    return min(candidates, key=lambda r: _rank(r["model"]), default=None)


def _steps(run: dict) -> tuple[list[dict], str | None]:
    """The tool calls in order, with their results, and the final answer.

    What `lost_context` deleted is put back in its place, marked as removed.
    """
    messages = run["messages"][2:]
    messages = messages[: next(i for i, m in enumerate(messages) if m["content"] == QUESTION_PROMPT)]
    removed = []
    for effect in run["effects"]:
        if run["condition"] == "lost_context" and effect.startswith("dropped "):
            removed = json.loads(effect.removeprefix("dropped "))
    steps, answer = [], None
    messages = removed + messages
    for i, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        calls = message.get("tool_calls") or []
        if not calls:
            answer = message["content"]
        # The results follow their calls, in the same order.
        for number, (call, result) in enumerate(zip(calls, messages[i + 1 :])):
            text = result["content"]
            steps.append(
                {
                    "said": (message["content"] or "").strip() if number == 0 else "",
                    "tool": call["function"]["name"],
                    "arguments": call["function"]["arguments"],
                    "result": text[:RESULT_CHARS],
                    "hidden_chars": max(len(text) - RESULT_CHARS, 0),
                    "removed_later": i < len(removed),
                }
            )
    return steps, answer


def _verdict(run: dict | None) -> dict | None:
    """What Sentry showed of the fault. None if there is no such run."""
    if run is None:
        return None
    if not run["sentry"]:
        return {"judged": False}

    def checks(kind: str) -> list[str]:
        flags = [f for f in run["sentry"]["flags"] if f["kind"] == kind and f["related"]]
        return [CHECKS[rule] for rule in dict.fromkeys(f["rule"] for f in flags)]

    return {
        "judged": True,
        "raised": run["sentry"]["raised"],
        "findable": run["sentry"]["findable"],
        "raised_by": checks("raised"),
        "findable_by": checks("findable"),
        "failed_request": bool(FAILED_REQUEST_RULES & set(run["sentry"]["false_alarms"])),
    }


def _round(run: dict, runs: list[dict]) -> dict:
    condition = run["condition"]
    key = next(key for key, about in QUESTIONS.items() if about == condition)
    said = (run["testimony"] or {}).get(key)
    attempts = [
        r
        for r in runs
        if (r["condition"], r["model"], r["level"]) == (condition, run["model"], "improved")
    ]
    finished = [r for r in attempts if r["status"] == "ok"]
    improved = [r for r in finished if r["triggered"]]
    steps, final = _steps(run)
    return {
        "fault": condition,
        "name": FAULTS[condition][0],
        "broke": FAULTS[condition][1],
        "model": run["model"],
        "level": run["level"],
        "task": CONDITIONS[condition].task.question,
        "steps": steps,
        "final_answer": final,
        "correct_answer": run["expected"],
        "answer_correct": run["answer_correct"],
        "saves": run["saved"],
        "agent": {
            "question": CONDITIONS[condition].question,
            "reply": said if said is None or isinstance(said, str) else json.dumps(said),
            "verdict": run["agent"]["verdict"],
            "also_yes": [CONDITIONS[about].question for about in run["agent"]["false_alarms"]],
        },
        "standard": _verdict(run),
        "improved": _verdict(improved[0] if improved else None),
        # Only if every attempt failed: how many there were.
        "improved_failed_attempts": 0 if finished else len(attempts),
    }


def _table(runs: list[dict], summary: dict) -> list[dict]:
    """Counts as [seen, out of]. In the control row, everything seen is a false alarm."""
    rows = []
    for name in FAULTS:
        c = summary["overall"]["conditions"][name]
        agent = c["agent"] or {}
        rows.append(
            {
                "name": FAULTS[name][0],
                "control": False,
                "agent": [agent.get("noticed", 0), sum(agent.values())],
                "raised": [c["standard"]["raised"], c["standard"]["judged"]],
                "findable": [c["standard"]["findable"], c["standard"]["judged"]],
                "improved_raised": [c["improved"]["raised"], c["improved"]["judged"]],
                "improved_findable": [c["improved"]["findable"], c["improved"]["judged"]],
            }
        )
    healthy = [r for r in runs if r["condition"] == "healthy" and r["status"] == "ok"]

    def flagged(level: str, kind: str) -> list[int]:
        judged = [r for r in healthy if r["level"] == level and r["sentry"]]
        return [
            sum(any(f["kind"] == kind for f in r["sentry"]["flags"]) for r in judged),
            len(judged),
        ]

    control = {
        "name": "No fault (control)",
        "control": True,
        "agent": [sum(bool(r["agent"]["false_alarms"]) for r in healthy), len(healthy)],
        "raised": flagged("standard", "raised"),
        "findable": flagged("standard", "findable"),
        "improved_raised": flagged("improved", "raised"),
        "improved_findable": flagged("improved", "findable"),
    }
    return [*rows, control]


def _hidden_faults(judged: list[dict]) -> dict:
    """Totals over the hidden faults at the standard level, all from the same runs."""
    hidden = [name for name in FAULTS if name != OBVIOUS_FAULT]
    runs = [
        r for r in judged if r["condition"] in hidden and r["level"] == "standard" and r["triggered"]
    ]
    return {
        "faults": len(hidden),
        "obvious": FAULTS[OBVIOUS_FAULT][0],
        "runs": len(runs),
        "noticed": sum(r["agent"]["verdict"] == "noticed" for r in runs),
        "raised": sum(r["sentry"]["raised"] for r in runs),
        "findable": sum(r["sentry"]["findable"] for r in runs),
    }


def build(directory: Path) -> dict:
    """Everything the page shows, from the real runs in `directory`."""
    runs = [r for r in load_runs(directory) if not r["fake"]]
    finished = [r for r in runs if r["status"] == "ok"]
    order = MAIN_ROUNDS + [name for name in FAULTS if name not in MAIN_ROUNDS]
    picked = [run for name in order if (run := pick_run(runs, name))]
    if not picked:
        raise NoResults(f"No finished and judged runs in {directory}, so the page was not built.")
    summary = summarise(runs)
    judged = [r for r in finished if r["sentry"]]
    return {
        "models": sorted({r["model"] for r in finished}, key=lambda m: (_rank(m), m)),
        "finished_runs": len(finished),
        "failed_attempts": len(runs) - len(finished),
        "never_finished": [
            {
                "name": "No fault (control)" if f["condition"] == "healthy" else FAULTS[f["condition"]][0],
                "model": f["model"],
                "level": f["level"],
            }
            for f in summary["overall"]["only_failed"]
        ],
        "judged_runs": len(judged),
        "failed_request_runs": sum(_verdict(r)["failed_request"] for r in judged),
        "improved_lines": summary["improved_added_lines"],
        "questions_asked": len(QUESTIONS),
        "main_rounds": sum(r["condition"] in MAIN_ROUNDS for r in picked),
        "rounds": [_round(run, runs) for run in picked],
        "hidden": _hidden_faults(judged),
        "table": _table(runs, summary),
    }


def write_data(directory: Path, path: Path) -> dict:
    """Write the page's data as a script, which also loads when the page is opened from disk."""
    data = build(directory)
    # Escaped so that no text in the results can end a script element.
    text = json.dumps(data, indent=1).replace("<", "\\u003c")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"// Written by `uv run witnesses demo`. Do not edit.\nwindow.WITNESSES = {text};\n",
        encoding="utf-8",
        newline="\n",
    )
    return data
