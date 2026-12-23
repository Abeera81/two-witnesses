import httpx2
import openai
import pytest

from hearsay.fake import completion
from hearsay.pacing import DAY_SECONDS, DailyLimitReached, Pacer

MESSAGES = [{"role": "user", "content": "hi"}]


def limited(retry_after):
    headers = {} if retry_after is None else {"retry-after": retry_after}
    return httpx2.Response(429, headers=headers, json={"error": {"message": "slow down"}})


def replies(*responses):
    queue = list(responses)
    return lambda request: queue.pop(0)


def test_nine_of_ten_requests_per_minute(make_model, clock):
    model = make_model(lambda request: completion("ok"))
    sent = []
    for _ in range(25):
        model.chat(MESSAGES)
        sent.append(clock.now())
    assert all(later - earlier >= 60 for earlier, later in zip(sent, sent[9:]))
    assert sent[-1] - sent[0] == pytest.approx(120)


def test_tokens_per_minute(clock):
    pacer = Pacer(clock)
    pacer.finish(pacer.start(500), 3_000)
    clock.sleep(10)
    pacer.finish(pacer.start(500), 4_500)
    assert pacer.delay(500) == 0
    assert pacer.delay(501) == pytest.approx(50)  # the first request has to expire
    assert pacer.delay(4_000) == pytest.approx(60)  # both have to
    assert pacer.delay(50_000) == pytest.approx(60)  # never waits forever


def test_retry_after_is_honoured(make_model, clock):
    model = make_model(replies(limited("7"), completion("ok")))
    assert model.chat(MESSAGES).content == "ok"
    assert clock.sleeps == [7]
    assert model.requests == 2


def test_missing_retry_after_uses_default(make_model, clock):
    make_model(replies(limited(None), completion("ok"))).chat(MESSAGES)
    assert clock.sleeps == [30]


def test_long_retry_after_means_daily_limit(make_model, clock):
    with pytest.raises(DailyLimitReached):
        make_model(replies(limited("4000"))).chat(MESSAGES)
    assert clock.sleeps == []


def test_endless_rate_limiting_stops(make_model):
    with pytest.raises(DailyLimitReached):
        make_model(lambda request: limited("1")).chat(MESSAGES)


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("on output tokens per minute (OTPM): Limit 1000, Requested 1292", "OTPM"),
        ("on input tokens per minute (ITPM): Limit 7000", "ITPM"),
        ("on requests per minute (RPM): Limit 10, Used 10", "RPM"),
        ("slow down", "unknown"),
    ],
)
def test_limit_type_is_counted(make_model, message, kind):
    refusal = httpx2.Response(429, json={"error": {"message": message}})
    model = make_model(replies(refusal, completion("ok")))
    start = model.usage()
    model.chat(MESSAGES)
    assert model.usage_since(start)["rate_limits"] == {kind: 1}


def test_other_errors_are_not_retried(make_model):
    model = make_model(replies(httpx2.Response(500, json={})))
    with pytest.raises(openai.InternalServerError):
        model.chat(MESSAGES)
    assert model.requests == 1


def test_daily_usage_includes_recent_history(clock):
    now = clock.now()
    pacer = Pacer(clock, [(now - DAY_SECONDS - 1, 50, 50_000), (now - 60, 20, 30_000)])
    pacer.finish(pacer.start(100), 1_000)
    assert pacer.remaining_today() == (79, 169_000)
