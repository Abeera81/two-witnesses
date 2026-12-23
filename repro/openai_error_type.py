"""Does Sentry's OpenAI integration set `error.type` on a failed chat span?

Self-contained: no network, no keys. Needs only `sentry-sdk` and `openai`:

    uv run python repro/openai_error_type.py
"""

import json

import httpx2  # installed with `openai`
import openai
import sentry_sdk
from sentry_sdk.integrations.openai import OpenAIIntegration
from sentry_sdk.transport import Transport


class MemoryTransport(Transport):
    """Keeps what the SDK would send."""

    def __init__(self):
        super().__init__()
        self.items = []

    def capture_envelope(self, envelope):
        self.items += envelope.items


def respond(request: httpx2.Request) -> httpx2.Response:
    status = int(json.loads(request.content)["messages"][0]["content"])
    return httpx2.Response(status, json={"error": {"message": f"mock {status}"}})


def main() -> None:
    transport = MemoryTransport()
    sentry_sdk.init(
        dsn="https://key@sentry.invalid/1",
        transport=transport,
        traces_sample_rate=1.0,
        server_name="localhost",  # keeps this computer's name out of the output
        release="repro",
        integrations=[OpenAIIntegration()],
    )
    client = openai.OpenAI(
        api_key="unused",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(respond)),
    )
    for status in (429, 400):
        with sentry_sdk.start_span(name=f"request answered with {status}"):
            try:
                client.chat.completions.create(
                    model="mock-model", messages=[{"role": "user", "content": str(status)}]
                )
            except openai.APIStatusError as error:
                print(f"raised for {status}: {type(error).__name__}")
    sentry_sdk.flush()

    print(f"\nsentry-sdk {sentry_sdk.VERSION}, openai {openai.__version__}")
    spans = [s for i in transport.items if i.type == "span" for s in i.payload.json["items"]]
    for span in spans:
        attributes = {key: value["value"] for key, value in span["attributes"].items()}
        if attributes.get("sentry.op") != "gen_ai.chat":
            continue
        print(f"\nspan {span['name']!r}: status={span['status']!r}")
        for key in sorted(attributes):
            print(f"  {key} = {attributes[key]!r}")
        print(f"  -> error.type present: {'error.type' in attributes}")
    print()
    for item in transport.items:
        if item.type == "event":
            exception = item.payload.json["exception"]["values"][-1]
            print(f"issue exception type: {exception['type']} ({exception['value']})")


if __name__ == "__main__":
    main()
