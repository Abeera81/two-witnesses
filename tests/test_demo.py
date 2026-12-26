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
    end = play(path)["screens"][-1]
    # The agent; then alerts and evidence, each with standard and with improved tracing.
    assert end["figures"] == ["1 of 3", "1 of 3", "0 of 1", "2 of 3", "1 of 1"]
    assert "12 hidden faults plus one obvious one, “Tool error”" in end["plain"]


def test_end_totals_equal_the_summary():
    summary = json.loads((cli.RESULTS_DIR / "summary.json").read_text(encoding="utf-8"))
    hidden = [r for r in summary["runs"] if r["condition"] not in ("healthy", "tool_exception")]
    levels = [[r for r in hidden if r["level"] == level] for level in ("standard", "improved")]
    noticed = sum(r["agent"]["verdict"] == "noticed" for r in levels[0])
    expected = [f"{noticed} of {len(levels[0])}"] + [
        f"{sum(r['sentry'][key] for r in runs)} of {len(runs)}"
        for key in ("raised", "findable")
        for runs in levels
    ]
    assert expected == ["7 of 35", "1 of 35", "16 of 35", "20 of 35", "35 of 35"]
    assert play(DEMO / "data.js")["screens"][-1]["figures"] == expected


def test_table_dots_match_the_counts():
    data = page_data(DEMO / "data.js")
    rows = play(DEMO / "data.js")["screens"][-1]["table"]
    assert [cells[0]["text"] for cells in rows] == [row["name"] for row in data["table"]]
    for row, (_, agent, *sentry) in zip(data["table"], rows):
        noticed, asked = row["agent"]
        assert agent["text"] == f"{noticed} of {asked}"
        if row["control"]:
            assert not any(cell["dots"] for cell in (agent, *sentry))
            continue
        assert agent["dots"] == ["solid"] * noticed + ["empty"] * (asked - noticed)
        for cell, level in zip(sentry, ("", "improved_")):
            raised, runs = row[level + "raised"]
            findable, _ = row[level + "findable"]
            assert cell["text"] == f"{raised} of {runs} alerts, {findable} in the trace"
            marks = {"solid": raised, "half": findable - raised, "empty": runs - findable}
            assert cell["dots"] == [kind for kind, times in marks.items() for _ in range(times)]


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


def page_data(path):
    """What a data.js file holds."""
    text = path.read_text(encoding="utf-8")
    return json.loads(text[text.index("{") : text.rindex("}") + 1])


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
    texts = [screen["plain"] for screen in game["screens"]]
    # Intro, five rounds of two screens, the end, the other eight rounds, the end.
    assert len(texts) == 1 + 5 * 2 + 1 + 8 * 2 + 1
    assert all(screen["headingFocused"] for screen in game["screens"][1:])
    assert "5 rounds, about a minute" in texts[0]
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
        assert ("Right answer" if shown["answer_correct"] else "Wrong answer") in after
    assert "The list was never saved." in texts[6]
    assert "The list was saved 2 times: httpx; httpx." in texts[23]
    headers = "|What I broke|Agent|Sentry, standard|Sentry, improved|"
    assert headers in game["screens"][-1]["text"]
    noticed = sum(r["agent"]["verdict"] == "noticed" for r in data["rounds"])
    raised = sum(r["standard"]["raised"] for r in data["rounds"])
    assert f"You got {noticed + raised} of 26" in texts[-1]
    assert "0 of 1" in texts[-1] and "not run yet" in texts[-1]
    for text in [*texts, game["about"]]:
        assert not re.search(r"undefined|NaN|\[object|\bnull\b", text)


def test_guesses_are_scored(full_game):
    data, path = full_game
    last = play(path, "no")["screens"][-1]["plain"]
    right = sum(r["agent"]["verdict"] != "noticed" for r in data["rounds"])
    right += sum(not r["standard"]["raised"] for r in data["rounds"])
    assert f"You got {right} of 26" in last


def test_reveal_compares_standard_and_improved_once():
    def state(result):
        if result["raised"]:
            return "It raised an alert"
        return "No alert, but findable in the trace" if result["findable"] else "It showed nothing"

    screens = play(DEMO / "data.js")["screens"]
    reveals = [after["plain"] for before, after in zip(screens, screens[1:]) if "form" in before]
    for round_, text in zip(page_data(DEMO / "data.js")["rounds"], reveals, strict=True):
        assert "you guessed yes for standard tracing." in text
        expected = [state(round_[level]) for level in ("standard", "improved")]
        states = r"It raised an alert|No alert, but findable in the trace|It showed nothing"
        assert re.findall(states, text) == expected
        assert f"Standard tracing{expected[0]}" in text and f"Improved tracing{expected[1]}" in text


def test_both_guesses_are_needed(full_game):
    _, path = full_game
    forms = [screen["form"] for screen in play(path)["screens"] if "form" in screen]
    assert len(forms) == 13
    for form in forms:
        assert form == [
            {"disabled": True, "status": "Answer both questions first."},
            {"disabled": True, "status": "One more answer to go."},
            {"disabled": False, "status": "Ready."},
        ]


PACKAGE = {"name": "a", "license": "MIT", "requires_python": ">=3.9", "dependencies": ["b", "c"]}
RELEASES = {"name": "a", "releases": ["1.10 2024-02-01", "1.9 2023-01-01"]}


def shown_steps(full_game, *calls):
    """The steps of a round with these (tool, arguments, result) calls, before the guess."""
    data, path = full_game
    data["rounds"][0]["steps"] = [
        {"said": None, "tool": tool, "arguments": arguments, "result": result}
        | {"hidden_chars": 7 if result.endswith("…") else 0, "removed_later": False}
        for tool, arguments, result in calls
    ]
    path.write_text(f"window.WITNESSES = {json.dumps(data)};", encoding="utf-8")
    return play(path)["screens"][1]["steps"]


@pytest.mark.parametrize(
    ("result", "kind", "shown"),
    [
        (PACKAGE, "values", "LicenseMITPython>=3.9Dependencies2 (b, c)"),
        (PACKAGE | {"dependencies": []}, "values", "LicenseMITPython>=3.9Dependenciesnone"),
        (RELEASES, "values", "Releases1.10 2024-02-01 (newest)1.9 2023-01-01"),
        (RELEASES | {"releases": []}, "values", "Releasesnone"),
        ({"error": "it broke"}, "message", "Error: it broke"),
        ({"message": "come back later"}, "message", "Message: come back later"),
        ({"status": "saved", "count": 1}, "message", "Reply: saved, 1 package"),
    ],
)
def test_known_results_are_readable(full_game, result, kind, shown):
    raw = json.dumps(result)
    (step,) = shown_steps(full_game, ("get_package", '{"name": "a"}', raw))
    assert (step["kind"], step["shown"]) == (kind, shown)
    assert step["newest"] == (["1.10 2024-02-01 (newest)"] if "1.10" in raw else [])
    assert step["raw"] == ['get_package {"name": "a"}', raw]


def test_other_results_are_shown_as_they_are(full_game):
    results = [
        '{"name": "a", "license": "MI…',  # cut off
        "plain words",
        "null",
        "7",
        "[]",
        '{"constructor": 1}',
        json.dumps(PACKAGE | {"note": "one key more"}),
        json.dumps(PACKAGE | {"license": None}),
        json.dumps(PACKAGE | {"dependencies": [1]}),
        json.dumps(RELEASES | {"releases": ["1.10"]}),
        json.dumps({"error": {"code": 1}}),
        json.dumps({"status": "lost", "count": 1}),
    ]
    steps = shown_steps(full_game, *(("get_package", "{}", result) for result in results))
    for result, step in zip(results, steps, strict=True):
        note = " … 7 more characters, left out on this page only" if result.endswith("…") else ""
        assert (step["kind"], step["shown"]) == ("raw", result + note)
        assert step["raw"] == ["get_package {}", result + note]


def test_steps_in_plain_words(full_game):
    saved = '{"status": "saved", "count": 1}'
    steps = shown_steps(
        full_game,
        ("get_package", '{"name": "a"}', "x"),
        ("list_releases", '{"name": "a"}', "x"),
        ("save_shortlist", '{"names": ["a", "b"]}', saved),
        ("save_shortlist", '{"names": []}', saved),
        ("save_shortlist", '{"names": ["a"]}', '{"error": "no such tool"}'),
        ("other_tool", '{"name": "a"}', "x"),
        ("get_package", "not JSON", "x"),
    )
    assert [step["action"] for step in steps] == [
        "Looked up a",
        "Listed releases of a",
        "Saved: a, b",
        "Saved: an empty list",
        "Tried to save: a",
        "Called other_tool",
        "Called get_package",
    ]


def test_every_committed_step_keeps_its_raw_result():
    screens = play(DEMO / "data.js")["screens"]
    shown = [screen["steps"] for screen in screens if "form" in screen]
    rounds = page_data(DEMO / "data.js")["rounds"]
    for round_, steps in zip(rounds, shown, strict=True):
        for step, seen in zip(round_["steps"], steps, strict=True):
            call, result = seen["raw"]
            assert call == f"{step['tool']} {step['arguments']}"
            assert result.startswith(step["result"])
            assert (str(step["hidden_chars"]) in result) or not step["hidden_chars"]
            assert (seen["kind"] == "raw") == bool(step["hidden_chars"])


def test_html_in_results_is_shown_as_text(results, tmp_path):
    record = results.add("stale_data", verdict=None)
    for message in record["messages"][2:-2]:
        message["content"] = HTML
    results.add("stale_data", change={"messages": record["messages"], "expected": [HTML]})
    path = tmp_path / "data.js"
    write_data(tmp_path, path)
    assert "<" not in path.read_text(encoding="utf-8")
    question = play(path)["screens"][1]
    assert HTML in question["text"] and not {"img", "b", "script"} & set(question["tags"])


def test_page_makes_no_request_and_sets_no_html():
    script = (DEMO / "game.js").read_text(encoding="utf-8")
    page = (DEMO / "index.html").read_text(encoding="utf-8")
    style = (DEMO / "style.css").read_text(encoding="utf-8")
    assert not re.search(r"HTML\s*[=(+]|document\.write|eval|fetch|XMLHttp|import", script)
    assert not re.search(r"https?:|//\w", page + style) and "url(" not in style
    # A link, followed only by a click, and the name of the SVG namespace, which is not loaded.
    assert re.findall(r'\w+:?//\w[^"]*', script) == [
        "https://github.com/Abeera81/two-witnesses",
        "http://www.w3.org/2000/svg",
    ]
    assert re.findall(r'(?:src|href)="([^"]+)"', page) == [
        "data:,",
        "style.css",
        "data.js",
        "game.js",
    ]


def contrast(one, other):
    """The WCAG contrast ratio of two #rrggbb colours."""

    def luminance(colour):
        parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    dark, light = sorted((luminance(one), luminance(other)))
    return (light + 0.05) / (dark + 0.05)


def test_contrast_in_both_modes():
    style = (DEMO / "style.css").read_text(encoding="utf-8")
    blocks = re.findall(r":root \{(.*?)\}", style, re.DOTALL)
    light, dark = (dict(re.findall(r"--([\w-]+): (#\w{6});", block)) for block in blocks)
    for colours in (light, light | dark):
        text = [(name, back) for name in ("text", "muted", "accent") for back in ("ground", "panel")]
        text += [("right", "panel"), ("wrong", "panel"), ("on-accent", "accent")]
        text += [("band-text", "band"), ("band-muted", "band")]
        marks = [("ring", "ground"), ("ring", "panel")]
        for pairs, least in ((text, 4.5), (marks, 3)):
            for front, back in pairs:
                assert contrast(colours[front], colours[back]) >= least, (front, back)


def test_styles_and_page_fit_together():
    style = re.sub(r"/\*.*?\*/", "", (DEMO / "style.css").read_text(encoding="utf-8"), flags=re.S)
    page = "".join((DEMO / n).read_text(encoding="utf-8") for n in ("index.html", "game.js"))
    assert style.count("{") == style.count("}")
    styled = set(re.findall(r"\.([a-z][\w-]*)", re.sub(r"\{[^{}]*\}", "{}", style)))
    assert [name for name in styled if not re.search(rf"\b{name}\b", page)] == []
    used = " ".join(re.findall(r'class(?:: |=)"([^"]+)"', page)).split()
    assert set(used) - styled == set()
    assert set(re.findall(r"var\((--[\w-]+)", style)) <= set(re.findall(r"(--[\w-]+):", style))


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
