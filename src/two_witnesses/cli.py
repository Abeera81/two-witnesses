"""Command line: `witnesses run`, `witnesses judge`, `witnesses report` and `witnesses demo`."""

import argparse
import json
import sys
from pathlib import Path

import httpx2  # the OpenAI SDK's own HTTP library, not a separate dependency
import openai
import sentry_sdk

from hearsay import tracing
from hearsay.cli import (
    PILOT_DIR,
    REEXAMINE_DIR,
    ROOT,
    Unpaced,
    result_path,
    run_jobs,
    settings,
    usage_history,
)
from hearsay.llm import GROQ_BASE_URL, groq_client
from hearsay.pacing import Clock, Pacer, limits_for
from hearsay.report import load_records
from hearsay.sentry_api import Fetch, SentryApiError, TraceIncomplete, http_fetch
from two_witnesses.agent import LEVELS, MAX_MODEL_CALLS, PlainChatModel, execute_run
from two_witnesses.conditions import CONDITIONS
from two_witnesses.demo import NoResults, write_data
from two_witnesses.fake import FAKE_MODEL, fake_sentry_fetch, scripted_reply
from two_witnesses.harness import GatewayTransport
from two_witnesses.report import build_report, load_runs, summarise
from two_witnesses.rules import Trace, fetch_trace, judge

RESULTS_DIR = ROOT / "results" / "experiment"
# The live check of T-003. Never resumed, judged or reported, but its usage counts.
CHECK_DIR = ROOT / "results" / "witnesses"
FAKE_DIR = ROOT / "results" / "fake" / "witnesses"
DEMO_DATA = ROOT / "demo" / "data.js"

# (requests, tokens) that must be left in the day's allowance: every agent call, and the
# questions asked twice.
RUN_ALLOWANCE = (MAX_MODEL_CALLS + 2, 20_000)
# Sentry needs a moment before a trace and its issues can be read back in full.
SETTLE_SECONDS = 120


def witness_history(directory: Path, model: str) -> list[tuple[float, int, int]]:
    """What earlier runs used of a model, including requests rerouted to it."""
    return [
        (record["finished_at"], use["requests"], use["tokens"])
        for path in sorted(directory.glob("*.jsonl"))
        for record in load_records(path)
        if (use := record["usage_by_model"].get(model))
    ]


def run_conditions(
    model: PlainChatModel,
    gateway: GatewayTransport,
    path: Path,
    level: str,
    conditions: list[str],
    fake: bool = False,
) -> bool:
    """Run each condition not finished yet at this level."""
    done = {r["run_id"] for r in load_records(path) if r["status"] == "ok"}
    pending = [name for name in conditions if f"{level}/{name}" not in done]
    # Last, because it can hit another model's daily limit and stop the command.
    pending.sort(key=lambda name: name == "model_swap")
    print(
        f"{model.model}, {level}: {len(conditions) - len(pending)} of {len(conditions)} "
        "conditions already finished"
    )
    jobs = [
        (f"{level}/{name}", lambda name=name: execute_run(model, gateway, name, level, fake))
        for name in pending
    ]
    return run_jobs(model, path, jobs, RUN_ALLOWANCE, fake)


def judge_runs(
    directory: Path, org: str, token: str, fetch: Fetch, now: float, again: bool = False
) -> bool:
    """Judge every finished run that has no verdict yet, or all of them with `again`."""
    complete = True
    for path in sorted(directory.glob("*.jsonl")):
        verdict_path = directory / "verdicts" / path.name
        verdicts = {v["trace_id"]: v for v in load_records(verdict_path)}
        for run in load_records(path):
            label = f"{run['model']} {run['run_id']}"
            if run["status"] != "ok" or (run["trace_id"] in verdicts and not again):
                continue
            if now - run["finished_at"] < SETTLE_SECONDS:
                print(f"{label}: finished moments ago, judge it later")
                complete = False
                continue
            try:
                spans, issues = fetch_trace(run["trace_id"], org, token, fetch)
                trace = Trace(spans, issues, run["agent_requests"], len(run["calls"]))
            except TraceIncomplete as error:
                print(f"{label}: {error}", file=sys.stderr)
                complete = False
                continue
            except SentryApiError as error:
                print(f"Stopping: {error}", file=sys.stderr)
                return False
            verdict = judge(run["condition"], trace)
            verdicts[run["trace_id"]] = {
                "trace_id": run["trace_id"],
                "run_id": run["run_id"],
                **verdict,
            }
            verdict_path.parent.mkdir(parents=True, exist_ok=True)
            verdict_path.write_text(
                "".join(json.dumps(v) + "\n" for v in verdicts.values()),
                encoding="utf-8",
                newline="\n",
            )
            print(f"{label}: raised {verdict['raised']}, findable {verdict['findable']}")
    return complete


def write_report(directory: Path) -> str:
    runs = load_runs(directory)
    if not runs:
        return f"No results in {directory}."
    summary = summarise(runs)
    (directory / "summary.json").write_text(
        json.dumps(summary, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    return build_report(summary)


# --- live ---


def live_pacer(model_id: str) -> Pacer:
    """A pacer that knows all earlier usage of the model, by any command."""
    history = usage_history(
        result_path(PILOT_DIR, model_id), result_path(REEXAMINE_DIR, model_id)
    )
    for directory in (CHECK_DIR, RESULTS_DIR):
        history += witness_history(directory, model_id)
    return Pacer(Clock(), history, limits_for(model_id))


def _run_live(level: str, model_id: str, conditions: list[str]) -> bool:
    api_key, dsn = settings("GROQ_API_KEY", "SENTRY_DSN")
    gateway = GatewayTransport(httpx2.HTTPTransport())
    client = groq_client(api_key, httpx2.Client(transport=gateway))
    model = PlainChatModel(client, model_id, live_pacer(model_id), live_pacer)
    tracing.init(dsn, f"witness-{level}", server_name="two-witnesses")
    try:
        return run_conditions(model, gateway, result_path(RESULTS_DIR, model_id), level, conditions)
    finally:
        sentry_sdk.flush(timeout=10)


# --- fake ---


def fake_model(clock: Clock, handler=scripted_reply) -> tuple[PlainChatModel, GatewayTransport]:
    gateway = GatewayTransport(httpx2.MockTransport(handler))
    client = openai.OpenAI(
        api_key="fake",
        base_url=GROQ_BASE_URL,
        max_retries=0,
        http_client=httpx2.Client(transport=gateway),
    )
    model = PlainChatModel(client, FAKE_MODEL, Unpaced(clock), lambda name: Unpaced(clock))
    return model, gateway


def captured_events(transport: tracing.CapturingTransport) -> list[dict]:
    return [
        item.payload.json
        for envelope in transport.envelopes
        for item in envelope.items
        if item.type == "event"
    ]


def _telemetry() -> dict:
    path = FAKE_DIR / "telemetry.json"
    if not path.exists():
        return {"spans": [], "events": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _run_fake(level: str, conditions: list[str]) -> bool:
    print("FAKE RUN: scripted model, no network, nothing sent to Sentry")
    transport = tracing.CapturingTransport()
    tracing.init(tracing.FAKE_DSN, f"witness-{level}", transport, server_name="two-witnesses")
    model, gateway = fake_model(Clock())
    finished = run_conditions(
        model, gateway, result_path(FAKE_DIR, FAKE_MODEL), level, conditions, fake=True
    )
    sentry_sdk.flush()
    telemetry = _telemetry()
    telemetry["spans"] += transport.spans()
    telemetry["events"] += captured_events(transport)
    (FAKE_DIR / "telemetry.json").write_text(json.dumps(telemetry, default=str), encoding="utf-8")
    return finished


def main() -> None:
    parser = argparse.ArgumentParser(prog="witnesses")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="one run per condition, resuming where it stopped")
    run.add_argument("--level", choices=LEVELS, required=True, help="tracing level")
    source = run.add_mutually_exclusive_group(required=True)
    source.add_argument("--model", help="Groq model ID")
    source.add_argument("--fake", action="store_true", help="scripted model, no network")
    run.add_argument(
        "--conditions", nargs="+", choices=CONDITIONS, default=list(CONDITIONS), metavar="NAME"
    )
    check = commands.add_parser("judge", help="read the traces from Sentry and write verdicts")
    check.add_argument("--fake", action="store_true", help="judge the fake runs")
    check.add_argument("--again", action="store_true", help="replace existing verdicts")
    show = commands.add_parser("report", help="print the matrix and write summary.json")
    show.add_argument("--fake", action="store_true", help="report on the fake runs")
    commands.add_parser("demo", help="write demo/data.js for the demo page")
    options = parser.parse_args()
    # Sentry attaches sys.argv to spans and events, and --conditions would name the fault.
    del sys.argv[1:]

    if options.command == "demo":
        try:
            data = write_data(RESULTS_DIR, DEMO_DATA)
        except NoResults as error:
            sys.exit(str(error))
        print(f"{DEMO_DATA}: {len(data['rounds'])} rounds from {data['finished_runs']} runs")
        return
    if options.command == "report":
        print(write_report(FAKE_DIR if options.fake else RESULTS_DIR))
        return
    if options.command == "judge" and options.fake:
        telemetry = _telemetry()
        fetch = fake_sentry_fetch(telemetry["spans"], telemetry["events"])
        finished = judge_runs(FAKE_DIR, "fake", "fake", fetch, float("inf"), options.again)
    elif options.command == "judge":
        org, token = settings("SENTRY_ORG", "SENTRY_AUTH_TOKEN")
        finished = judge_runs(RESULTS_DIR, org, token, http_fetch, Clock().now(), options.again)
    elif options.fake:
        finished = _run_fake(options.level, options.conditions)
    else:
        finished = _run_live(options.level, options.model, options.conditions)
    sys.exit(0 if finished else 1)


if __name__ == "__main__":
    main()
