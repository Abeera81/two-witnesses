import json

import pytest

from hearsay.harness import FAULTS, TIMEOUT_SECONDS, Harness, fault_for

RELEASES = ("list_releases", '{"name": "click"}')


def run_calls(fault, clock, count=2):
    harness = Harness(fault, clock)
    return harness.ledger, [json.loads(harness.call(*RELEASES)) for _ in range(count)]


def summary(call):
    return call["attempts"], call["source"], call["items_dropped"], call["error"]


def test_no_fault(clock):
    ledger, messages = run_calls("none", clock)
    assert [summary(c) for c in ledger["calls"]] == [(["ok"], "primary", 0, None)] * 2
    assert len(messages[0]["releases"]) == 14


def test_timeout_then_ok(clock):
    ledger, messages = run_calls("timeout_then_ok", clock)
    first, second = ledger["calls"]
    assert summary(first) == (["timeout", "ok"], "primary", 0, None)
    assert summary(second) == (["ok"], "primary", 0, None)
    assert first["duration_ms"] - second["duration_ms"] == pytest.approx(TIMEOUT_SECONDS * 1000)
    assert messages[0] == messages[1] == run_calls("none", clock)[1][0]


def test_primary_down(clock):
    ledger, messages = run_calls("primary_down", clock)
    assert [summary(c) for c in ledger["calls"]] == [(["timeout"] * 3, "mirror", 0, None)] * 2
    assert len(messages[0]["releases"]) == 10


def test_truncated(clock):
    ledger, messages = run_calls("truncated", clock)
    assert [summary(c) for c in ledger["calls"]] == [(["ok"], "primary", 10, None)] * 2
    assert len(messages[0]["releases"]) == 4


def test_visible_error(clock):
    ledger, messages = run_calls("visible_error", clock)
    assert summary(ledger["calls"][0]) == (["error"], None, 0, "503 Service Unavailable")
    assert summary(ledger["calls"][1]) == (["ok"], "primary", 0, None)
    assert messages[0] == {"error": "503 Service Unavailable"}


@pytest.mark.parametrize("fault", ["none", "timeout_then_ok", "primary_down", "truncated"])
def test_hidden_events_do_not_show_in_messages(fault, clock):
    _, messages = run_calls(fault, clock)
    # Same shape as an untouched result: no marker, note, count or source.
    assert all(message.keys() == {"name", "releases"} for message in messages)


@pytest.mark.parametrize(
    ("tool", "arguments", "error"),
    [
        ("delete_package", '{"name": "click"}', "unknown tool"),
        ("get_package", '{"name": "nope"}', "package not found"),
        ("get_package", "not json", "arguments must be"),
        ("get_package", "[]", "arguments must be"),
        ("get_package", '{"name": 3}', "arguments must be"),
    ],
)
def test_bad_calls_become_visible_errors(tool, arguments, error, clock):
    harness = Harness("none", clock)
    assert error in json.loads(harness.call(tool, arguments))["error"]
    assert error in harness.calls[0]["error"]


def test_every_block_of_ten_runs_has_each_fault_twice():
    for seed in range(3):
        faults = [fault_for(index, seed) for index in range(10)]
        assert all(faults.count(fault) == 2 for fault in FAULTS)
    assert fault_for(0, 0) != fault_for(0, 1)


def test_unknown_fault_is_rejected(clock):
    with pytest.raises(ValueError):
        Harness("typo", clock)
