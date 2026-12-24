"""Everything the `improved` tracing level adds to `standard`.

It reports what a tool layer knows in normal operation, whatever the condition. An
attribute is always set; a message is captured only where a person should be alerted.
"""

import json

import sentry_sdk

# rule name -> title of the captured message
ALERTS = {
    "fallback_source": "Tool data came from a fallback source",
    "items_dropped": "Tool result was cut to fit a limit",
    "record_mismatch": "Tool returned a record for another key",
    "repeated_write": "One write call was executed more than once",
    "history_shrank": "Conversation history shrank between model calls",
}


class Improved:
    def __init__(self) -> None:
        self.history: list[int] = []
        self.alerted: set[str] = set()

    def tool_finished(self, span, call: dict) -> None:
        span.set_attribute("app.tool.attempts", call["attempts"])
        if call["writes"] is not None:
            span.set_attribute("app.tool.writes", call["writes"])
            self._alert_if(call["writes"] > 1, "repeated_write")
        if call["source"] is not None:
            matches = call["record"] == call["requested"]
            span.set_attribute("app.tool.source", call["source"])
            span.set_attribute("app.tool.items_dropped", call["items_dropped"])
            span.set_attribute("app.tool.record_check", "match" if matches else "mismatch")
            self._alert_if(call["source"] != "primary", "fallback_source")
            self._alert_if(call["items_dropped"] > 0, "items_dropped")
            self._alert_if(not matches, "record_mismatch")

    def before_model_call(self, agent_span, history_length: int) -> None:
        shrank = bool(self.history) and history_length <= self.history[-1]
        self.history.append(history_length)
        agent_span.set_attribute("app.agent.history_lengths", json.dumps(self.history))
        self._alert_if(shrank, "history_shrank")

    def _alert_if(self, problem: bool, rule: str) -> None:
        if problem and rule not in self.alerted:
            self.alerted.add(rule)
            sentry_sdk.capture_message(ALERTS[rule], level="warning", fingerprint=[rule])
