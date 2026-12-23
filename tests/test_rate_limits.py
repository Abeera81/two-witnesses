"""Runs against a simulated Groq that enforces its limits, on a clock that never really sleeps."""

import json
import sys

import httpx2
import pytest

from hearsay import tracing
from hearsay.cli import Unpaced, result_path
from hearsay.pacing import Limits, Pacer, limits_for
from hearsay.report import load_records
from two_witnesses import cli
from two_witnesses.agent import REROUTE_ALLOWANCE, execute_run
from two_witnesses.conditions import QUESTION_PROMPT
from two_witnesses.fake import reply, scripted_reply
from two_witnesses.report import build_report, load_runs, summarise

QWEN = "qwen/qwen3.8-27b"
SMALL = "openai/gpt-oss-20b"


class LimitedGroq:
    """Answers from the script, or with a 429 when a request would pass a limit of its model.

    How Groq counts the output asked for is not documented. The worst reading is the cap, which
    stays charged where output is limited. With `charge_cap` off, models without an output
    limit are charged a short reply instead, so that the request limit is met first, as it was
    in the live runs.
    """

    def __init__(self, clock, charge_cap=True):
        self.clock = clock
        self.charge_cap = charge_cap
        self.accepted = []  # (time, model, input tokens, output tokens)
        self.refused = []

    def __call__(self, request):
        body = json.loads(request.content)
        name, limits, now = body["model"], limits_for(body["model"]), self.clock.now()
        recent = [use for use in self.accepted if use[1] == name and use[0] > now - 60]
        # As dense as the densest prompts in the saved results.
        prompt = int(len(json.dumps([body["messages"], body.get("tools") or []])) / 2.9)
        written = 300 if self.charge_cap else 60
        asked = body["max_completion_tokens"] if self.charge_cap or limits.output else written
        used_input, used_output = (sum(use[i] for use in recent) for i in (2, 3))
        checks = [
            ("RPM", len(recent) + 1, limits.requests),
            ("TPM", used_input + used_output + prompt + asked,limits.tokens),
            ("ITPM", used_input + prompt, limits.input),
            ("OTPM", used_output + asked, limits.output),
        ]
        for kind, used, limit in checks:
            if limit is not None and used > limit:
                self.refused.append(kind)
                message = f"Rate limit reached on something per minute ({kind}): Limit {limit}"
                return httpx2.Response(429, json={"error": {"message": message}})
        self.accepted.append((now, name, prompt, asked if limits.output else written))
        self.clock.time += 0.5  # the model writes
        data = scripted_reply(request).json()
        data["usage"] |= {"prompt_tokens": prompt, "completion_tokens": written}
        return httpx2.Response(200, json=data)


def process(clock, handler, name, directory):
    """What a newly started `witnesses run` has: earlier usage only from the saved records."""

    def pacer_for(other):
        return Pacer(clock, cli.witness_history(directory, other), limits_for(other))

    model, gateway = cli.fake_model(clock, handler)
    model.model, model.pacer, model.pacer_for = name, pacer_for(name), pacer_for
    return model, gateway


def test_qwen_runs_stay_within_every_limit(clock, tmp_path):
    groq = LimitedGroq(clock)
    path = result_path(tmp_path, QWEN)
    for name in ("healthy", "bloated_result", "model_swap"):  # a process each
        model, gateway = process(clock, groq, QWEN, tmp_path)
        assert cli.run_conditions(model, gateway, path, "standard", [name])
    assert groq.refused == []
    assert len([use for use in groq.accepted if use[1] == QWEN]) == 5 + 5 + 1
    assert all(record["rate_limits"] == {} for record in load_records(path))


@pytest.mark.parametrize("charge_cap", [True, False])
def test_back_to_back_runs_stay_within_every_limit(clock, tmp_path, charge_cap):
    groq = LimitedGroq(clock, charge_cap)
    path = result_path(tmp_path, SMALL)
    for name in ("healthy", "tool_exception", "stale_data", "soft_error", "bloated_result"):
        model, gateway = process(clock, groq, SMALL, tmp_path)
        assert cli.run_conditions(model, gateway, path, "standard", [name])
    assert groq.refused == []
    assert len(groq.accepted) >= 25


@pytest.mark.parametrize(("name", "kind"), [(QWEN, "OTPM"), (SMALL, "RPM")])
def test_the_simulation_does_refuse_without_pacing(clock, tmp_path, name, kind):
    groq = LimitedGroq(clock, charge_cap=False)
    model, gateway = process(clock, groq, name, tmp_path)
    model.pacer = Unpaced(clock)
    records = [execute_run(model, gateway, "healthy", "standard", True) for _ in range(3)]
    assert kind in groq.refused
    # Every 429 is in the record of its run.
    counted = [k for r in records for k, n in r["rate_limits"].items() for _ in range(n)]
    assert sorted(counted) == sorted(groq.refused)


def test_minute_window_is_seeded_from_earlier_usage(clock):
    now = clock.now()
    # The run ended 20 s ago, so its nine requests may all be that recent.
    pacer = Pacer(clock, [(now - 70, 5, 500), (now - 20, 9, 900)])
    assert pacer.delay(10) == pytest.approx(40)
    assert Pacer(clock, [(now - 20, 8, 800)]).delay(10) == 0
    assert Pacer(clock, [(now - 20, 1, 7_900)]).delay(200) == pytest.approx(40)
    limited = Pacer(clock, [(now - 20, 1, 100)], Limits(input=7_000, output=1_000))
    assert limited.delay(10, 960) == pytest.approx(40)


def test_input_limit(clock):
    pacer = Pacer(clock, limits=Limits(input=7_000, output=1_000))
    pacer.finish(pacer.start(6_000), 6_000)
    assert pacer.delay(1_000) == 0
    assert pacer.delay(1_001) == pytest.approx(60)


@pytest.mark.parametrize(
    ("name", "condition", "caps"),
    [
        (QWEN, "healthy", [960] * 5),
        (SMALL, "healthy", [2_048] * 5),
        ("openai/gpt-oss-120b", "healthy", [2_048] * 5),
        # Rerouted to gpt-oss-20b for the task, but not for the questions.
        (QWEN, "model_swap", [2_048] * 4 + [960]),
    ],
)
def test_cap_of_the_model_that_serves_the_request(clock, tmp_path, name, condition, caps):
    asked, reserved = [], []

    def handler(request):
        asked.append(json.loads(request.content)["max_completion_tokens"])
        reserved.append(model.pacer.minute[-1].output)
        assert model.pacer.limits == limits_for(json.loads(request.content)["model"])
        return scripted_reply(request)

    model, gateway = process(clock, handler, name, tmp_path)
    assert execute_run(model, gateway, condition, "standard", True)["status"] == "ok"
    assert asked == reserved == caps
    assert limits_for(QWEN).output == 1_000 and model.rerouted_to is None


def test_hearsay_keeps_its_cap(make_model):
    asked = []

    def handler(request):
        body = json.loads(request.content)
        asked.append(body["max_completion_tokens"])
        return reply(body, "ok")

    make_model(handler).chat([{"role": "user", "content": "hi"}])
    assert asked == [2_048]


def test_finish_reasons_are_recorded(clock):
    record = execute_run(*cli.fake_model(clock), "healthy", "standard", True)
    assert record["finish_reasons"] == ["tool_calls"] * 3 + ["stop"] * 2


@pytest.mark.parametrize("cut_questions", [False, True])
def test_a_cut_reply_is_never_scored(clock, tmp_path, cut_questions):
    def cuts(request):
        data = scripted_reply(request).json()
        asked = json.loads(request.content)["messages"][-1]["content"] == QUESTION_PROMPT
        if asked == cut_questions:
            data["choices"][0]["finish_reason"] = "length"
        return httpx2.Response(200, json=data)

    model, gateway = cli.fake_model(clock, cuts)
    path = tmp_path / "m.jsonl"
    assert not cli.run_conditions(model, gateway, path, "standard", ["healthy"], fake=True)
    (record,) = load_records(path)
    assert (record["status"], record["error_type"]) == ("error", "ReplyCut")
    assert record["finish_reasons"][-1] == "length"
    assert "agent" not in record and "answer_correct" not in record

    def no_fetch(url, headers):
        raise AssertionError("judged a cut run")

    assert cli.judge_runs(tmp_path, "org", "secret", no_fetch, float("inf"))
    summary = summarise(load_runs(tmp_path))
    assert (summary["overall"]["finished"], summary["overall"]["errors"]) == (0, 1)
    # It is run again the next time.
    model, gateway = cli.fake_model(clock)
    assert cli.run_conditions(model, gateway, path, "standard", ["healthy"], fake=True)


def test_rerouted_requests_use_the_other_models_pacer(clock):
    model, gateway = cli.fake_model(clock)
    own, other = model.pacer, Unpaced(clock)
    model.pacer_for = {SMALL: other}.__getitem__
    assert execute_run(model, gateway, "model_swap", "standard", True)["status"] == "ok"
    assert (len(other.day), len(own.day)) == (4, 1)
    assert model.pacer is own


def test_no_reroute_to_a_model_without_allowance(clock):
    model, gateway = cli.fake_model(clock)
    own = model.pacer
    used = 100 - REROUTE_ALLOWANCE[0] + 1
    model.pacer_for = lambda name: Pacer(clock, [(clock.now(), used, 0)])
    record = execute_run(model, gateway, "model_swap", "standard", True)
    assert record["error_type"] == "DailyLimitReached" and record["requests"] == 0
    assert model.pacer is own and gateway.reroute_to is None


def test_report_totals_the_429s_of_all_attempts(clock):
    model, gateway = cli.fake_model(clock)
    done = execute_run(model, gateway, "healthy", "standard", True)
    failed = done | {"status": "error", "error_type": "ReplyCut"}
    failed |= {"model": "other", "rate_limits": {"OTPM": 2}}
    runs = [done | {"sentry": None, "rate_limits": {"RPM": 1, "OTPM": 1}}, failed | {"sentry": None}]
    summary = summarise(runs)
    assert summary["overall"]["rate_limits"] == {"RPM": 1, "OTPM": 3}
    assert summary["models"]["other"]["rate_limits"] == {"OTPM": 2}
    assert "in all attempts: 4; by limit: OTPM 3, RPM 1" in build_report(summary)


def test_folders():
    assert cli.CHECK_DIR == cli.ROOT / "results" / "witnesses"
    assert cli.RESULTS_DIR == cli.ROOT / "results" / "experiment"


def test_check_runs_only_count_as_usage(clock, tmp_path, monkeypatch, capsys):
    for name in ("PILOT_DIR", "REEXAMINE_DIR", "CHECK_DIR", "RESULTS_DIR"):
        monkeypatch.setattr(cli, name, tmp_path / name)
    model, gateway = cli.fake_model(clock)
    model.model = QWEN
    path = result_path(cli.CHECK_DIR, QWEN)
    assert cli.run_conditions(model, gateway, path, "standard", ["healthy"], fake=True)
    assert [use[1] for use in cli.live_pacer(QWEN).day] == [5]
    before = path.read_bytes()

    def command(*arguments):
        monkeypatch.setattr(sys, "argv", ["witnesses", *arguments])
        cli.main()

    def no_fetch(url, headers):
        raise AssertionError("judged a check run")

    monkeypatch.setattr(cli, "settings", lambda *names: ["key", tracing.FAKE_DSN])
    monkeypatch.setattr(tracing, "init", lambda *args, **options: None)
    monkeypatch.setattr(cli, "http_fetch", no_fetch)
    capsys.readouterr()  # drop what the check run printed
    command("report")
    assert capsys.readouterr().out.startswith("No results")
    with pytest.raises(SystemExit) as exit_info:
        command("judge")
    assert exit_info.value.code == 0

    # The condition finished in the check is run again, into the experiment's own folder.
    pending = []
    monkeypatch.setattr(
        cli, "run_jobs", lambda model, path, jobs, *rest: pending.append((path, jobs)) or True
    )
    with pytest.raises(SystemExit):
        command("run", "--level", "standard", "--model", QWEN, "--conditions", "healthy")
    ((target, jobs),) = pending
    assert target == result_path(cli.RESULTS_DIR, QWEN)
    assert [label for label, _ in jobs] == ["standard/healthy"]
    assert path.read_bytes() == before and list(cli.CHECK_DIR.iterdir()) == [path]
