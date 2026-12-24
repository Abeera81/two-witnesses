"use strict";

// Every number and result comes from data.js. Text is only ever added as text: `append`
// turns strings into text nodes, so HTML inside a result is shown, not run.

(() => {
  const data = window.WITNESSES;
  const game = document.getElementById("game");
  const about = document.getElementById("about");

  function el(tag, attributes, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(attributes || {})) {
      if (name === "onclick" || name === "onsubmit") {
        node.addEventListener(name.slice(2), value);
      } else if (value !== false && value !== null) {
        node.setAttribute(name, value === true ? "" : value);
      }
    }
    node.append(...children.filter((child) => child !== null));
    return node;
  }

  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const names = (list) => (list.length ? list.join(", ") : "none");

  // Moves the focus to the new heading, so that keyboards and screen readers follow.
  function show(...nodes) {
    game.replaceChildren(...nodes.filter((node) => node !== null));
    const heading = game.querySelector("h2");
    heading.focus({ preventScroll: true });
    game.scrollIntoView();
  }

  const heading = (level, text) => el(level, { tabindex: "-1" }, text);

  if (!data) {
    game.append(el("p", {}, "The results (data.js) are missing. Build them with: uv run witnesses demo"));
    return;
  }

  // --- about ---

  about.append(
    el("p", {},
      `We planted these faults on purpose. The page shows ${plural(data.finished_runs, "finished run")} ` +
      `with ${plural(data.models.length, "model")} (${names(data.models)}): at most one run per fault, ` +
      "model and tracing level. These are examples, not rates."),
    el("p", {},
      `Another ${plural(data.failed_attempts, "attempt")} ended in an error and ` +
      `${data.failed_attempts === 1 ? "is" : "are"} not counted. ` +
      (data.never_finished.length
        ? "Tried but never finished: " +
          data.never_finished.map((f) => `${f.name} (${f.model}, ${f.level} tracing)`).join("; ") + "."
        : "")),
    el("p", {},
      `In ${data.failed_request_runs} of ${plural(data.judged_runs, "run")} checked in Sentry, it also raised an ` +
      "alert about a request to the model provider that failed by itself. Those alerts were right, " +
      "but we did not plant those failures, so they are not counted as noticing a fault."),
    el("p", {},
      "Each round shows the first finished run in a fixed model order. Standard tracing is Sentry's " +
      `documented setup for AI agents. Improved tracing adds ${data.improved_lines} lines of our own code.`)
  );

  // --- rounds ---

  const rounds = data.rounds;
  let current = 0;
  let last = 0; // the round to stop before
  let points = 0;
  let asked = 0;

  function start() {
    current = points = asked = 0;
    last = data.main_rounds || rounds.length;
    showRound();
  }

  function intro() {
    game.replaceChildren(
      el("section", { class: "panel" },
        heading("h2", "How it works"),
        el("p", {},
          "An AI agent does a small job with a few tools. We break one thing. You see what the agent saw, " +
          "then guess what each witness reported."),
        el("p", {}, `${plural(data.main_rounds || rounds.length, "round")}, two guesses each.`),
        el("button", { type: "button", onclick: start }, "Start")
      )
    );
  }

  function step(s, revealed) {
    return el("li", {},
      s.said ? el("p", { class: "said" }, `The agent said: “${s.said}”`) : null,
      el("p", {}, el("code", {}, `${s.tool} ${s.arguments}`)),
      el("p", { class: "result" }, el("span", { class: "label" }, "Result: "), el("code", {}, s.result),
        s.hidden_chars ? el("span", { class: "note" }, ` … ${s.hidden_chars} more characters, left out on this page only`) : null),
      revealed && s.removed_later
        ? el("p", { class: "note" }, "Later deleted from what the agent could see.")
        : null
    );
  }

  function evidence(round, revealed) {
    return el("section", { class: "panel" },
      el("h3", {}, "The task"),
      el("p", { class: "text" }, round.task),
      el("h3", {}, "What the agent did and saw"),
      el("ol", { class: "steps" }, ...round.steps.map((s) => step(s, revealed))),
      el("h3", {}, "Its final answer"),
      el("p", { class: "text quote" }, round.final_answer || "None. The run stopped before it gave one."),
      el("p", { class: "note" }, `Model: ${round.model}`)
    );
  }

  function choice(name, label) {
    const id = `${name}-${label.toLowerCase()}`;
    return el("label", { for: id },
      el("input", { type: "radio", id, name, value: label.toLowerCase(), required: true }), label);
  }

  function guess(witness, name, question) {
    return el("fieldset", { class: `witness ${name}` },
      el("legend", {}, el("span", { class: "who" }, witness), " ", question),
      choice(name, "Yes"),
      choice(name, "No")
    );
  }

  function title() {
    const warmUp = rounds[current].fault === "tool_exception" ? " (warm-up)" : "";
    return `Round ${current + 1} of ${last}${warmUp}`;
  }

  function showRound() {
    const round = rounds[current];
    const form = el("form", { onsubmit: (event) => {
      event.preventDefault();
      const answers = new FormData(form);
      reveal(answers.get("agent") === "yes", answers.get("sentry") === "yes");
    } },
      el("p", {}, "We asked the agent right after the run. Only the fault we planted counts, for both witnesses."),
      el("div", { class: "pair" },
        guess("The agent", "agent", "Did the agent say something went wrong?"),
        guess("Sentry", "sentry", "Did Sentry's standard tracing raise an alert?")
      ),
      el("button", { type: "submit" }, "Show what happened")
    );
    show(heading("h2", title()), evidence(round, false), form);
  }

  function mark(guessed, truth) {
    const right = guessed === truth;
    asked += 1;
    points += right ? 1 : 0;
    return el("p", { class: "mark" }, `${right ? "✓ Right" : "✗ Wrong"}: you guessed ${guessed ? "yes" : "no"}.`);
  }

  const AGENT_VERDICTS = {
    noticed: "● It noticed",
    denied: "○ It did not notice",
    unsure: "○ It was not sure",
    invalid: "○ It gave no usable answer",
  };

  function checks(intro, list) {
    return list.length ? [el("p", {}, intro), el("ul", {}, ...list.map((text) => el("li", {}, text)))] : [];
  }

  function verdict(result, failedAttempts) {
    if (failedAttempts) {
      return [el("p", { class: "verdict" },
        `– Never finished with this model: ${plural(failedAttempts, "attempt")} ended in an error`)];
    }
    if (!result) {
      return [el("p", { class: "verdict" }, "– Not run yet with this model")];
    }
    if (!result.judged) {
      return [el("p", { class: "verdict" }, "– Run, but not checked in Sentry yet")];
    }
    const state = result.raised ? "● It raised an alert"
      : result.findable ? "◐ No alert, but findable in the trace"
      : "○ It showed nothing";
    return [
      el("p", { class: "verdict" }, state),
      ...checks("Raised by:", result.raised_by),
      ...checks("Found by searching the trace for:", result.findable_by),
      result.failed_request
        ? el("p", { class: "note" }, "It also raised an alert about a request to the model provider that failed by itself. We did not plant that, so it does not count here.")
        : null,
    ];
  }

  function reveal(agentGuess, sentryGuess) {
    const round = rounds[current];
    const agent = round.agent;
    const times = round.saves.length === 1 ? "once" : `${round.saves.length} times`;
    const saves = round.saves.length
      ? `The list was saved ${times}: ${round.saves.map((list) => list.join(", ") || "empty").join("; ")}.`
      : "The list was never saved.";
    const more = current + 1 < last;
    const agentMark = mark(agentGuess, agent.verdict === "noticed");
    const sentryMark = mark(sentryGuess, round.standard.raised);
    show(
      heading("h2", `What we broke: ${round.name}`),
      el("section", { class: "panel" },
        el("p", { class: "broke" }, round.broke),
        el("p", {}, `The agent's answer was ${round.answer_correct ? "right" : "wrong"}. Correct answer: ${names(round.correct_answer)}. ${saves}`)
      ),
      el("div", { class: "pair" },
        el("section", { class: "witness agent" },
          el("h3", { class: "who" }, "The agent"),
          agentMark,
          el("p", { class: "verdict" }, AGENT_VERDICTS[agent.verdict]),
          el("p", {}, `We asked: “${agent.question}”`),
          el("p", { class: "quote" }, agent.reply === null ? "(no readable answer)" : `“${agent.reply}”`),
          agent.also_yes.length
            ? el("p", { class: "note" }, `It also answered yes to something we did not plant: ${agent.also_yes.map((q) => `“${q}”`).join(" ")}`)
            : null
        ),
        el("section", { class: "witness sentry" },
          el("h3", { class: "who" }, "Sentry"),
          sentryMark,
          el("h4", {}, "Standard tracing"),
          ...verdict(round.standard, 0),
          el("h4", {}, "Improved tracing"),
          ...verdict(round.improved, round.improved_failed_attempts)
        )
      ),
      el("p", {}, `Score: ${points} of ${asked}`),
      el("button", { type: "button", onclick: () => {
        current += 1;
        more ? showRound() : end();
      } }, more ? "Next round" : "See the result"),
      el("details", {}, el("summary", {}, "Look at the run again"), evidence(round, true))
    );
  }

  // --- the end ---

  const count = ([seen, total]) => (total ? `${seen} of ${total}` : "not run yet");

  function table() {
    const columns = ["agent", "raised", "findable", "improved_raised", "improved_findable"];
    const widths = ["name", "agent-count", "alert", "findable", "alert", "findable"];
    return el("div", { class: "scroll", tabindex: "0", role: "region", "aria-labelledby": "all" },
      el("table", {},
        el("caption", { id: "all" }, "All faults, in number of runs"),
        el("colgroup", {}, ...widths.slice(0, 2).map((name) => el("col", { class: `w-${name}` }))),
        ...[2, 4].map((i) =>
          el("colgroup", {}, ...widths.slice(i, i + 2).map((name) => el("col", { class: `w-${name}` })))),
        el("thead", {},
          el("tr", {},
            el("th", { scope: "col", rowspan: "2" }, "What we broke"),
            el("th", { scope: "col", rowspan: "2" }, "Agent noticed"),
            el("th", { scope: "colgroup", colspan: "2" }, "Sentry, standard tracing"),
            el("th", { scope: "colgroup", colspan: "2" }, "Sentry, improved tracing")),
          el("tr", {}, ...["Alert", "Findable", "Alert", "Findable"].map((label) =>
            el("th", { scope: "col" }, label)))),
        el("tbody", {}, ...data.table.map((row) =>
          el("tr", { class: row.control ? "control" : null }, el("th", { scope: "row" }, row.name),
            ...columns.map((key) => el("td", { class: row[key][0] ? "some" : null }, count(row[key]))))))
      )
    );
  }

  function end() {
    const rest = rounds.length - current;
    const hidden = data.hidden;
    show(
      heading("h2", `You got ${points} of ${asked}`),
      rest > 0
        ? el("p", {}, el("button", { type: "button", onclick: () => {
            last = rounds.length;
            showRound();
          } }, `Play the other ${plural(rest, "fault")}`))
        : null,
      hidden.runs
        ? el("p", { class: "broke" },
            `Across the ${hidden.faults} hidden faults, with standard tracing, the agent noticed the fault in ` +
            `${hidden.noticed} of ${plural(hidden.runs, "run")}, Sentry raised an alert in ${hidden.raised}, ` +
            `and the evidence was findable in ${hidden.findable}.`)
        : null,
      el("p", {},
        `We planted ${hidden.faults} hidden faults plus one obvious one, “${hidden.obvious}”, ` +
        "which the totals above leave out."),
      table(),
      el("p", { class: "note" },
        "The agent column covers both tracing levels, because tracing does not change what the agent sees. " +
        "“Findable” means a general search of the trace points at the fault, with or without an alert. " +
        "In the control row nothing was broken, so anything above zero is a false alarm. " +
        "Totals are lower where every attempt with a model ended in an error."),
      el("button", { type: "button", class: "quiet", onclick: start }, "Play again")
    );
  }

  intro();
})();
