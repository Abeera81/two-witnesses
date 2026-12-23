"""The matrix of who noticed what, and `summary.json` for the demo page."""

from collections import Counter
from pathlib import Path

from hearsay.report import load_records
from two_witnesses import improved
from two_witnesses.conditions import CONDITIONS
from two_witnesses.rules import RELATED

AGENT_VERDICTS = ["noticed", "denied", "unsure", "invalid"]
CONNECTION_ERRORS = ("APIConnectionError", "APITimeoutError")


def added_lines() -> int:
    """Lines of improved.py that are not blank: all that the improved level adds."""
    text = Path(improved.__file__).read_text(encoding="utf-8")
    return sum(bool(line.strip()) for line in text.splitlines())


def load_runs(directory: Path) -> list[dict]:
    """Every record under `directory`, with its verdict (or None) as `sentry`."""
    runs = []
    for path in sorted(directory.glob("*.jsonl")):
        verdicts = {v["trace_id"]: v for v in load_records(directory / "verdicts" / path.name)}
        for record in load_records(path):
            verdict = verdicts.get(record["trace_id"]) if record["status"] == "ok" else None
            runs.append(record | {"sentry": verdict})
    return runs


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _condition_summary(runs: list[dict]) -> dict:
    triggered = [r for r in runs if r["triggered"]]
    agent = Counter(r["agent"]["verdict"] for r in triggered if r["agent"]["verdict"])
    levels = {}
    for level in ("standard", "improved"):
        judged = [r for r in triggered if r["level"] == level and r["sentry"]]
        levels[level] = {
            "judged": len(judged),
            "raised": sum(r["sentry"]["raised"] for r in judged),
            "findable": sum(r["sentry"]["findable"] for r in judged),
            "seen": sum(r["sentry"]["raised"] or r["sentry"]["findable"] for r in judged),
            "rules": dict(
                Counter(
                    rule
                    for r in judged
                    for rule in {f["rule"] for f in r["sentry"]["flags"] if f["related"]}
                )
            ),
        }
    wasted = [r["wasted_tokens"] for r in triggered if r["wasted_tokens"] is not None]
    return {
        "runs": len(runs),
        "not_triggered": len(runs) - len(triggered),
        "agent": {verdict: agent[verdict] for verdict in AGENT_VERDICTS} if agent else None,
        **levels,
        "answers_right": sum(r["answer_correct"] for r in triggered),
        "crashed": sum(r["crashed"] for r in triggered),
        "mean_tokens": _mean([r["agent_tokens"] for r in triggered]),
        "mean_seconds": _mean([r["agent_seconds"] for r in triggered]),
        "mean_wasted_tokens": _mean(wasted),
    }


def _false_alarms(runs: list[dict]) -> dict:
    """How many runs had each alarm that does not belong to their condition."""
    judged = [r for r in runs if r["sentry"]]
    return {
        "agent_runs": len(runs),
        "agent": dict(Counter(q for r in runs for q in r["agent"]["false_alarms"])),
        "sentry_runs": len(judged),
        "sentry": dict(Counter(rule for r in judged for rule in r["sentry"]["false_alarms"])),
    }


def _connection_errors(run: dict) -> int:
    # Records before T-005 have no count, but then the first one ended the run.
    return run.get("connection_errors", run.get("error_type") in CONNECTION_ERRORS)


def _only_failed(runs: list[dict]) -> list[dict]:
    """The conditions that were tried but never finished, per model and level."""
    attempts = {}
    for r in runs:
        attempts.setdefault((r["model"], r["level"], r["condition"]), []).append(r)
    return [
        {
            "model": model,
            "level": level,
            "condition": condition,
            "attempts": len(tried),
            "error_types": dict(Counter(r["error_type"] for r in tried)),
        }
        for (model, level, condition), tried in attempts.items()
        if all(r["status"] != "ok" for r in tried)
    ]


def _group_summary(runs: list[dict]) -> dict:
    finished = [r for r in runs if r["status"] == "ok"]
    triggered = [r for r in finished if r["triggered"]]
    healthy = [r for r in finished if r["condition"] == "healthy"]
    return {
        "finished": len(finished),
        "errors": len(runs) - len(finished),
        "not_judged": sum(not r["sentry"] for r in finished),
        "asked_again": sum(r["asked_again"] for r in finished),
        # Our own client's 429s, by limit, in all attempts. Records before T-004 have no count.
        "rate_limits": dict(sum((Counter(r.get("rate_limits")) for r in runs), Counter())),
        "connection_errors": sum(_connection_errors(r) for r in runs),
        "only_failed": _only_failed(runs),
        "conditions": {
            name: _condition_summary([r for r in finished if r["condition"] == name])
            for name in CONDITIONS
        },
        "false_alarms_healthy": _false_alarms(healthy),
        "false_alarms_other": _false_alarms([r for r in triggered if r not in healthy]),
    }


def summarise(runs: list[dict]) -> dict:
    """Everything the report prints and the demo page needs."""
    models = sorted({r["model"] for r in runs})
    return {
        "fake": any(r["fake"] for r in runs),
        "note": "Every fault was planted on purpose. Condition names were never sent to Sentry.",
        "improved_added_lines": added_lines(),
        "related_rules": RELATED,
        "questions": {c.id: c.question for c in CONDITIONS.values()},
        "models": {name: _group_summary([r for r in runs if r["model"] == name]) for name in models},
        "overall": _group_summary(runs),
        "runs": [
            {
                key: r[key]
                for key in ("run_id", "model", "level", "condition", "triggered", "crashed")
                + ("trace_id", "conversation_id", "task", "answer", "expected", "answer_correct")
                + ("saved", "agent", "sentry", "agent_tokens", "agent_seconds", "wasted_tokens")
            }
            for r in runs
            if r["status"] == "ok"
        ],
    }


def _cell(count: int, total: int) -> str:
    return f"{count}/{total}" if total else "-"


def _number(value: float | None, digits: int = 0) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _section(title: str, group: dict) -> list[str]:
    lines = [
        f"== {title} ==",
        f"Finished runs: {group['finished']}; ended in an error: {group['errors']}; "
        f"not judged yet: {group['not_judged']}; questions asked twice: {group['asked_again']}",
        f"Rate-limit errors (429) in all attempts: {sum(group['rate_limits'].values())}; "
        f"by limit: {_counts(group['rate_limits'])}",
        f"Connection errors in all attempts: {group['connection_errors']}",
        "Conditions with only failed attempts:" + ("" if group["only_failed"] else " none"),
        *(
            f"  {f['model']}, {f['level']}, {f['condition']}: {f['attempts']} failed "
            f"({_counts(f['error_types'])})"
            for f in group["only_failed"]
        ),
        "",
        f"{'':<18}{'agent':>28}{'standard tracing':>20}{'improved tracing':>20}"
        f"{'not':>11}{'mean':>8}{'mean':>9}",
        f"{'condition':<18}{'yes / no / unsure / invalid':>28}{'raised':>10}{'findable':>10}"
        f"{'raised':>10}{'findable':>10}{'triggered':>11}{'tokens':>8}{'seconds':>9}",
    ]
    for name, c in group["conditions"].items():
        if not c["runs"]:
            continue
        agent = " / ".join(str(n) for n in c["agent"].values()) if c["agent"] else "-"
        cells = "".join(
            f"{_cell(c[level][kind], c[level]['judged']):>10}"
            for level in ("standard", "improved")
            for kind in ("raised", "findable")
        )
        lines.append(
            f"{name:<18}{agent:>28}{cells}{_cell(c['not_triggered'], c['runs']):>11}"
            f"{_number(c['mean_tokens']):>8}{_number(c['mean_seconds'], 1):>9}"
        )
    lines += ["", "Rules that saw the fault (runs):"]
    for name, c in group["conditions"].items():
        for level in ("standard", "improved"):
            if c[level]["rules"]:
                lines.append(f"  {name}, {level}: {_counts(c[level]['rules'])}")
    for label, key in (("healthy", "false_alarms_healthy"), ("other", "false_alarms_other")):
        alarms = group[key]
        lines += [
            f"False alarms on {label} runs:",
            f"  agent, {alarms['agent_runs']} runs: {_counts(alarms['agent'])}",
            f"  Sentry, {alarms['sentry_runs']} judged runs: {_counts(alarms['sentry'])}",
        ]
    wasted = group["conditions"]["bloated_result"]["mean_wasted_tokens"]
    lines += [f"Wasted tokens per bloated_result run (estimate): {_number(wasted)}", ""]
    return lines


def _counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{name} {n}" for name, n in sorted(counts.items())) or "none"


def build_report(summary: dict) -> str:
    lines = ["FAKE RESULTS: scripted model, for testing only", ""] if summary["fake"] else []
    lines += [
        "All faults were planted. The agent column covers both tracing levels.",
        f"Lines added for improved tracing: {summary['improved_added_lines']}",
        "",
    ]
    for name, group in summary["models"].items():
        lines += _section(name, group)
    return "\n".join([*lines, *_section("overall", summary["overall"])]).rstrip()
