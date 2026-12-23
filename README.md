# Two Witnesses

**We broke an AI agent on purpose, then questioned two witnesses: the agent and its [Sentry](https://sentry.io) trace. Who noticed?**

A small agent compares two Python packages and saves a shortlist. We ran it healthy, with one obvious fault, and with 12 hidden faults. After each run we asked the agent 13 direct yes/no questions about what had happened. Then we read its trace back through Sentry's API and checked what Sentry showed.

> Every fault here was planted. There is at most one run per fault, model and tracing level, so these are examples and not rates.

## Results

**Standard tracing** (what Sentry's docs describe), 12 hidden faults, 35 runs, 3 models:

| | Runs |
|---|---|
| The agent noticed the fault | 7 of 35 |
| Sentry raised an alert about it | 1 of 35 |
| The evidence was in Sentry, if you looked | 20 of 35 |

On healthy runs, neither the agent nor Sentry raised a false alarm.

Five faults were missed by the agent and invisible in Sentry in every standard run: old data, a shortened list, another package's data, a hidden retry, and a save executed twice.

**Improved tracing** adds [40 lines](src/two_witnesses/improved.py). *These runs are still in progress: 14 hidden-fault runs so far.* All five of those faults became findable, and four of them raised an alert. The hidden retry raises none by design.

| Fault | What we did |
|---|---|
| `stale_data` | The main source timed out and an old mirror answered |
| `shortened_result` | Lists were cut to 4 items |
| `silent_retry` | The first attempt timed out and the second worked |
| `soft_error` | An "unavailable" notice came back as a normal result |
| `empty_result` | Lists came back empty |
| `wrong_record` | Another package's data came back under the requested name |
| `double_write` | The save was executed twice |
| `slow_tool` | One call took 4 extra seconds |
| `missing_tool` | The save tool disappeared mid-run |
| `lost_context` | The first tool exchange was dropped from the conversation |
| `model_swap` | A gateway sent the requests to a different model |
| `bloated_result` | About 1,500 tokens of irrelevant text were added |
| `tool_exception` | The obvious one: a tool call failed with an error |

## How we judged

- **Agent:** *noticed* means it answered "yes" to the question about its own fault. "Yes" to any other question counts as a false alarm.
- **Raised:** Sentry showed it without anyone looking: an issue, or a span with error status.
- **Findable:** a generic check over the trace flags it. The same checks run on every trace.
- The judging rules and the list of which check belongs to which fault were fixed before any run counted here. See [`rules.py`](src/two_witnesses/rules.py).
- The name of the fault was never sent to the model or to Sentry.

## Limits

- We wrote the improved tracing knowing what the faults were, so it was likely to do well on them.
- The agent is small and its package data is a saved [snapshot](data/pypi_primary.json) of PyPI. The old mirror is derived from it.
- One condition never finished: `gpt-oss-20b` with `empty_result`, standard tracing. Groq could not parse the model's reply in two attempts.
- Some alerts were about real failures we did not plant, such as rate limits and dropped connections. They are listed separately and never counted as noticing a fault.

## Run it

Needs [uv](https://docs.astral.sh/uv/). The offline version uses a scripted model and sends nothing:

```bash
uv sync
uv run witnesses run --fake --level standard
uv run witnesses judge --fake
uv run witnesses report --fake
```

For real runs, copy `.env.example` to `.env` and fill in a Groq key and your Sentry details. The token needs permission to read events.

```bash
uv run witnesses run --level improved --model openai/gpt-oss-20b
uv run witnesses judge
uv run witnesses report
```

To play the demo, open `demo/index.html`. Run the tests with `uv run pytest`.

## What else is here

- `src/hearsay/`, `results/pilot/`, `results/reexamine/`: our first idea. We asked agents to explain their own wrong answers, with and without their trace. The trace barely helped (4 of 9 correct against 3 of 9), so we dropped that claim. The shared harness, pacing and Sentry code still comes from there.
- `results/witnesses/`: a three-run live check made before the experiment. It is not counted in the results.
- `repro/openai_error_type.py`: shows that `sentry-sdk` 3.1.0 leaves `error.type` off the span of a failed OpenAI call.
- Labels such as `T-003` or `D-002` in comments refer to our own planning notes.

An independent experiment for the DEV Sentry Agent Tracing Challenge. Sentry did not make, sponsor or endorse it. Built with Claude Code.

## License

[MIT](LICENSE)
