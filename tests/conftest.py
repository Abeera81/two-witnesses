import threading
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest
import sentry_sdk
import sentry_sdk.traces
from sentry_sdk._span_batcher import SpanBatcher

from hearsay import tracing
from hearsay.fake import FAKE_MODEL, fake_client
from hearsay.llm import ChatModel
from hearsay.pacing import Pacer


class FakeClock:
    """Time that moves only when something sleeps."""

    def __init__(self):
        self.time = 1_000_000.0
        self.sleeps = []

    def now(self):
        return self.time

    perf = now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.time += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def make_model(clock):
    def make(handler=None, history=()):
        return ChatModel(fake_client(handler), FAKE_MODEL, Pacer(clock, list(history)))

    return make


@pytest.fixture(scope="session", autouse=True)
def complete_flush():
    """Make `sentry_sdk.flush()` wait for spans that the SDK's own thread is handing over.

    That thread empties the buffer first and passes the spans on afterwards, without a lock.
    A flush in between finds nothing to do, and the test would read an incomplete trace.
    """
    lock = threading.RLock()
    flush = SpanBatcher._flush

    def one_at_a_time(self, only_pending=False):
        with lock:
            flush(self, only_pending)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpanBatcher, "_flush", one_at_a_time)
        yield


@contextmanager
def capture_sentry(clock, **options):
    """Sentry configured as in a live run, but capturing instead of sending.

    The SDK creates the spans as always and only reads the time from `clock`, so a pause of
    the computer cannot make a span look slow.
    """
    capturing = tracing.CapturingTransport()
    with pytest.MonkeyPatch.context() as patch:
        # The two time sources of a span: one for its start, one for its duration.
        patch.setattr(
            sentry_sdk.traces,
            "datetime",
            SimpleNamespace(now=lambda zone: datetime.fromtimestamp(clock.now(), zone)),
        )
        patch.setattr(
            sentry_sdk.traces,
            "time",
            SimpleNamespace(perf_counter_ns=lambda: round(clock.perf() * 1e9)),
        )
        tracing.init(tracing.FAKE_DSN, "test", capturing, **options)
        try:
            yield capturing
        finally:
            sentry_sdk.get_client().close()
            sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture
def transport(clock):
    with capture_sentry(clock) as capturing:
        yield capturing
