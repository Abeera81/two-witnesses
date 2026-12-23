"""Client-side pacing for Groq's free tier limits."""

import time
from collections import deque
from dataclasses import dataclass

SPARE_REQUESTS = 1  # a minute, kept free as a margin
REQUESTS_PER_DAY = 100
TOKENS_PER_DAY = 200_000
WINDOW_SECONDS = 60.0
DAY_SECONDS = 86_400.0


class Clock:
    """Real time. Tests substitute a fake with the same methods."""

    def now(self) -> float:
        return time.time()

    def perf(self) -> float:
        return time.perf_counter()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class DailyLimitReached(Exception):
    """The model's daily allowance is used up; resume later."""


@dataclass(frozen=True)
class Limits:
    """Limits per minute. None means the model has no separate limit of that kind."""

    requests: int = 10
    tokens: int = 8_000
    input: int | None = None
    output: int | None = None


MODEL_LIMITS = {"qwen/qwen3.8-27b": Limits(input=7_000, output=1_000)}


def limits_for(model: str) -> Limits:
    return MODEL_LIMITS.get(model, Limits())


@dataclass
class Request:
    time: float
    input: float
    output: float


class Pacer:
    """Tracks usage in rolling windows. `history` is earlier (time, requests, tokens) usage.

    Groq does not say how it counts the output of a request before it is written. Where a
    model has an output limit, a request is therefore charged the most it could write, and
    keeps that charge for the whole minute.
    """

    def __init__(
        self,
        clock: Clock,
        history: list[tuple[float, int, int]] = (),
        limits: Limits = Limits(),
    ):
        self.clock = clock
        self.limits = limits
        self.day: list[tuple[float, int, int]] = list(history)
        # A record says only when its run ended, so all its requests are taken to be that
        # recent, and to have used all the output a minute allows.
        self.minute: deque[Request] = deque(
            Request(time, tokens / requests, limits.output or 0)
            for time, requests, tokens in sorted(self.day)
            for _ in range(requests)
        )

    def delay(self, input_tokens: int, output_tokens: int = 0) -> float:
        """Seconds to wait before a request expected to use this many tokens."""
        now = self.clock.now()
        while self.minute and self.minute[0].time <= now - WINDOW_SECONDS:
            self.minute.popleft()
        waiting = list(self.minute)
        wait = 0.0
        while waiting and not self._fits(waiting, input_tokens, output_tokens):
            wait = waiting.pop(0).time + WINDOW_SECONDS - now
        return max(wait, 0.0)

    def _fits(self, others: list[Request], input_tokens: int, output_tokens: int) -> bool:
        limits = self.limits
        used_input = sum(request.input for request in others)
        used_output = sum(request.output for request in others)
        return (
            len(others) < limits.requests - SPARE_REQUESTS
            and used_input + used_output + input_tokens + output_tokens <= limits.tokens
            and (limits.input is None or used_input + input_tokens <= limits.input)
            and (limits.output is None or used_output + output_tokens <= limits.output)
        )

    def start(self, input_tokens: int, output_tokens: int = 0) -> Request:
        """Record a request as it is sent. Pass the result to `finish`."""
        request = Request(self.clock.now(), input_tokens, output_tokens)
        self.minute.append(request)
        return request

    def finish(self, request: Request, input_tokens: int, output_tokens: int = 0) -> None:
        """Replace the estimate with actual usage, as of now: the provider's window opens
        when a request arrives, which is some time after it was sent."""
        self.day.append((request.time, 1, input_tokens + output_tokens))
        request.time = self.clock.now()
        request.input = input_tokens
        if self.limits.output is None:
            request.output = output_tokens

    def remaining_today(self) -> tuple[int, int]:
        cutoff = self.clock.now() - DAY_SECONDS
        recent = [use for use in self.day if use[0] > cutoff]
        return (
            REQUESTS_PER_DAY - sum(use[1] for use in recent),
            TOKENS_PER_DAY - sum(use[2] for use in recent),
        )
