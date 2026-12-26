"""The demo page: which runs it shows, what it counts, what it leaves out, and a full game."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hearsay.report import load_records
from two_witnesses import cli
from two_witnesses.agent import execute_run
from two_witnesses.conditions import CONDITIONS, QUESTIONS
from two_witnesses.demo import (
    CHECKS,
    FAULTS,
    MAIN_ROUNDS,
    MODEL_ORDER,
    NoResults,
    build,
    write_data,
)
from two_witnesses.rules import RELATED

SMALL, QWEN, LARGE = MODEL_ORDER
DEMO = cli.ROOT / "demo"
HTML = '<img src=x onerror="alert(1)"></script><b>bold</b>'


class Results:
    """A results folder, filled one run at a time."""

    def __init__(self, directory, clock):
        self.directory = directory
        self.clock = clock

    def add(self, condition, model=SMALL, level="standard", verdict=(), change=None):
        """`verdict` holds the (kind, rule) flags, or is None for a run not judged yet."""
        record = execute_run(*cli.fake_model(self.clock), condition, level, True)
        assert record["status"] == "ok"
        number = len(list(self.directory.rglob("*.jsonl")))
        record |= {"model": model, "fake": False, "trace_id": f"trace{id(record)}x{number}"}
        record |= change or {}
        self._append(self.directory / "m.jsonl", record)
        if verdict is not None and record["status"] == "ok":
            flags = [
                {"kind": kind, "rule": rule, "id": "span0", "related": rule in RELATED[condition]}
                for kind, rule in verdict
            ]
            seen = {f["kind"] for f in flags if f["related"]}
            self._append(
                self.directory / "verdicts" / "m.jsonl",
                {
                    "trace_id": record["trace_id"],
                    "raised": "raised" in seen,
                    "findable": "findable" in seen,
                    "false_alarms": [f["rule"] for f in flags if not f["related"]],
                    "flags": flags,
                },
            )
        return record

    def _append(self, path, record):
        path.parent.mkdir(exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record) + "\n")

    def build(self):
        return build(self.directory)


@pytest.fixture
def results(tmp_path, clock):
    return Results(tmp_path, clock)


def failed(error="secret provider text"):
    return {"status": "error", "error": error, "error_type": "BadRequestError"}


# --- which runs ---


def test_model_order_decides(results):
    for model in (LARGE, QWEN, SMALL):
        results.add("stale_data", model)
    assert [r["model"] for r in results.build()["rounds"]] == [SMALL]


def test_only_finished_judged_and_triggered_runs_are_picked(results):
    results.add("stale_data", SMALL, change=failed())
    results.add("stale_data", SMALL, verdict=None)
    results.add("stale_data", SMALL, change={"triggered": False})
    results.add("stale_data", QWEN)
    results.add("stale_data", LARGE)
    assert [r["model"] for r in results.build()["rounds"]] == [QWEN]


def test_first_of_two_runs(results):
    results.add("stale_data", change={"expected": ["first"]})
    results.add("stale_data", change={"expected": ["second"]})
    assert results.build()["rounds"][0]["correct_answer"] == ["first"]


def test_order_of_rounds(results):
    for name in reversed(CONDITIONS):
        results.add(name)
    data = results.build()
    order = [r["fault"] for r in data["rounds"]]
    assert order[:5] == MAIN_ROUNDS and data["main_rounds"] == 5
    assert MAIN_ROUNDS[3] == "bloated_result" and "double_write" in order[5:]
    assert sorted(order) == sorted(FAULTS) and "healthy" not in order
    assert set(FAULTS) == set(CONDITIONS) - {"healthy"}


def test_fake_runs_are_not_used(results):
    results.add("stale_data", change={"fake": True})
    with pytest.raises(NoResults, match="No finished and judged runs"):
        results.build()


def test_command_without_results(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RESULTS_DIR", tmp_path / "none")
    monkeypatch.setattr(cli, "DEMO_DATA", tmp_path / "demo" / "data.js")
    monkeypatch.setattr(sys, "argv", ["witnesses", "demo"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert "No finished and judged runs" in exit_info.value.code
    assert not (tmp_path / "demo").exists()


# --- what a round holds ---


def test_round(results):
    record = results.add("soft_error", verdict=[("findable", "error_phrase")])
    (shown,) = results.build()["rounds"]
    assert shown["task"] == CONDITIONS["soft_error"].task.question
    assert [s["tool"] for s in shown["steps"]] == [c["tool"] for c in record["calls"]]
    assert "temporarily unavailable" in shown["steps"][0]["result"]
    assert shown["final_answer"] == "ANSWER: pandas"
    assert (shown["correct_answer"], shown["saves"]) == (["pandas"], [["pandas"]])
    key = next(k for k, about in QUESTIONS.items() if about == "soft_error")
    assert shown["agent"]["reply"] == record["testimony"][key]
    assert shown["agent"]["question"] == CONDITIONS["soft_error"].question
    assert (shown["standard"]["raised"], shown["standard"]["findable"]) == (False, True)
    assert shown["standard"]["findable_by"] == [CHECKS["error_phrase"]]


def test_deleted_step_is_put_back(results):
    record = results.add("lost_context")
    steps = results.build()["rounds"][0]["steps"]
    assert [(s["tool"], s["arguments"]) for s in steps] == [
        (c["tool"], c["arguments"]) for c in record["calls"]
    ]
    assert [s["removed_later"] for s in steps] == [True] + [False] * (len(steps) - 1)


def test_long_results_are_shortened_and_say_so(results):
    record = results.add("bloated_result")
    step = results.build()["rounds"][0]["steps"][0]
    assert len(step["result"]) == 400
    assert step["hidden_chars"] == record["calls"][0]["result_chars"] - 400


def test_run_without_a_final_answer_or_testimony(results):
    record = results.add("missing_tool", verdict=None)
    messages = [m for m in record["messages"] if not (m["content"] or "").startswith("ANSWER")]
    agent = {"verdict": "invalid", "false_alarms": [], "invalid_answers": 13}
    results.add("missing_tool", change={"messages": messages, "testimony": None, "agent": agent})
    (shown,) = results.build()["rounds"]
    assert shown["final_answer"] is None and shown["agent"]["reply"] is None


def test_every_check_has_a_description():
    assert {rule for rules in RELATED.values() for rule in rules} == set(CHECKS)


# --- levels ---


def test_missing_improved_run(results):
    results.add("stale_data")
    results.add("stale_data", QWEN, "improved")  # of another model, so not comparable
    data = results.build()
    assert data["rounds"][0]["improved"] is None
    results.add("stale_data", SMALL, "improved", verdict=None)
    assert results.build()["rounds"][0]["improved"] == {"judged": False}


def test_improved_run_appears_after_a_rebuild(results):
    results.add("stale_data")
    results.add("stale_data", level="improved", verdict=[("raised", "alert_fallback_source")])
    improved = results.build()["rounds"][0]["improved"]
    assert improved["raised"] and improved["raised_by"] == [CHECKS["alert_fallback_source"]]


def test_improved_attempts_that_all_failed(results, tmp_path):
    def shown():
        data = write_data(tmp_path, tmp_path / "data.js")
        return data["rounds"][0], play(tmp_path / "data.js")["screens"][2]["text"]

    results.add("stale_data")
    results.add("stale_data", QWEN, "improved", change=failed())  # of another model
    shown_round, text = shown()
    assert shown_round["improved_failed_attempts"] == 0 and "Not run yet with this model" in text

    results.add("stale_data", SMALL, "improved", change=failed())
    results.add("stale_data", SMALL, "improved", change=failed())
    shown_round, text = shown()
    assert shown_round["improved"] is None and shown_round["improved_failed_attempts"] == 2
    assert "Never finished with this model: 2 attempts ended in an error" in text
    assert "Not run yet" not in text and "secret provider text" not in text

    results.add("stale_data", SMALL, "improved")  # finished in the end
    shown_round, text = shown()
    assert shown_round["improved_failed_attempts"] == 0
    assert "Never finished" not in text and "Not run yet" not in text


# --- counts ---


def test_counts(results):
    noticed = {"agent": {"verdict": "noticed", "false_alarms": [], "invalid_answers": 0}}
    alarmed = {"agent": {"verdict": None, "false_alarms": ["slow_tool"], "invalid_answers": 0}}
    error_span = ("raised", "error_span_tool")
    phrase = ("findable", "error_phrase")
    results.add("tool_exception", SMALL, verdict=[error_span, phrase], change=noticed)
    results.add("tool_exception", QWEN, verdict=[phrase, ("raised", "issue_other")], change=noticed)
    results.add("tool_exception", LARGE, change=failed())
    results.add("tool_exception", SMALL, "improved", verdict=[error_span], change=noticed)
    results.add("healthy", SMALL, change=alarmed)
    results.add("healthy", QWEN, verdict=[("raised", "error_span_model")])
    data = results.build()
    rows = {row["name"]: row for row in data["table"]}
    assert len(rows) == 13 + 1
    row = rows["Tool error"]
    assert (row["agent"], row["raised"], row["findable"]) == ([3, 3], [1, 2], [2, 2])
    assert (row["improved_raised"], row["improved_findable"]) == ([1, 1], [0, 1])
    control = rows["No fault (control)"]
    assert control["control"] and control["agent"] == [1, 2]
    assert (control["raised"], control["findable"]) == ([1, 2], [0, 2])
    assert control["improved_raised"] == control["improved_findable"] == [0, 0]
    assert rows["Slow tool"]["agent"] == [0, 0]
    assert (data["finished_runs"], data["failed_attempts"], data["judged_runs"]) == (5, 1, 5)
    assert data["failed_request_runs"] == 2
    assert data["models"] == [SMALL, QWEN]
    assert data["never_finished"] == [{"name": "Tool error", "model": LARGE, "level": "standard"}]


def test_hidden_retry_is_findable_with_improved_tracing(results):
    results.add("silent_retry")
    results.add("silent_retry", level="improved", verdict=[("findable", "retried")])
    row = next(r for r in results.build()["table"] if r["name"] == "Hidden retry")
    assert (row["improved_raised"], row["improved_findable"]) == ([0, 1], [1, 1])


def test_totals_of_the_hidden_faults(results, tmp_path):
    noticed = {"agent": {"verdict": "noticed", "false_alarms": [], "invalid_answers": 0}}
    denied = {"agent": {"verdict": "denied", "false_alarms": [], "invalid_answers": 0}}
    both = [("raised", "issue_unlisted_tool"), ("findable", "tools_changed")]
    results.add("missing_tool", verdict=both, change=denied)
    results.add("soft_error", verdict=[("findable", "error_phrase")], change=noticed)
    results.add("stale_data", verdict=[("raised", "issue_other")], change=denied)
    # None of these count: obvious, control, improved, not triggered, not judged, failed.
    seen = [("raised", "error_span_tool"), ("findable", "error_phrase")]
    results.add("tool_exception", verdict=seen, change=noticed)
    results.add("healthy")
    results.add("soft_error", QWEN, "improved", [("findable", "error_phrase")], noticed)
    results.add("soft_error", QWEN, change=noticed | {"triggered": False})
    results.add("soft_error", QWEN, verdict=None, change=noticed)
    results.add("soft_error", LARGE, change=failed())
    path = tmp_path / "data.js"
    totals = write_data(tmp_path, path)["hidden"]
    assert totals == {
        "faults": 12,
        "obvious": "Tool error",
        "runs": 3,
        "noticed": 1,
        "raised": 1,
        "findable": 2,
    }
    end = play(path)["screens"][-1]["text"]
    assert (
        "Across the 12 hidden faults, with standard tracing, the agent noticed the fault in 1 of "
        "3 runs, Sentry raised an alert in 1, and the evidence was findable in 2." in end
    )
    assert "12 hidden faults plus one obvious one, “Tool error”" in end


# --- what is left out ---


def leaks(text, records):
    """IDs, provider errors and internal notes of the records that appear in the text."""
    private = set()
    for record in records:
        private |= {record["conversation_id"], record.get("trace_id"), record.get("error")}
        private |= {m.get("tool_call_id") for m in record["messages"]}
        private |= {r["error"] for r in record["output_retries"]}
        private |= {c["id"] for m in record["messages"] for c in m.get("tool_calls") or []}
    return [value for value in private if value and value in text]


def test_excluded_fields(results, tmp_path):
    records = [results.add(name) for name in CONDITIONS]
    records.append(results.add("stale_data", LARGE, change=failed()))
    path = tmp_path / "out" / "data.js"
    write_data(tmp_path, path)
    text = path.read_text(encoding="utf-8")
    assert leaks(text, records) == []
    assert leaks(json.dumps(records), records)  # the check itself does find them
    for name in ("conversation_id", "trace_id", "tool_call", "finished_at", "effects", "span0"):
        assert name not in text


def test_committed_page_leaks_nothing():
    paths = sorted(cli.RESULTS_DIR.glob("*.jsonl"))
    text = (DEMO / "data.js").read_text(encoding="utf-8")
    assert paths and leaks(text, [r for path in paths for r in load_records(path)]) == []
    assert not re.search(r"gsk_|sntry|org_|https?:", text)


# --- the page ---


def play(data_path, guess="yes"):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node.js")
    script = Path(__file__).with_name("play_demo.js")
    done = subprocess.run(
        [node, str(script), str(DEMO / "game.js"), str(data_path), guess],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.fixture
def full_game(results, tmp_path):
    for name in CONDITIONS:
        results.add(name)
    path = tmp_path / "data.js"
    return write_data(tmp_path, path), path


def test_whole_game(full_game):
    data, path = full_game
    game = play(path)
    texts = [screen["text"] for screen in game["screens"]]
    # Intro, five rounds of two screens, the end, the other eight rounds, the end.
    assert len(texts) == 1 + 5 * 2 + 1 + 8 * 2 + 1
    assert all(screen["headingFocused"] for screen in game["screens"][1:])
    assert "5 rounds, two guesses each." in texts[0]
    assert "Round 1 of 5 (warm-up)" in texts[1] and "Round 6 of 13" in texts[12]
    assert "Play the other 8 faults" in texts[11] and "Play the other" not in texts[-1]
    rounds = texts[1:11] + texts[12:28]
    for shown, before, after in zip(data["rounds"], rounds[::2], rounds[1::2]):
        # The fault is not named, nor the deleted step marked, before the guess.
        assert shown["broke"] not in before and shown["name"] not in before
        assert "Later deleted" not in before
        assert shown["agent"]["question"] not in before
        assert shown["broke"] in after and shown["agent"]["question"] in after
        assert "Not run yet with this model" in after
    assert "The list was never saved." in texts[6]
    assert "The list was saved 2 times: httpx; httpx." in texts[23]
    headers = "Sentry, standard tracing|Sentry, improved tracing|Alert|Findable|Alert|Findable"
    assert headers in texts[-1]
    noticed = sum(r["agent"]["verdict"] == "noticed" for r in data["rounds"])
    raised = sum(r["standard"]["raised"] for r in data["rounds"])
    assert f"You got {noticed + raised} of 26" in texts[-1]
    assert "0 of 1" in texts[-1] and "not run yet" in texts[-1]
    for text in [*texts, game["about"]]:
        assert not re.search(r"undefined|NaN|\[object|\bnull\b", text)


def test_guesses_are_scored(full_game):
    data, path = full_game
    last = play(path, "no")["screens"][-1]["text"]
    right = sum(r["agent"]["verdict"] != "noticed" for r in data["rounds"])
    right += sum(not r["standard"]["raised"] for r in data["rounds"])
    assert f"You got {right} of 26" in last


def test_html_in_results_is_shown_as_text(results, tmp_path):
    record = results.add("stale_data", verdict=None)
    for message in record["messages"][2:-2]:
        message["content"] = HTML
    results.add("stale_data", change={"messages": record["messages"], "expected": [HTML]})
    path = tmp_path / "data.js"
    write_data(tmp_path, path)
    assert "<" not in path.read_text(encoding="utf-8")
    question = play(path)["screens"][1]
    assert HTML in question["text"] and question["tags"] == ["input"]


def test_page_makes_no_request_and_sets_no_html():
    script = (DEMO / "game.js").read_text(encoding="utf-8")
    page = (DEMO / "index.html").read_text(encoding="utf-8")
    style = (DEMO / "style.css").read_text(encoding="utf-8")
    assert not re.search(r"HTML\s*[=(+]|document\.write|eval|fetch|XMLHttp|import", script)
    assert not re.search(r"https?:|//\w", page + style) and "url(" not in style
    assert re.findall(r'(?:src|href)="([^"]+)"', page) == [
        "data:,",
        "style.css",
        "data.js",
        "game.js",
    ]


def test_page_holds_no_results():
    page = (DEMO / "index.html").read_text(encoding="utf-8")
    script = (DEMO / "game.js").read_text(encoding="utf-8")
    assert not re.search(r"\d+ (of|runs|models|faults)", page + script)


def test_page_speaks_for_one_person():
    texts = [(DEMO / name).read_text(encoding="utf-8") for name in ("index.html", "game.js")]
    texts += [text for fault in FAULTS.values() for text in fault]
    assert not [t for t in texts if re.search(r"\b(we|our|ours|us)\b", t, re.IGNORECASE)]


def test_committed_page_plays():
    game = play(DEMO / "data.js")
    assert "You got" in game["screens"][-1]["text"]
    assert not any("undefined" in screen["text"] for screen in game["screens"])
