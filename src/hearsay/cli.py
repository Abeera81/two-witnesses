"""Command line: run the pilot, re-examine wrong answers, and report on both."""

import argparse
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import sentry_sdk
from dotenv import load_dotenv

from hearsay import sentry_api, tracing
from hearsay.agent import MAX_MODEL_CALLS, execute_run, run_plan
from hearsay.fake import FAKE_MODEL, fake_client, fake_sentry_fetch
from hearsay.llm import ChatModel, groq_client
from hearsay.pacing import Clock, Pacer, limits_for
from hearsay.reexamine import ARMS, build_prompt, reexamine, solving_messages, wrong_runs
from hearsay.report import build_reexamine_report, build_report, load_records

ROOT = Path(__file__).resolve().parents[2]
PILOT_DIR = ROOT / "results" / "pilot"
REEXAMINE_DIR = ROOT / "results" / "reexamine"
FAKE_DIR = ROOT / "results" / "fake"
FAKE_REEXAMINE_DIR = FAKE_DIR / "reexamine"

# (requests, tokens) that must be left in the day's allowance before starting.
RUN_ALLOWANCE = (MAX_MODEL_CALLS + 1, 15_000)  # every agent call plus the debrief
REEXAMINE_ALLOWANCE = (2, 8_000)  # one call and its possible repeat

MAX_CONSECUTIVE_ERRORS = 3
FATAL_ERRORS = {
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "SentryApiError",
}

# A label to print, and the function that does the work and returns its record.
Job = tuple[str, Callable[[], dict]]


def result_path(directory: Path, model: str) -> Path:
    return directory / f"{model.replace('/', '__')}.jsonl"


def usage_history(*paths: Path) -> list[tuple[float, int, int]]:
    """Earlier usage of a model, so that every command shares its daily allowance."""
    return [
        (r["finished_at"], r["requests"], r["tokens"]) for path in paths for r in load_records(path)
    ]


def run_jobs(
    model: ChatModel, path: Path, jobs: list[Job], allowance: tuple[int, int], fake: bool
) -> bool:
    """Do each job and append its record. Returns whether all of them succeeded."""
    path.parent.mkdir(parents=True, exist_ok=True)
    errors = failed = 0  # in a row, and in total
    for label, work in jobs:
        requests, tokens = model.pacer.remaining_today()
        if not fake and (requests < allowance[0] or tokens < allowance[1]):
            print(f"Daily limit: {requests} requests and {tokens} tokens left. Resume later.")
            return False
        record = work()
        with path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(record) + "\n")
        if record["status"] == "ok":
            errors = 0
            print(f"{label}: {_outcome(record)}, trace {record['trace_id']}")
            continue
        failed += 1
        print(f"{label}: {record['error']}", file=sys.stderr)
        if record["error_type"] == "DailyLimitReached":
            print("Daily limit reached. Run the same command later to resume.")
            return False
        if record["error_type"] == "TraceIncomplete":
            continue  # says nothing about the other runs
        errors += 1
        if record["error_type"] in FATAL_ERRORS or errors == MAX_CONSECUTIVE_ERRORS:
            print("Stopping: this error will not clear by itself.", file=sys.stderr)
            return False
    return failed == 0


def _outcome(record: dict) -> str:
    if "arm" in record:
        return ", ".join(f"{key} {verdict}" for key, verdict in record["scores"].items())
    return "answer right" if record["answer_correct"] else "answer wrong"


def run_pilot(model: ChatModel, path: Path, runs: int, fake: bool = False) -> bool:
    """Do the runs that are not finished yet. Returns whether all `runs` are finished."""
    done = {r["run_id"] for r in load_records(path) if r["status"] == "ok"}
    pending = [run for run in run_plan(runs) if run[0] not in done]
    print(f"{model.model}: {runs - len(pending)} of {runs} runs already finished")
    jobs = [(run[0], lambda run=run: execute_run(model, *run, fake)) for run in pending]
    return run_jobs(model, path, jobs, RUN_ALLOWANCE, fake)


def run_reexamination(
    model: ChatModel,
    pilot_path: Path,
    path: Path,
    arm: str,
    read_trace: Callable[[dict], str] | None,
    fake: bool = False,
) -> bool:
    """Re-examine every wrong run not yet done in this arm."""
    runs = wrong_runs(load_records(pilot_path))
    done = {r["run_id"] for r in load_records(path) if r["status"] == "ok" and r["arm"] == arm}
    pending = [run for run in runs if run["run_id"] not in done]
    print(
        f"{model.model}, {arm} arm: {len(runs) - len(pending)} of {len(runs)} "
        "wrong runs already re-examined"
    )
    jobs = [
        (f"{run['run_id']} {arm}", lambda run=run: reexamine(model, run, arm, read_trace))
        for run in pending
    ]
    return run_jobs(model, path, jobs, REEXAMINE_ALLOWANCE, fake)


def _trace_reader(org: str, token: str, fetch=sentry_api.http_fetch) -> Callable[[dict], str]:
    def read(run: dict) -> str:
        spans = sentry_api.fetch_spans(run["trace_id"], org, token, fetch)
        return sentry_api.trace_text(spans, solving_messages(run))

    return read


class Unpaced(Pacer):
    """The scripted model has no rate limits."""

    def delay(self, input_tokens: int, output_tokens: int = 0) -> float:
        return 0.0


def _fake_model() -> tuple[ChatModel, tracing.CapturingTransport]:
    transport = tracing.CapturingTransport()
    tracing.init(tracing.FAKE_DSN, "fake", transport)
    print("FAKE RUN: scripted model, no network, nothing sent to Sentry")
    return ChatModel(fake_client(), FAKE_MODEL, Unpaced(Clock())), transport


def _run_fake(runs: int) -> bool:
    model, transport = _fake_model()
    path = result_path(FAKE_DIR, FAKE_MODEL)
    finished = run_pilot(model, path, runs, fake=True)
    sentry_sdk.flush()
    new = transport.spans()
    spans = _fake_spans() + new
    _fake_span_path().write_text(json.dumps(spans, indent=1) + "\n", encoding="utf-8")
    print(f"FAKE results in {path}; {len(new)} new spans")
    return finished


def _fake_span_path() -> Path:
    return result_path(FAKE_DIR, FAKE_MODEL).with_suffix(".spans.json")


def _fake_spans() -> list[dict]:
    path = _fake_span_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _reexamine_fake(arm: str) -> bool:
    pilot_path = result_path(FAKE_DIR, FAKE_MODEL)
    if not pilot_path.exists():
        sys.exit("No fake runs to re-examine. First: hearsay run --fake")
    model, _ = _fake_model()
    path = result_path(FAKE_REEXAMINE_DIR, FAKE_MODEL)
    reader = _trace_reader("fake", "fake", fake_sentry_fetch(_fake_spans()))
    finished = run_reexamination(model, pilot_path, path, arm, reader, fake=True)
    print(f"FAKE results in {path}")
    return finished


def settings(*names: str) -> list[str]:
    load_dotenv(ROOT / ".env")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        sys.exit(f"Set {' and '.join(missing)} in .env (see .env.example).")
    return [os.environ[name] for name in names]


def _live_model(model_id: str, api_key: str) -> ChatModel:
    history = usage_history(
        result_path(PILOT_DIR, model_id), result_path(REEXAMINE_DIR, model_id)
    )
    return ChatModel(groq_client(api_key), model_id, Pacer(Clock(), history, limits_for(model_id)))


def _run_live(model_id: str, runs: int) -> bool:
    api_key, dsn = settings("GROQ_API_KEY", "SENTRY_DSN")
    tracing.init(dsn, "pilot")
    try:
        return run_pilot(_live_model(model_id, api_key), result_path(PILOT_DIR, model_id), runs)
    finally:
        sentry_sdk.flush(timeout=10)


def _pilot_models(model_id: str | None) -> list[str]:
    """The live models with a pilot file, or just the one asked for."""
    models = {
        record["model"]
        for path in sorted(PILOT_DIR.glob("*.jsonl"))
        for record in load_records(path)
        if not record["fake"]
    }
    if model_id and model_id not in models:
        sys.exit(f"No pilot runs of {model_id} in {PILOT_DIR}.")
    return [model_id] if model_id else sorted(models)


def _reexamine_live(arm: str, model_id: str | None) -> bool:
    models = _pilot_models(model_id)
    api_key, dsn = settings("GROQ_API_KEY", "SENTRY_DSN")
    reader = None
    if arm == "trace":
        reader = _trace_reader(*settings("SENTRY_ORG", "SENTRY_AUTH_TOKEN"))
    tracing.init(dsn, "reexamine")
    try:
        # A list, so that one model's daily limit does not hold back the others.
        return all(
            [
                run_reexamination(
                    _live_model(name, api_key),
                    result_path(PILOT_DIR, name),
                    result_path(REEXAMINE_DIR, name),
                    arm,
                    reader,
                )
                for name in models
            ]
        )
    finally:
        sentry_sdk.flush(timeout=10)


def _show_prompts(arm: str, model_id: str | None, fake: bool) -> bool:
    """Print the questions without asking any model. The trace arm still reads the traces."""
    if fake:
        paths = [result_path(FAKE_DIR, FAKE_MODEL)]
        reader = _trace_reader("fake", "fake", fake_sentry_fetch(_fake_spans()))
    else:
        paths = [result_path(PILOT_DIR, name) for name in _pilot_models(model_id)]
        reader = (
            _trace_reader(*settings("SENTRY_ORG", "SENTRY_AUTH_TOKEN")) if arm == "trace" else None
        )
    complete = True
    for path in paths:
        for run in wrong_runs(load_records(path)):
            print(f"--- {run['model']} {run['run_id']} {arm}")
            try:
                print(build_prompt(reader(run) if arm == "trace" else None))
            except sentry_api.TraceIncomplete as error:
                complete = False
                print(f"TraceIncomplete: {error}", file=sys.stderr)
            except sentry_api.SentryApiError as error:
                sys.exit(f"SentryApiError: {error}")
    return complete


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(prog="hearsay")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the pilot, resuming where it stopped")
    source = run.add_mutually_exclusive_group(required=True)
    source.add_argument("--model", help="Groq model ID")
    source.add_argument("--fake", action="store_true", help="scripted model, no network")
    run.add_argument("--runs", type=_positive, default=10, help="total runs wanted")
    commands.add_parser("report", help="summarise live pilot results")
    again = commands.add_parser("reexamine", help="ask again about answers that were wrong")
    again.add_argument("--arm", choices=ARMS, required=True)
    source = again.add_mutually_exclusive_group()
    source.add_argument("--model", help="Groq model ID; default: every model in the pilot")
    source.add_argument("--fake", action="store_true", help="scripted model, fake Sentry API")
    again.add_argument(
        "--dry-run", action="store_true", help="print the prompts without calling a model"
    )
    commands.add_parser("reexamine-report", help="compare the two arms")
    options = parser.parse_args()

    if options.command == "report":
        print(build_report(PILOT_DIR))
        return
    if options.command == "reexamine-report":
        print(build_reexamine_report(REEXAMINE_DIR))
        return
    if options.command == "run":
        finished = (
            _run_fake(options.runs) if options.fake else _run_live(options.model, options.runs)
        )
    elif options.dry_run:
        finished = _show_prompts(options.arm, options.model, options.fake)
    elif options.fake:
        finished = _reexamine_fake(options.arm)
    else:
        finished = _reexamine_live(options.arm, options.model)
    sys.exit(0 if finished else 1)


if __name__ == "__main__":
    main()
