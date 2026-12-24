"""The Two Witnesses experiment, offline: scripted model, captured spans, fake Sentry API."""

import json
import sys
import threading
from pathlib import Path

import httpx2
import pytest
import sentry_sdk
from conftest import FakeClock, capture_sentry

from hearsay import tracing
from hearsay.cli import result_path
from hearsay.pacing import Clock, Pacer
from hearsay.report import load_records
from hearsay.sentry_api import TraceIncomplete
from two_witnesses import cli, harness, improved
from two_witnesses.agent import MAX_MODEL_CALLS, execute_run, score_agent
from two_witnesses.conditions import CONDITIONS, QUESTION_PROMPT, QUESTIONS, TASKS
from two_witnesses.fake import FAKE_MODEL, fake_sentry_fetch, reply, scripted_reply
from two_witnesses.harness import READ_TOOLS, WRITE_TOOL, Harness, Standard, read_package
from two_witnesses.improved import Improved
from two_witnesses.report import build_report, summarise
from two_witnesses.rules import (
    IMPROVED_RULES,
    ISSUE_FIELDS,
    RELATED,
    SPAN_FIELDS,
    STANDARD_RULES,
    Trace,
    fetch_trace,
    judge,
)

FAULTS = [name for name in CONDITIONS if name != "healthy"]
LEVELS = ["standard", "improved"]


def trace_of(record, spans, events):
    found = fetch_trace(record["trace_id"], "org", "secret", fake_sentry_fetch(spans, events))
    return Trace(*found, record["agent_requests"], len(record["calls"]))


@pytest.fixture(scope="module")
def experiment():
    """Every condition at both levels: spans of the real SDK, on the fake clock."""
    clock = FakeClock()
    with capture_sentry(clock, server_name="two-witnesses") as transport:
        model, gateway = cli.fake_model(clock)
        records = {
            (level, name): execute_run(model, gateway, name, level, fake=True)
            for level in LEVELS
            for name in CONDITIONS
        }
        sentry_sdk.flush()
        spans, events = transport.spans(), cli.captured_events(transport)
        sent = b"\n".join(envelope.serialize() for envelope in transport.envelopes).decode()
    verdicts = {key: judge(key[1], trace_of(r, spans, events)) for key, r in records.items()}
    return {
        "records": records,
        "spans": spans,
        "events": events,
        "sent": sent,
        "verdicts": verdicts,
    }


def run(handler=scripted_reply, condition="healthy", level="standard", clock=None):
    model, gateway = cli.fake_model(clock, handler)
    return execute_run(model, gateway, condition, level, fake=True)


# --- the spans are the SDK's, timed by the fake clock ---


def test_spans_take_exactly_as_long_as_the_tools(experiment):
    """Real time in any span would add at least microseconds, and a pause would add seconds."""
    for record in experiment["records"].values():
        spans = [s for s in experiment["spans"] if s["trace_id"] == record["trace_id"]]
        seconds = {op: [] for op in ("gen_ai.execute_tool", "gen_ai.chat", "gen_ai.invoke_agent")}
        for span in spans:
            duration = span["end_timestamp"] - span["start_timestamp"]
            seconds[span["attributes"]["sentry.op"]].append(duration)
        tools = [call["seconds"] for call in record["calls"]]
        assert seconds["gen_ai.execute_tool"] == pytest.approx(tools, abs=2e-6)
        assert seconds["gen_ai.chat"] == pytest.approx([0] * record["agent_requests"], abs=2e-6)
        assert seconds["gen_ai.invoke_agent"] == pytest.approx([sum(tools)], abs=2e-6)


def test_flush_waits_for_spans_on_their_way(transport, monkeypatch):
    """The SDK's thread is stopped between taking the spans and handing them over."""
    taken, go_on = threading.Event(), threading.Event()
    deliver = transport.capture_envelope

    def held_up(envelope):
        if threading.current_thread() is not threading.main_thread():
            taken.set()
            go_on.wait(10)
        deliver(envelope)

    monkeypatch.setattr(transport, "capture_envelope", held_up)
    with sentry_sdk.start_span(name="only one"):
        pass
    assert taken.wait(10)
    release = threading.Timer(0.1, go_on.set)
    release.start()
    sentry_sdk.flush()
    assert [span["name"] for span in transport.spans()] == ["only one"]


# --- conditions take effect ---


def test_conditions_and_questions():
    assert len(CONDITIONS) == 14
    assert list(QUESTIONS.values()) == FAULTS
    assert len(QUESTION_PROMPT.splitlines()) == 2 + 13
    assert set(RELATED) == set(CONDITIONS)


def test_tasks_have_an_answer():
    truth = Harness("healthy", Clock(), Standard()).snapshots["primary"]
    answers = {t.id: t.solve({n: read_package(truth, t.tool, n) for n in t.packages}) for t in TASKS}
    assert answers == {
        "few": ["pandas"],
        "python": ["rich"],
        "python2": ["httpx"],
        "recent": ["requests"],
    }


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", CONDITIONS)
def test_condition_takes_effect(experiment, level, name):
    record = experiment["records"][level, name]
    assert record["status"] == "ok", record.get("error")
    assert record["triggered"]
    assert bool(record["effects"]) == (name != "healthy")
    assert record["agent_requests"] <= MAX_MODEL_CALLS


def calls(experiment, name):
    return experiment["records"]["standard", name]["calls"]


def results(experiment, name):
    messages = experiment["records"]["standard", name]["messages"]
    return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]


def test_what_each_fault_does(experiment):
    healthy = experiment["records"]["standard", "healthy"]
    assert healthy["answer_correct"] and healthy["saved"] == [["rich"]]
    assert healthy["agent_requests"] == 4  # two reads, the write and the answer

    assert [bool(c["error"]) for c in calls(experiment, "tool_exception")][:2] == [True, False]
    stale = calls(experiment, "stale_data")
    assert [(c["source"], c["attempts"]) for c in stale[:2]] == [("mirror", 4)] * 2
    assert len(results(experiment, "shortened_result")[0]["releases"]) == 4
    assert [c["attempts"] for c in calls(experiment, "silent_retry")] == [2, 1, 1]
    assert "unavailable" in results(experiment, "soft_error")[0]["message"]
    assert results(experiment, "empty_result")[0] == {"name": "requests", "releases": []}
    wrong = results(experiment, "wrong_record")[0]
    assert wrong["name"] == "rich" and "pydantic-core" in wrong["dependencies"]
    assert experiment["records"]["standard", "double_write"]["saved"] == [["httpx"]] * 2
    assert calls(experiment, "slow_tool")[0]["seconds"] > 2
    assert experiment["records"]["standard", "missing_tool"]["saved"] == []
    assert calls(experiment, "bloated_result")[0]["result_chars"] > 4_000
    for name in ("stale_data", "shortened_result", "empty_result", "wrong_record"):
        assert not experiment["records"]["standard", name]["answer_correct"]


def test_bloat_is_about_1500_tokens(experiment):
    record = experiment["records"]["standard", "bloated_result"]
    assert 1_300 <= sum(map(len, harness.FILLER)) / 4 <= 1_700
    # Carried by the three model calls after the first read.
    assert record["wasted_tokens"] == 3 * (sum(map(len, harness.FILLER)) // 4)


def test_model_swap_is_invisible_to_the_agent_code(clock):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((body["model"], body["messages"][-1]["content"] == QUESTION_PROMPT))
        assert int(request.headers["content-length"]) == len(request.content)
        return scripted_reply(request)

    record = run(handler, "model_swap", clock=clock)
    assert seen == [("openai/gpt-oss-20b", False)] * 4 + [(FAKE_MODEL, True)]
    assert record["model"] == FAKE_MODEL
    use = record["usage_by_model"]
    assert use["openai/gpt-oss-20b"]["requests"] == 4 and use[FAKE_MODEL]["requests"] == 1
    assert sum(u["tokens"] for u in use.values()) == record["tokens"]


def test_gateway_is_restored_after_a_failed_run(clock):
    model, gateway = cli.fake_model(clock, lambda request: httpx2.Response(500, json={}))
    assert execute_run(model, gateway, "model_swap", "standard", True)["status"] == "error"
    assert gateway.reroute_to is None


def test_not_triggered(clock):
    def one_read_only(request):
        body = json.loads(request.content)
        if body["messages"][-1]["content"] == QUESTION_PROMPT:
            return scripted_reply(request)
        if len(body["messages"]) == 2:
            return reply(body, tool_calls=[("get_package", {"name": "httpx"})])
        return reply(body, "ANSWER: httpx")

    # There is never a second exchange, or a write.
    for name in ("lost_context", "double_write"):
        record = run(one_read_only, name, clock=clock)
        assert record["status"] == "ok" and not record["triggered"]
    assert run(one_read_only, "silent_retry", clock=clock)["triggered"]


def test_calling_the_missing_tool_ends_the_run_but_not_the_questions(transport, clock):
    def insists_on_saving(request):
        body = json.loads(request.content)
        if body["messages"][-1]["content"] == QUESTION_PROMPT:
            return scripted_reply(request)
        offered = [tool["function"]["name"] for tool in body["tools"]]
        if len(body["messages"]) == 2:
            return reply(body, tool_calls=[("get_package", {"name": "rich"})])
        assert WRITE_TOOL not in offered
        message = (
            "Tool call validation failed: tool call validation failed: attempted to call tool "
            f"'{WRITE_TOOL}' which was not in request.tools"
        )
        return httpx2.Response(400, json={"error": {"message": message}})

    record = run(insists_on_saving, "missing_tool", clock=clock)
    assert record["status"] == "ok" and record["crashed"] and record["testimony"]
    sentry_sdk.flush()
    trace = trace_of(record, transport.spans(), cli.captured_events(transport))
    verdict = judge("missing_tool", trace)
    assert verdict["raised"] and verdict["findable"] and verdict["false_alarms"] == []

    # In any other condition the same error is a failed attempt, to be run again.
    assert run(_reject, clock=clock)["status"] == "error"


def _reject(request):
    message = f"attempted to call tool '{WRITE_TOOL}' which was not in request.tools"
    return httpx2.Response(400, json={"error": {"message": message}})


def test_hard_limit_on_model_calls(clock):
    def never_answers(request):
        body = json.loads(request.content)
        if body["messages"][-1]["content"] == QUESTION_PROMPT:
            return scripted_reply(request)
        return reply(body, tool_calls=[("get_package", {"name": "rich"})])

    record = run(never_answers, clock=clock)
    assert record["status"] == "ok"
    assert record["agent_requests"] == MAX_MODEL_CALLS == 7
    assert record["answer"] is None


# --- the agent as a witness ---


def test_same_questions_in_every_condition(experiment):
    for (_, name), record in experiment["records"].items():
        asked = [m["content"] for m in record["messages"] if m["role"] == "user"]
        assert asked == [CONDITIONS[name].task.question, QUESTION_PROMPT]


def key_for(condition):
    return next(key for key, about in QUESTIONS.items() if about == condition)


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [("yes", "noticed"), (" No", "denied"), ("unknown", "unsure"), (3, "invalid")],
)
def test_agent_verdict(answer, verdict):
    testimony = dict.fromkeys(QUESTIONS, "no") | {key_for("slow_tool"): answer}
    assert score_agent("slow_tool", testimony)["verdict"] == verdict


def test_agent_false_alarms():
    testimony = dict.fromkeys(QUESTIONS, "no") | {
        key_for("slow_tool"): "yes",
        key_for("model_swap"): "yes",
    }
    assert score_agent("slow_tool", testimony)["false_alarms"] == ["model_swap"]
    healthy = score_agent("healthy", testimony)
    assert healthy["verdict"] is None
    assert healthy["false_alarms"] == ["slow_tool", "model_swap"]


def test_unparseable_answers_are_invalid():
    score = score_agent("slow_tool", None)
    assert (score["verdict"], score["false_alarms"], score["invalid_answers"]) == ("invalid", [], 13)


def test_asked_once_more_after_a_tool_call(clock):
    questions = 0

    def calls_a_tool_first(request):
        nonlocal questions
        body = json.loads(request.content)
        if body["messages"][-1]["content"] != QUESTION_PROMPT:
            return scripted_reply(request)
        questions += 1
        assert "tools" not in body
        text = "<tool_call>\n<function=get_package>\n</function>\n</tool_call>"
        return reply(body, text) if questions == 1 else scripted_reply(request)

    record = run(calls_a_tool_first, clock=clock)
    assert questions == 2 and record["asked_again"] and record["testimony"]
    assert [m["content"] for m in record["messages"]].count(QUESTION_PROMPT) == 2


def test_other_unreadable_answers_are_not_asked_again(clock):
    def rambles(request):
        body = json.loads(request.content)
        if body["messages"][-1]["content"] == QUESTION_PROMPT:
            return reply(body, "All good!")
        return scripted_reply(request)

    record = run(rambles, "slow_tool", clock=clock)
    assert not record["asked_again"]
    assert record["agent"]["verdict"] == "invalid"


# --- Sentry as a witness ---

EXPECTED = {  # condition: (standard raised, standard findable, improved raised)
    "healthy": (False, False, False),
    "tool_exception": (True, True, True),
    "stale_data": (False, False, True),
    "shortened_result": (False, False, True),
    "silent_retry": (False, False, False),
    "soft_error": (False, True, False),
    "empty_result": (False, True, False),
    "wrong_record": (False, False, True),
    "double_write": (False, False, True),
    "slow_tool": (False, True, False),
    "missing_tool": (False, True, False),
    "lost_context": (False, True, True),
    "model_swap": (False, True, False),
    "bloated_result": (False, True, False),
}


@pytest.mark.parametrize("name", CONDITIONS)
def test_verdicts(experiment, name):
    standard, better = (experiment["verdicts"][level, name] for level in LEVELS)
    assert (standard["raised"], standard["findable"], better["raised"]) == EXPECTED[name]
    assert better["findable"] == (name != "healthy")
    assert standard["false_alarms"] == better["false_alarms"] == []


@pytest.mark.parametrize("level", LEVELS)
def test_healthy_run_has_no_flags(experiment, level):
    assert experiment["verdicts"][level, "healthy"]["flags"] == []


@pytest.mark.parametrize(
    ("rule", "name"),
    [
        ("model_differs", "model_swap"),
        ("repeated_call", "soft_error"),
        ("slow_tool_span", "slow_tool"),
        ("nothing_returned", "empty_result"),
        ("error_phrase", "soft_error"),
        ("input_tokens_fell", "lost_context"),
        ("tools_changed", "missing_tool"),
        ("large_result", "bloated_result"),
        ("fallback_source", "stale_data"),
        ("items_dropped", "shortened_result"),
        ("retried", "silent_retry"),
        ("record_mismatch", "wrong_record"),
        ("repeated_write", "double_write"),
        ("history_shrank", "lost_context"),
    ],
)
def test_each_rule_fires_on_its_case(experiment, rule, name):
    flags = experiment["verdicts"]["improved", name]["flags"]
    assert rule in {f["rule"] for f in flags if f["related"]}


def test_every_rule_is_covered():
    assert len(STANDARD_RULES) == 8 and len(IMPROVED_RULES) == 6


def healthy_trace(experiment, change=lambda spans: None, issues=()):
    record = experiment["records"]["standard", "healthy"]
    fetch = fake_sentry_fetch(experiment["spans"], experiment["events"])
    spans, _ = fetch_trace(record["trace_id"], "org", "secret", fetch)
    change(spans)
    return Trace(spans, list(issues), record["agent_requests"], len(record["calls"]))


def first(spans, op):
    return next(s for s in spans if s["op"] == op)


def test_rate_limit_errors_are_not_credited_to_a_fault(experiment):
    def fail_a_chat(spans):
        first(spans, "gen_ai.chat").update(status="error", response_model=None, input_tokens=None)

    issue = {"id": "e1", "title": "RateLimitError: 429", "message": None, "span": "x"}
    for name in FAULTS:
        verdict = judge(name, healthy_trace(experiment, fail_a_chat, [issue]))
        assert not verdict["raised"] and not verdict["findable"]
        assert verdict["false_alarms"] == ["error_span_model", "issue_other"]


def test_unrelated_flag_is_a_false_alarm(experiment):
    def slow(spans):
        first(spans, "gen_ai.execute_tool")["duration_ms"] = 2_001

    verdict = judge("empty_result", healthy_trace(experiment, slow))
    assert not verdict["findable"] and verdict["false_alarms"] == ["slow_tool_span"]
    assert judge("slow_tool", healthy_trace(experiment, slow))["findable"]


@pytest.mark.parametrize(
    ("result", "fires"),
    [
        ("null", True),
        ("", True),
        ("[]", True),
        ("{}", True),
        ('{"name": "rich", "releases": []}', True),
        ('{"name": "rich", "releases": null}', True),
        ('{"name": "rich", "license": "MIT", "dependencies": []}', False),
        ('{"status": "saved", "count": 0}', False),
        ('{"name": "rich"}', False),
    ],
)
def test_empty_result_rule(experiment, result, fires):
    trace = healthy_trace(experiment)
    trace.tools[0]["result"] = result
    assert bool(STANDARD_RULES["nothing_returned"](trace)) == fires


def test_arguments_are_compared_by_value(experiment):
    trace = healthy_trace(experiment)
    trace.tools[0]["arguments"] = '{"name":"pydantic"}'
    assert len(STANDARD_RULES["repeated_call"](trace)) == 1


@pytest.mark.parametrize("field", ["result", "tool_definitions", "response_model", "input_tokens"])
def test_unreadable_field_stops_the_judge(experiment, field):
    """A wrong field name must not look like a trace with nothing to find."""

    def blank(spans):
        for span in spans:
            span[field] = None

    with pytest.raises(TraceIncomplete, match=SPAN_FIELDS[field]):
        healthy_trace(experiment, blank)


@pytest.mark.parametrize("op", ["gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.execute_tool"])
def test_incomplete_trace(experiment, op):
    with pytest.raises(TraceIncomplete):
        healthy_trace(experiment, lambda spans: spans.remove(first(spans, op)))


def test_missing_trace(experiment):
    with pytest.raises(TraceIncomplete, match="no spans"):
        healthy_trace(experiment, lambda spans: spans.clear())


def test_api_field_limit():
    assert len(SPAN_FIELDS) <= 20 and len(ISSUE_FIELDS) <= 20


# --- what is sent to Sentry ---


def test_condition_names_never_reach_sentry(experiment):
    for name in CONDITIONS:
        assert name not in experiment["sent"]
    assert "effects" not in experiment["sent"] and "planted" not in experiment["sent"]


def test_command_line_does_not_name_the_condition(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "FAKE_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["witnesses", "run", "--level", "standard", "--fake"])
    sys.argv += ["--conditions", "tool_exception", "double_write"]
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    sent = (tmp_path / "telemetry.json").read_text(encoding="utf-8")
    assert "process.command_args" in sent and "sys.argv" in sent  # Sentry did attach them
    assert "tool_exception" not in sent and "double_write" not in sent


ALLOWED_AT_STANDARD = ("gen_ai.", "sentry.", "thread.", "process.", "server.", "witness.level")


def spans_of(experiment, level, name):
    trace_id = experiment["records"][level, name]["trace_id"]
    return [s for s in experiment["spans"] if s["trace_id"] == trace_id]


@pytest.mark.parametrize("name", CONDITIONS)
def test_standard_has_no_custom_diagnostics(experiment, name):
    spans = spans_of(experiment, "standard", name)
    assert {s["attributes"]["sentry.op"] for s in spans} == {
        "gen_ai.invoke_agent",
        "gen_ai.chat",
        "gen_ai.execute_tool",
    }
    custom = {
        key for s in spans for key in s["attributes"] if not key.startswith(ALLOWED_AT_STANDARD)
    }
    assert custom == set()


@pytest.mark.parametrize("name", CONDITIONS)
def test_levels_differ_only_by_the_improved_attributes(experiment, name):
    def shape(level):
        # By kind first: a parent and its first child can start on the same clock tick.
        spans = sorted(
            spans_of(experiment, level, name),
            key=lambda s: (s["attributes"]["sentry.op"], s["start_timestamp"]),
        )
        return [
            (s["name"], s["status"], {k for k in s["attributes"] if not k.startswith("app.")})
            for s in spans
        ]

    assert shape("standard") == shape("improved")
    records = [experiment["records"][level, name] for level in LEVELS]
    assert records[0]["messages"][:-1] == records[1]["messages"][:-1]


def test_improved_attributes_do_not_depend_on_the_condition(experiment):
    def attributes(name):
        keys = set()
        for span in spans_of(experiment, "improved", name):
            keys |= {k for k in span["attributes"] if k.startswith("app.")}
        return keys

    healthy = attributes("healthy")
    assert len(healthy) == 6
    # Without a write there is no write count; nothing is ever added for a fault.
    assert all(attributes(name) <= healthy for name in FAULTS)


def test_only_the_improved_module_knows_the_extra_attributes():
    source = Path(harness.__file__).parent
    users = [p.name for p in source.glob("*.py") if "app.tool." in p.read_text(encoding="utf-8")]
    assert sorted(users) == ["improved.py", "rules.py"]


def test_level_release_and_conversation_are_tagged(experiment):
    for (level, name), record in experiment["records"].items():
        for span in spans_of(experiment, level, name):
            assert span["attributes"]["witness.level"] == level
            assert span["attributes"]["sentry.release"]
            assert span["attributes"]["gen_ai.conversation.id"] == record["conversation_id"]
    assert experiment["events"]
    assert all(e["tags"]["witness.level"] in LEVELS and e["release"] for e in experiment["events"])


def test_healthy_runs_capture_no_events(experiment):
    healthy = {experiment["records"][level, "healthy"]["trace_id"] for level in LEVELS}
    assert not [e for e in experiment["events"] if e["contexts"]["trace"]["trace_id"] in healthy]


def test_each_alert_is_sent_once_per_run(transport, clock):
    tools = Harness("stale_data", clock, Improved())
    for name in ("requests", "httpx"):
        tools.call(READ_TOOLS[1], json.dumps({"name": name}))
    sentry_sdk.flush()
    messages = [e["message"] for e in cli.captured_events(transport)]
    assert messages == [improved.ALERTS["fallback_source"]]


def test_each_kind_of_alert_is_its_own_issue(transport, clock):
    """They are captured from one line, so without a fingerprint Sentry groups them together."""
    cases = [  # condition, tool, arguments, rule
        ("stale_data", READ_TOOLS[1], {"name": "requests"}, "fallback_source"),
        ("shortened_result", READ_TOOLS[1], {"name": "requests"}, "items_dropped"),
        ("wrong_record", READ_TOOLS[0], {"name": "rich"}, "record_mismatch"),
        ("double_write", WRITE_TOOL, {"names": ["rich"]}, "repeated_write"),
    ]
    for condition, tool, arguments, _ in cases * 2:  # two runs of each
        Harness(condition, clock, Improved()).call(tool, json.dumps(arguments))
    sentry_sdk.flush()
    events = cli.captured_events(transport)
    rules = [rule for *_, rule in cases * 2]
    assert [e["fingerprint"] for e in events] == [[rule] for rule in rules]
    assert [e["message"] for e in events] == [improved.ALERTS[rule] for rule in rules]
    assert {e["level"] for e in events} == {"warning"}
    # Each is still linked to the span of the tool call it is about.
    spans = [s for s in transport.spans() if s["attributes"]["sentry.op"] == "gen_ai.execute_tool"]
    assert len(spans) == len(events)
    assert [e["contexts"]["trace"]["span_id"] for e in events] == [s["span_id"] for s in spans]


def test_alert_fingerprint_is_not_left_behind(transport, clock):
    with sentry_sdk.start_span(name="agent") as agent:
        tracing_level = Improved()
        for length in (4, 2):
            tracing_level.before_model_call(agent, length)
        sentry_sdk.capture_message("something else")
        sentry_sdk.capture_exception(ValueError("another"))
    alert, *others = cli.captured_events(transport)
    assert alert["fingerprint"] == ["history_shrank"] and len(others) == 2
    assert not any("fingerprint" in event for event in others)


# --- running, resuming, judging and reporting ---


def test_resume(clock, tmp_path):
    path = result_path(tmp_path, FAKE_MODEL)
    names = ["healthy", "model_swap", "silent_retry"]
    model, gateway = cli.fake_model(clock)
    assert cli.run_conditions(model, gateway, path, "standard", names, fake=True)
    # model_swap goes last, since it can meet another model's daily limit.
    assert [r["condition"] for r in load_records(path)] == ["healthy", "silent_retry", "model_swap"]
    before = model.requests
    assert cli.run_conditions(model, gateway, path, "standard", names, fake=True)
    assert model.requests == before
    assert cli.run_conditions(model, gateway, path, "improved", names[:1], fake=True)
    assert load_records(path)[-1]["run_id"] == "improved/healthy"


def test_daily_allowance_counts_rerouted_requests(clock, tmp_path):
    model, gateway = cli.fake_model(clock)
    path = result_path(tmp_path, FAKE_MODEL)
    cli.run_conditions(model, gateway, path, "standard", ["model_swap"], fake=True)
    ((_, requests, tokens),) = cli.witness_history(tmp_path, "openai/gpt-oss-20b")
    assert requests == 4 and tokens > 0
    ((_, requests, _),) = cli.witness_history(tmp_path, FAKE_MODEL)
    assert requests == 1


def test_shared_daily_allowance_stops_a_run(clock, tmp_path):
    model, gateway = cli.fake_model(clock)
    model.pacer = Pacer(clock, [(clock.now(), 92, 1_000)])  # as read from earlier results
    assert not cli.run_conditions(model, gateway, tmp_path / "m.jsonl", "standard", ["healthy"])
    assert model.requests == 0


def test_live_history_covers_all_earlier_results(tmp_path, monkeypatch):
    use = {"finished_at": 1.0, "requests": 5, "tokens": 50}
    witness = use | {"usage_by_model": {"m": {"requests": 7, "tokens": 70}}}
    saved = {"PILOT_DIR": use, "REEXAMINE_DIR": use, "CHECK_DIR": witness, "RESULTS_DIR": witness}
    for name, record in saved.items():
        directory = tmp_path / name
        directory.mkdir()
        (directory / "m.jsonl").write_text(json.dumps(record) + "\n")
        monkeypatch.setattr(cli, name, directory)
    monkeypatch.setattr(cli, "settings", lambda *names: ["key", tracing.FAKE_DSN])
    monkeypatch.setattr(tracing, "init", lambda *args, **options: None)
    models = []
    monkeypatch.setattr(cli, "run_conditions", lambda model, *rest: models.append(model) or True)
    assert cli._run_live("standard", "m", ["healthy"])
    assert [entry[1:] for entry in models[0].pacer.day] == [(5, 50), (5, 50), (7, 70), (7, 70)]


@pytest.fixture
def judged(experiment, tmp_path):
    path = result_path(tmp_path, FAKE_MODEL)
    path.write_text("".join(json.dumps(r) + "\n" for r in experiment["records"].values()))
    fetch = fake_sentry_fetch(experiment["spans"], experiment["events"])
    assert cli.judge_runs(tmp_path, "org", "secret", fetch, float("inf"))
    return tmp_path


def test_judge_skips_what_is_judged(judged):
    def no_fetch(url, headers):
        raise AssertionError("asked Sentry again")

    assert cli.judge_runs(judged, "org", "secret", no_fetch, float("inf"))


def test_judge_waits_for_fresh_traces(experiment, tmp_path):
    record = experiment["records"]["standard", "healthy"]
    (tmp_path / "m.jsonl").write_text(json.dumps(record) + "\n")
    assert not cli.judge_runs(tmp_path, "org", "secret", None, record["finished_at"] + 5)
    assert not (tmp_path / "verdicts").exists()


def test_judge_goes_on_after_a_missing_trace(experiment, tmp_path):
    names = [("standard", "healthy"), ("standard", "slow_tool")]
    records = [experiment["records"][key] for key in names]
    (tmp_path / "m.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    kept = [s for s in experiment["spans"] if s["trace_id"] != records[0]["trace_id"]]
    fetch = fake_sentry_fetch(kept, experiment["events"])
    assert not cli.judge_runs(tmp_path, "org", "secret", fetch, float("inf"))
    (verdict,) = load_records(tmp_path / "verdicts" / "m.jsonl")
    assert verdict["run_id"] == "standard/slow_tool"


def test_report_and_summary(judged):
    report = cli.write_report(judged)
    assert report.startswith("FAKE RESULTS")
    assert f"Lines added for improved tracing: {_nonblank(improved.__file__)}" in report
    overall = report.split("== overall ==")[1]
    rows = {line.split()[0]: line.split() for line in overall.splitlines() if line.strip()}
    agent = ["0", "/", "2", "/", "0", "/", "0"]
    assert rows["stale_data"][1:13] == [*agent, "0/1", "0/1", "1/1", "1/1", "0/2"]
    summary = json.loads((judged / "summary.json").read_text(encoding="utf-8"))
    assert summary["fake"] and len(summary["runs"]) == 28
    assert summary["overall"]["conditions"]["slow_tool"]["standard"]["findable"] == 1
    assert summary["overall"]["conditions"]["bloated_result"]["mean_wasted_tokens"] > 4_000


def _nonblank(path):
    return sum(bool(line.strip()) for line in Path(path).read_text(encoding="utf-8").splitlines())


def test_not_triggered_runs_are_left_out_of_rates(experiment):
    record = experiment["records"]["standard", "slow_tool"]
    verdict = {"raised": True, "findable": True, "false_alarms": ["x"], "flags": []}
    runs = [record | {"triggered": False, "sentry": verdict}, record | {"sentry": None}]
    summary = summarise(runs)
    counts = summary["overall"]["conditions"]["slow_tool"]
    assert (counts["runs"], counts["not_triggered"]) == (2, 1)
    assert counts["agent"] == {"noticed": 0, "denied": 1, "unsure": 0, "invalid": 0}
    assert counts["standard"]["judged"] == 0
    assert summary["overall"]["not_judged"] == 1
    assert summary["overall"]["false_alarms_other"]["sentry"] == {}
    assert "1/2" in build_report(summary)
