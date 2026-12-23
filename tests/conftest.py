import pytest
import sentry_sdk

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


@pytest.fixture
def transport():
    """Sentry configured as in a live run, but capturing instead of sending."""
    capturing = tracing.CapturingTransport()
    tracing.init(tracing.FAKE_DSN, "test", capturing)
    yield capturing
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)
