"""Paced access to a chat model through the OpenAI SDK."""

import json
import re
from collections import Counter

import openai

from hearsay.pacing import DailyLimitReached, Pacer
from hearsay.tracing import span

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
MAX_COMPLETION_TOKENS = 2_048
EXPECTED_COMPLETION_TOKENS = 500
DEFAULT_RETRY_AFTER = 30.0
# Per-minute limits clear within a minute or so; a longer wait means the daily limit.
MAX_RETRY_AFTER = 180.0
MAX_RATE_LIMIT_RETRIES = 5
# Groq's 400 responses that blame the model's output rather than the request.
MODEL_OUTPUT_ERRORS = ("parsing failed", "not in request.tools")


def groq_client(api_key: str, http_client=None) -> openai.OpenAI:
    return openai.OpenAI(
        api_key=api_key,
        base_url=GROQ_BASE_URL,
        max_retries=0,
        timeout=60.0,
        http_client=http_client,
    )


def _retry_after(error: openai.RateLimitError) -> float:
    try:
        return max(float(error.response.headers["retry-after"]), 0.0)
    except (KeyError, ValueError):
        return DEFAULT_RETRY_AFTER


def _limit_type(error: openai.RateLimitError) -> str:
    """Which limit was hit, such as RPM or OTPM."""
    found = re.search(r"\b([RT]P[MD]|[IO]TP[MD])\b", str(error))
    return found.group(1) if found else "unknown"


class ChatModel:
    max_completion_tokens = MAX_COMPLETION_TOKENS
    # Seconds to wait before each repeat of a request whose connection failed.
    connection_retry_delays: tuple[float, ...] = ()

    def __init__(self, client: openai.OpenAI, model: str, pacer: Pacer):
        self.client = client
        self.model = model
        self.pacer = pacer
        self.requests = 0
        self.tokens = 0
        self.seconds = 0.0  # spent on requests, without rate-limit pauses
        self.output_retries: list[dict] = []
        self.finish_reasons: list[str | None] = []  # of every reply received
        self.rate_limits: list[str] = []  # the limit type of every 429
        self.connection_errors = 0

    def usage(self) -> tuple:
        """A mark to pass to `usage_since`."""
        return (
            self.requests,
            self.tokens,
            self.seconds,
            len(self.output_retries),
            len(self.finish_reasons),
            len(self.rate_limits),
        )

    def usage_since(self, mark: tuple) -> dict:
        """The usage fields of a result record."""
        requests, tokens, seconds, retries, replies, limits = mark
        return {
            "requests": self.requests - requests,
            "tokens": self.tokens - tokens,
            "model_seconds": round(self.seconds - seconds, 3),
            "output_retries": self.output_retries[retries:],
            "finish_reasons": self.finish_reasons[replies:],
            "rate_limits": dict(Counter(self.rate_limits[limits:])),
            "finished_at": self.pacer.clock.now(),
        }

    def _pause(self, seconds: float) -> None:
        if seconds > 0:
            # Shown in the trace so a rate-limit wait is not mistaken for model latency.
            with span("wait for rate limit", "hearsay.pacing"):
                self.pacer.clock.sleep(seconds)

    def chat(self, messages: list[dict], tools: list[dict] | None = None):
        """Return the assistant message.

        A request rejected because of the model's own output is sent once more, unchanged.
        """
        try:
            return self._send(messages, tools)
        except openai.BadRequestError as error:
            if not any(text in str(error).lower() for text in MODEL_OUTPUT_ERRORS):
                raise
            self.output_retries.append({"request": self.requests, "error": str(error)})
            self._mark_retry()
            return self._send(messages, tools)

    def _mark_retry(self) -> None:
        # Sits between the failed chat span and the repeated one.
        with span("retry model call", "hearsay.model_retry", error__type="invalid_model_output"):
            pass

    def _create(self, messages: list[dict], options: dict):
        started = self.pacer.clock.perf()
        try:
            return self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=0,
                max_completion_tokens=self.max_completion_tokens,
                **options,
            )
        finally:
            self.seconds += self.pacer.clock.perf() - started

    def _send(self, messages: list[dict], tools: list[dict] | None):
        """Send a request, waiting as needed to respect rate limits."""
        options = {"tools": tools} if tools else {}
        # The densest saved prompts have about 2.9 characters a token; 2.5 leaves a margin.
        prompt = len(json.dumps([messages, tools or []])) * 2 // 5
        reply = self._expected_output()
        refusals = 0
        retry_delays = iter(self.connection_retry_delays)
        while refusals <= MAX_RATE_LIMIT_RETRIES:
            self._pause(self.pacer.delay(prompt, reply))
            request = self.pacer.start(prompt, reply)
            used = (0, 0)
            self.requests += 1
            try:
                response = self._create(messages, options)
                usage = response.usage
                used = (usage.prompt_tokens, usage.completion_tokens) if usage else (prompt, reply)
                self.tokens += sum(used)
                self.finish_reasons.append(response.choices[0].finish_reason)
                return response.choices[0].message
            except openai.RateLimitError as error:
                refusals += 1
                self.rate_limits.append(_limit_type(error))
                wait = _retry_after(error)
                if wait > MAX_RETRY_AFTER:
                    raise DailyLimitReached(f"provider asked to retry after {wait:.0f}s") from error
            except openai.APIConnectionError:  # includes timeouts
                self.connection_errors += 1
                # The provider may have received it, so the pacer keeps the estimate.
                used = (prompt, reply)
                wait = next(retry_delays, None)
                if wait is None:
                    raise
            finally:
                self.pacer.finish(request, *used)
            self._pause(wait)
        raise DailyLimitReached(f"still rate limited after {MAX_RATE_LIMIT_RETRIES} retries")

    def _expected_output(self) -> int:
        """Tokens to set aside for a reply: all it may use, if output is limited."""
        if self.pacer.limits.output is None:
            return EXPECTED_COMPLETION_TOKENS
        return self.max_completion_tokens
