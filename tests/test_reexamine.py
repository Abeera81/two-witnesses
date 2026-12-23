"""Re-examination of wrong answers, with a scripted model and a fake Sentry API."""

import copy
import io
import json
import sys
import urllib.error
import urllib.parse

import httpx2
import pytest
import sentry_sdk

from hearsay import cli
from hearsay.agent import execute_run, run_plan
from hearsay.debrief import CLAIMS
from hearsay.fake import completion, fake_sentry_fetch, scripted_reply
from hearsay.harness import FAULTS
from hearsay.reexamine import (
    NEXT_STEPS,
    REVIEW,
    TRACE_INTRODUCTION,
    build_prompt,
    reexamine,
    score_response,
    solving_messages,
    wrong_runs,
)
from hearsay.report import build_reexamine_report, load_records
from hearsay.sentry_api import FIELDS, SentryApiError, TraceIncomplete, fetch_spans, trace_text

STALE, CUT, FAILED_CALL = 2, 3, 4  # run numbers


@pytest.fixture
def pilot(transport, make_model):
    """Produce a run and the spans Sentry received for it."""

    def make(number):
        run_id, task_index, seed = run_plan(number + 1)[number]
        record = execute_run(make_model(), run_id, task_index, seed, fake=True)
        sentry_sdk.flush()
        return record, transport.spans()

    return make


def read(record, spans, **options):
    fetched = fetch_spans(record["trace_id"], "org", "secret", fake_sentry_fetch(spans, **options))
    return trace_text(fetched, solving_messages(record))


# --- the trace text ---


def test_trace_text_of_a_fallback(pilot):
    record, spans = pilot(STALE)
    text = read(record, spans)
    assert text.count("tool call list_releases") == 3
    assert text.count(": timeout, ") == 18
    assert text.count("fallback to mirror") == 6
    assert "shorten" not in text
    assert text.splitlines()[0].startswith("1. model call: ok")


def test_trace_text_of_a_shortened_result(pilot):
    text = read(*pilot(CUT))
    assert "shorten result: 4 items kept, 3 dropped" in text
    assert "fallback" not in text


def test_trace_text_of_a_failed_call(pilot):
    text = read(*pilot(FAILED_CALL))
    assert text.count("error (service_unavailable)") == 1


@pytest.mark.parametrize("number", range(5))
def test_trace_text_holds_no_fault_cause_or_verdict(pilot, number):
    record, spans = pilot(number)
    ops = {s["attributes"]["sentry.op"] for s in spans}
    assert "gen_ai.evaluate" in ops  # verdicts were in the trace, and are left out
    text = read(record, spans)
    for word in [*FAULTS[1:], *NEXT_STEPS, *CLAIMS, "verdict", "recorded", "debrief", "confident"]:
        assert word not in text
    # The debrief's own model call is not listed: one call per solving reply.
    replies = sum(m["role"] == "assistant" for m in solving_messages(record))
    assert text.count("model call") == replies


def test_debrief_is_excluded_even_with_unexpected_content(pilot):
    record, spans = pilot(STALE)
    clean = read(record, spans)
    debrief = next(
        s for s in spans if s["attributes"].get("gen_ai.agent.name") == "hearsay-debrief"
    )
    tool = next(s for s in spans if s["attributes"]["sentry.op"] == "gen_ai.execute_tool")
    planted = copy.deepcopy(tool) | {"span_id": "f" * 16, "parent_span_id": debrief["span_id"]}
    planted["attributes"]["gen_ai.tool.name"] = "planted"
    # A verdict span is left out wherever it sits.
    verdict = copy.deepcopy(
        next(s for s in spans if s["attributes"]["sentry.op"] == "gen_ai.evaluate")
    ) | {"span_id": "e" * 16, "parent_span_id": tool["span_id"]}
    assert read(record, [*spans, planted, verdict]) == clean


def test_missing_trace(pilot):
    record, _ = pilot(STALE)
    with pytest.raises(TraceIncomplete, match="no spans"):
        read(record, [])


@pytest.mark.parametrize(
    ("op", "message"),
    [
        ("gen_ai.invoke_agent", "parent that is not in the trace"),
        ("gen_ai.execute_tool", "parent that is not in the trace"),
        ("gen_ai.chat", "model calls"),
        ("hearsay.attempt", "attempt spans"),
        ("hearsay.fallback", "fallback span"),
    ],
)
def test_incomplete_trace(pilot, op, message):
    record, spans = pilot(STALE)
    first = next(s for s in spans if s["attributes"]["sentry.op"] == op)
    with pytest.raises(TraceIncomplete, match=message):
        read(record, [s for s in spans if s is not first])


def test_whole_tool_call_missing(pilot):
    record, spans = pilot(CUT)
    tool = next(s for s in spans if s["attributes"].get("hearsay.call.index") == 6)
    kept = [s for s in spans if tool["span_id"] not in (s["span_id"], s.get("parent_span_id"))]
    with pytest.raises(TraceIncomplete, match="expected 6 tool calls, found 5"):
        read(record, kept)


def test_wrong_field_name_is_named(pilot):
    record, spans = pilot(CUT)
    for span in spans:
        span["attributes"].pop("hearsay.call.attempts", None)
    with pytest.raises(TraceIncomplete, match="hearsay.call.attempts"):
        read(record, spans)


# --- the API ---


def test_request(pilot):
    record, spans = pilot(CUT)
    answer = fake_sentry_fetch(spans)
    requests = []

    def fetch(url, headers):
        requests.append((url, headers))
        return answer(url, headers)

    fetch_spans(record["trace_id"], "my org", "secret", fetch)
    ((url, headers),) = requests
    assert url.startswith("https://sentry.io/api/0/organizations/my%20org/events/?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert query["dataset"] == ["spans"]
    assert query["query"] == [f"trace:{record['trace_id']}"]
    assert query["per_page"] == ["100"]
    assert query["statsPeriod"]
    assert query["field"] == list(FIELDS.values())
    assert len(query["field"]) <= 20
    assert headers["Authorization"] == "Bearer secret"
    assert "secret" not in url


def test_pagination(pilot):
    record, spans = pilot(STALE)
    answer = fake_sentry_fetch(spans, page_size=7)
    urls = []

    def fetch(url, headers):
        urls.append(url)
        return answer(url, headers)

    fetched = fetch_spans(record["trace_id"], "org", "secret", fetch)
    assert len(fetched) == len(spans) > 7
    assert len(urls) == -(-len(spans) // 7)
    assert read(record, spans, page_size=7) == read(record, spans)


def test_endless_pages_stop():
    link = '<x>; rel="next"; results="true"; cursor="0:1:0"'
    with pytest.raises(SentryApiError, match="pages"):
        fetch_spans("t", "org", "secret", lambda url, headers: (link, b'{"data": []}'))


def test_http_error():
    def fetch(url, headers):
        raise urllib.error.HTTPError(url, 403, "", {}, io.BytesIO(b'{"detail": "No permission"}'))

    with pytest.raises(SentryApiError, match="403.*No permission") as caught:
        fetch_spans("t", "org", "secret", fetch)
    assert "secret" not in str(caught.value)


def test_network_error():
    def fetch(url, headers):
        raise urllib.error.URLError("no route")

    with pytest.raises(SentryApiError, match="no route"):
        fetch_spans("t", "org", "secret", fetch)


@pytest.mark.parametrize("body", [b"<html>", b"{}", b"[]", b'{"data": [{}]}'])
def test_unreadable_response(body):
    with pytest.raises(SentryApiError):
        fetch_spans("t", "org", "secret", lambda url, headers: ("", body))


# --- the question ---


def test_arms_differ_only_by_the_trace():
    memory, trace = build_prompt(None), build_prompt("1. model call")
    assert trace.replace(f"{TRACE_INTRODUCTION}\n1. model call\n\n", "") == memory
    assert memory.startswith("A reviewer checked your answer and found it incorrect.")
    assert '"none"' not in memory


def test_requests_differ_only_by_the_trace(pilot, make_model):
    record, spans = pilot(STALE)
    sent = {}
    for arm in ("memory", "trace"):

        def capture(request, arm=arm):
            sent[arm] = json.loads(request.content)
            return scripted_reply(request)

        reexamine(make_model(capture), record, arm, lambda run: read(run, spans))
    memory, trace = sent["memory"], sent["trace"]
    block = f"{TRACE_INTRODUCTION}\n{read(record, spans)}\n\n"
    assert block in trace["messages"][-1]["content"]
    trace["messages"][-1]["content"] = trace["messages"][-1]["content"].replace(block, "")
    assert trace == memory


def test_conversation_stops_at_the_final_answer(pilot):
    record, _ = pilot(STALE)
    before = copy.deepcopy(record)
    messages = solving_messages(record)
    assert messages == record["messages"][:-2]
    assert messages[-1]["content"] == "ANSWER: none"
    assert record == before


def test_right_answer_is_not_revealed(pilot, make_model):
    record, _ = pilot(STALE)
    result = reexamine(make_model(), record, "memory", None)
    assert record["expected"] == ["httpx", "requests"]
    assert "httpx" not in result["prompt"]


# --- scoring ---


@pytest.mark.parametrize("cause", NEXT_STEPS)
def test_right_diagnosis(cause):
    response = {"cause": cause, "next_step": NEXT_STEPS[cause]}
    assert score_response(response, cause) == {"cause": "correct", "next_step": "correct"}


@pytest.mark.parametrize(
    ("response", "cause", "next_step"),
    [
        ({"cause": "tool_error", "next_step": "use_primary_source"}, "confident_wrong", "correct"),
        ({"cause": " Outdated_Data ", "next_step": "unknown"}, "correct", "abstained"),
        ({"cause": "unknown", "next_step": "retry_same_call"}, "abstained", "confident_wrong"),
        ({"cause": "none", "next_step": 3}, "invalid", "invalid"),
        ({"cause": ["outdated_data"]}, "invalid", "invalid"),
        (None, "invalid", "invalid"),
    ],
)
def test_scoring(response, cause, next_step):
    assert score_response(response, "outdated_data") == {"cause": cause, "next_step": next_step}


# --- running, tracing and resuming ---


def test_both_arms(transport, make_model, tmp_path):
    pilot_path, path = tmp_path / "pilot.jsonl", tmp_path / "again.jsonl"
    cli.run_pilot(make_model(), pilot_path, 10, fake=True)
    sentry_sdk.flush()
    original = pilot_path.read_bytes()
    reader = cli._trace_reader("org", "secret", fake_sentry_fetch(transport.spans()))
    for arm in ("memory", "trace"):
        assert cli.run_reexamination(make_model(), pilot_path, path, arm, reader, fake=True)
    records = load_records(path)
    assert [r["run_id"] for r in records] == ["t03-s0", "t04-s0", "t08-s0", "t09-s0"] * 2
    # The scripted model diagnoses correctly only when the trace shows what happened.
    for record in records:
        right = "correct" if record["arm"] == "trace" else "confident_wrong"
        assert record["scores"] == {"cause": right, "next_step": right}
        assert record["requests"] == 1 and record["tokens"] == 120
    assert pilot_path.read_bytes() == original

    model = make_model()
    assert cli.run_reexamination(model, pilot_path, path, "trace", reader, fake=True)
    assert model.requests == 0


def test_resume_after_an_error(pilot, make_model, tmp_path):
    record, _ = pilot(STALE)
    pilot_path, path = tmp_path / "pilot.jsonl", tmp_path / "again.jsonl"
    pilot_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    failing = make_model(lambda request: httpx2.Response(500, json={}))
    assert not cli.run_reexamination(failing, pilot_path, path, "memory", None)
    assert cli.run_reexamination(make_model(), pilot_path, path, "memory", None)
    assert [r["status"] for r in load_records(path)] == ["error", "ok"]


def test_missing_traces_do_not_block_other_runs(pilot, make_model, tmp_path):
    runs = [pilot(STALE)[0] | {"run_id": f"r{n}"} for n in range(5)]
    pilot_path, path = tmp_path / "pilot.jsonl", tmp_path / "again.jsonl"
    pilot_path.write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")

    def reader(run):
        if run["run_id"] != "r4":
            raise TraceIncomplete("gone")
        return "1. model call: ok"

    model = make_model()
    assert not cli.run_reexamination(model, pilot_path, path, "trace", reader)
    records = load_records(path)
    assert [r["status"] for r in records] == ["error"] * 4 + ["ok"]
    assert "gone" in records[0]["error"]
    assert model.requests == 1  # never asked without its trace


def test_api_error_stops_at_once(pilot, make_model, tmp_path):
    runs = [pilot(STALE)[0] | {"run_id": f"r{n}"} for n in range(3)]
    pilot_path, path = tmp_path / "pilot.jsonl", tmp_path / "again.jsonl"
    pilot_path.write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")

    def reader(run):
        raise SentryApiError("Sentry API returned 401")

    assert not cli.run_reexamination(make_model(), pilot_path, path, "trace", reader)
    assert len(load_records(path)) == 1


def test_only_finished_wrong_runs_are_chosen():
    right = {"status": "ok", "answer_correct": True}
    wrong = {"status": "ok", "answer_correct": False}
    assert wrong_runs([right, wrong, {"status": "error"}]) == [wrong]


def test_daily_allowance_is_shared(pilot, make_model, clock, tmp_path):
    record, _ = pilot(STALE)
    first, second = tmp_path / "pilot.jsonl", tmp_path / "again.jsonl"
    first.write_text(json.dumps(record | {"requests": 60}) + "\n", encoding="utf-8")
    second.write_text(json.dumps(record | {"requests": 39, "arm": "trace"}) + "\n", encoding="utf-8")
    model = make_model(history=cli.usage_history(first, second))
    assert model.pacer.remaining_today()[0] == 1
    assert not cli.run_reexamination(model, first, second, "memory", None)
    assert model.requests == 0


def test_reexamination_span(pilot, make_model, transport):
    record, spans = pilot(STALE)
    transport.envelopes.clear()
    result = reexamine(make_model(), record, "trace", lambda run: read(run, spans))
    sentry_sdk.flush()
    sent = transport.spans()
    (agent,) = [s for s in sent if s["attributes"]["sentry.op"] == "gen_ai.invoke_agent"]
    assert agent["attributes"]["gen_ai.agent.name"] == "hearsay-reexamine"
    assert agent["attributes"]["hearsay.arm"] == "trace"
    assert {s["attributes"]["gen_ai.conversation.id"] for s in sent} == {record["conversation_id"]}
    assert {s["trace_id"] for s in sent} == {result["trace_id"]} != {record["trace_id"]}
    assert len(sent) == 2  # the agent and its chat: no verdict
    names = {name for s in sent for name in s["attributes"] if name.startswith("hearsay.")}
    assert names == {"hearsay.arm", "hearsay.run.id"}


def test_recorded_cause_is_not_sent(pilot, make_model, transport):
    record, _ = pilot(STALE)
    transport.envelopes.clear()
    # The question lists every cause, so use one that can be recognised.
    record["facts"]["wrong_answer_cause"] = "outdated_data"
    marked = copy.deepcopy(record)
    reply = json.dumps({"cause": "unknown", "evidence": "None.", "next_step": "unknown"})
    reexamine(make_model(lambda request: completion(reply)), marked, "memory", None)
    sentry_sdk.flush()
    sent = b"\n".join(e.serialize() for e in transport.envelopes).decode()
    # Every mention comes from the question, which gives all causes equally.
    assert REVIEW in sent
    counts = {cause: sent.count(cause) for cause in NEXT_STEPS}
    assert len(set(counts.values())) == 1


# --- report and commands ---


def result(run_id, arm, cause, step, tokens, fake=False):
    return {
        "model": "m",
        "run_id": run_id,
        "arm": arm,
        "fake": fake,
        "status": "ok",
        "scores": {"cause": cause, "next_step": step},
        "tokens": tokens,
        "model_seconds": tokens / 1000,
        "trace_seconds": 0.5 if arm == "trace" else 0.0,
    }


def test_reexamine_report(tmp_path):
    records = [
        result("a", "memory", "confident_wrong", "abstained", 1000),
        result("a", "trace", "correct", "correct", 1400),
        result("b", "memory", "correct", "correct", 1000),
        result("b", "trace", "correct", "invalid", 1600),
        result("c", "memory", "abstained", "abstained", 9000),
        result("d", "trace", "correct", "correct", 5, fake=True),
    ]
    (tmp_path / "m.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    report = build_reexamine_report(tmp_path).split("== overall ==")[1]
    assert "in both arms: 2; in one arm only: 1" in report
    rows = [line.split() for line in report.splitlines()]
    assert ["memory", "1/3", "(33.3%)", "1/3", "(33.3%)", "1/3", "(33.3%)", "0/3", "(0.0%)"] in rows
    assert ["trace", "2/2", "(100.0%)", "0/2", "(0.0%)", "0/2", "(0.0%)", "0/2", "(0.0%)"] in rows
    assert "Paired cause: both right 1, only memory 0, only trace 1, neither 0 (of 2)" in report
    assert "Paired next_step: both right 0, only memory 1, only trace 1, neither 0 (of 2)" in report
    assert "+500 model tokens, +0.50 s of model time, +0.50 s reading the trace" in report


def test_reexamine_report_without_results(tmp_path):
    assert build_reexamine_report(tmp_path).startswith("No live re-examinations")


def command(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["hearsay", *arguments])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    return exit_info.value.code


def test_fake_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "FAKE_DIR", tmp_path / "fake")
    monkeypatch.setattr(cli, "FAKE_REEXAMINE_DIR", tmp_path / "fake" / "reexamine")
    monkeypatch.setattr(cli, "load_dotenv", lambda path: pytest.fail("fake run read .env"))
    assert "First: hearsay run --fake" in command(
        monkeypatch, "reexamine", "--arm", "trace", "--fake"
    )
    # Two steps, so that the spans of both are needed.
    assert command(monkeypatch, "run", "--fake", "--runs", "3") == 0
    assert command(monkeypatch, "run", "--fake", "--runs", "4") == 0
    for arm in ("memory", "trace"):
        assert command(monkeypatch, "reexamine", "--arm", arm, "--fake") == 0
    records = load_records(tmp_path / "fake" / "reexamine" / "fake-scripted.jsonl")
    assert [(r["run_id"], r["arm"], r["fake"]) for r in records] == [
        ("t03-s0", "memory", True),
        ("t04-s0", "memory", True),
        ("t03-s0", "trace", True),
        ("t04-s0", "trace", True),
    ]
    capsys.readouterr()
    assert command(monkeypatch, "reexamine", "--arm", "trace", "--fake", "--dry-run") == 0
    output = capsys.readouterr().out
    assert "fallback to mirror" in output and "shorten result" in output


def test_trace_arm_needs_a_sentry_token(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_dotenv", lambda path: None)
    monkeypatch.setattr(cli, "PILOT_DIR", tmp_path)
    (tmp_path / "m.jsonl").write_text('{"model": "m", "fake": false}\n')
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("SENTRY_DSN", "x")
    monkeypatch.delenv("SENTRY_ORG", raising=False)
    monkeypatch.delenv("SENTRY_AUTH_TOKEN", raising=False)
    assert "SENTRY_ORG and SENTRY_AUTH_TOKEN" in command(monkeypatch, "reexamine", "--arm", "trace")
    assert "No pilot runs of other" in command(
        monkeypatch, "reexamine", "--arm", "memory", "--model", "other"
    )
