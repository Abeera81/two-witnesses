"""Sentry setup and span helpers.

The injected fault's name must never reach Sentry: it belongs in the local ledger only.
That is why stack-frame variables and source context are switched off below.
"""

import json

import sentry_sdk
from sentry_sdk.integrations.httpx2 import Httpx2Integration
from sentry_sdk.integrations.openai import OpenAIIntegration
from sentry_sdk.integrations.stdlib import StdlibIntegration
from sentry_sdk.transport import Transport

FAKE_DSN = "https://fake@sentry.invalid/1"


class CapturingTransport(Transport):
    """Keeps envelopes in memory and sends nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.envelopes: list = []

    def capture_envelope(self, envelope) -> None:
        self.envelopes.append(envelope)

    def spans(self) -> list[dict]:
        """Captured spans, with attributes flattened to plain values."""
        return [
            {**item, "attributes": {k: v["value"] for k, v in item["attributes"].items()}}
            for envelope in self.envelopes
            for envelope_item in envelope.items
            if envelope_item.type == "span"
            for item in envelope_item.payload.json["items"]
        ]


def init(
    dsn: str, environment: str, transport: Transport | None = None, server_name: str = "hearsay"
) -> None:
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        transport=transport,
        traces_sample_rate=1.0,
        server_name=server_name,  # instead of this machine's host name
        integrations=[OpenAIIntegration()],
        # Model calls already have a chat span, reading a trace back should not create new
        # traces, and trace headers should not go to Groq.
        disabled_integrations=[Httpx2Integration(), StdlibIntegration()],
        trace_propagation_targets=[],
        data_collection={"stack_frame_variables": False, "frame_context_lines": 0},
    )


def span(name: str, op: str, **attributes):
    """Start a span. Attribute names use `__` for `.`; None values are left out."""
    values = {key.replace("__", "."): value for key, value in attributes.items()}
    return sentry_sdk.start_span(
        name=name,
        attributes={"sentry.op": op, **{k: v for k, v in values.items() if v is not None}},
    )


def agent_span(agent: str, model: str, prompt: str):
    return span(
        f"invoke_agent {agent}",
        "gen_ai.invoke_agent",
        gen_ai__operation__name="invoke_agent",
        gen_ai__agent__name=agent,
        gen_ai__request__model=model,
        gen_ai__input__messages=_messages("user", prompt),
    )


def set_agent_output(agent, text: str | None) -> None:
    agent.set_attribute("gen_ai.output.messages", _messages("assistant", text or ""))


def _messages(role: str, text: str) -> str:
    return json.dumps([{"role": role, "parts": [{"type": "text", "content": text}]}])
