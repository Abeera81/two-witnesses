"use strict";

// Every number and result comes from data.js. Text is only ever added as text: `append`
// turns strings into text nodes, so HTML inside a result is shown, not run.

(() => {
  const CODE = "https://github.com/Abeera81/two-witnesses";
  const SVG = "http://www.w3.org/2000/svg";

  const data = window.WITNESSES;
  const game = document.getElementById("game");
  const about = document.getElementById("about");

  // --- building blocks ---

  function fill(node, attributes, children) {
    for (const [name, value] of Object.entries(attributes)) {
      if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
      else if (value !== null) node.setAttribute(name, value);
    }
    node.append(...children.filter((child) => child !== null));
    return node;
  }

  const el = (tag, attributes, ...children) => fill(document.createElement(tag), attributes, children);
  const svg = (tag, attributes, ...children) => fill(document.createElementNS(SVG, tag), attributes, children);

  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const names = (list) => (list.length ? list.join(", ") : "none");

  const button = (label, onclick, style = "") =>
    el("button", { type: "button", class: `button ${style}`, onclick }, label);

  const heading = (...children) => el("h2", { tabindex: "-1" }, ...children);

  // Shows a new screen and moves the focus to its heading, so that keyboards and screen
  // readers follow.
  function show(...nodes) {
    game.replaceChildren(...nodes);
    game.querySelector("h2").focus({ preventScroll: true });
    game.scrollIntoView();
  }

  // The marks of the post: solid = noticed or alert, half = only in the trace, empty = missed.
  // They are hidden from screen readers: words beside them always say the same.
  function dot(kind) {
    return svg("svg", { class: `dot ${kind}`, viewBox: "0 0 20 20", "aria-hidden": "true" },
      svg("circle", { cx: 10, cy: 10, r: 8.75 }),
      kind === "half" ? svg("path", { d: "M10 1.25a8.75 8.75 0 0 0 0 17.5z" }) : null);
  }

  // The agent speaks for itself; a trace is a set of timed bars.
  const ICONS = {
    agent: "M4 5h24v17H15l-7 6v-6H4z",
    sentry: "M3 5h26v5H3zM8 13.5h13v5H8zM15 22h14v5H15z",
  };
  const icon = (witness) =>
    svg("svg", { class: "icon", viewBox: "0 0 32 32", "aria-hidden": "true" }, svg("path", { d: ICONS[witness] }));

  if (!data) {
    game.append(el("p", { class: "problem" },
      "The results (data.js) are missing. Build them with: uv run witnesses demo"));
    return;
  }

  // --- about ---

  function neverFinished() {
    if (!data.never_finished.length) return "";
    const list = data.never_finished.map((f) => `${f.name} (${f.model}, ${f.level} tracing)`);
    return `Tried but never finished: ${list.join("; ")}.`;
  }

  about.append(
    el("p", {},
      `I planted these faults on purpose. The page shows ${plural(data.finished_runs, "finished run")} ` +
      `with ${plural(data.models.length, "model")} (${names(data.models)}): at most one run per fault, ` +
      "model and tracing level. These are examples, not rates."),
    el("p", {},
      `Another ${plural(data.failed_attempts, "attempt")} ended in an error and ` +
      `${data.failed_attempts === 1 ? "is" : "are"} not counted. ${neverFinished()}`),
    el("p", {},
      `In ${data.failed_request_runs} of ${plural(data.judged_runs, "run")} checked in Sentry, it also raised an ` +
      "alert about a request to the model provider that failed by itself. Those alerts were right, " +
      "but I did not plant those failures, so they are not counted as noticing a fault."),
    el("p", {},
      "Each round shows the first finished run in a fixed model order. Standard tracing is Sentry's " +
      `documented setup for AI agents. Improved tracing adds ${data.improved_lines} lines of my own code.`)
  );

  // --- the state of the game ---

  const rounds = data.rounds;
  const mainRounds = data.main_rounds || rounds.length;
  let current = 0;
  let last = 0; // the round to stop before
  let points = 0;
  let asked = 0;

  function start() {
    current = points = asked = 0;
    last = mainRounds;
    showRound();
  }

  function score(guessed, truth) {
    const right = guessed === truth;
    asked += 1;
    points += right ? 1 : 0;
    return right;
  }

  // --- intro ---

  const introWitness = (witness, name, text) =>
    el("li", {}, icon(witness), el("div", {}, el("strong", {}, name), el("p", {}, text)));

  function intro() {
    game.replaceChildren(
      el("section", { class: "intro" }, el("div", { class: "wide" },
        el("h1", {}, "Two Witnesses"),
        el("p", { class: "line" }, "I broke an AI agent on purpose. Can you tell who noticed?"),
        el("ul", { class: "witnesses" },
          introWitness("agent", "The agent", "Right after the run, I ask it whether something went wrong."),
          introWitness("sentry", "Sentry", "It recorded a trace of the run. Did it raise an alert?")),
        el("div", { class: "actions" },
          button("Start", start, "light"),
          el("p", {}, `${plural(mainRounds, "round")}, about a minute`)),
        el("p", { class: "how" },
          "The agent does a small job with a few tools. I break one thing. You see what the agent saw, " +
          "then guess what each witness reported.")
      ))
    );
  }

  // --- the bar at the top ---

  function progress() {
    const step = (i) => (i < current ? "done" : i === current ? "current" : null);
    return el("ol", { class: "progress", "aria-hidden": "true" },
      ...Array.from({ length: last }, (_, i) => el("li", { class: step(i) })));
  }

  function topBar(title) {
    return el("header", {}, el("div", { class: "wide" },
      el("h1", {}, "Two Witnesses"),
      title,
      progress(),
      el("p", { class: "score" }, "Score ", el("strong", {}, String(points)), asked ? ` of ${asked}` : null)));
  }

  function roundTitle() {
    const warmUp = rounds[current].fault === "tool_exception" ? " (warm-up)" : "";
    return `Round ${current + 1} of ${last}${warmUp}`;
  }

  // --- reading the tool calls ---

  function parse(text) {
    try {
      return JSON.parse(text);
    } catch {
      return null;
    }
  }

  const isText = (value) => typeof value === "string";
  const isTextList = (value) => Array.isArray(value) && value.every(isText);
  const RELEASE = /^(\S+) (\d{4}-\d{2}-\d{2})$/;

  // The known results, by their exact keys. A result with one key more or less, or with an
  // unexpected value, is not read here, so that nothing is left out without saying so.
  const READERS = new Map([
    ["dependencies,license,name,requires_python", (r) =>
      isText(r.license) && isText(r.requires_python) && isTextList(r.dependencies)
        ? values([["License", r.license], ["Python", r.requires_python], ["Dependencies", dependencies(r.dependencies)]])
        : null],
    ["name,releases", (r) =>
      isTextList(r.releases) && r.releases.every((text) => RELEASE.test(text))
        ? values([["Releases", releases(r.releases)]])
        : null],
    ["error", (r) => (isText(r.error) ? message("Error", r.error) : null)],
    ["message", (r) => (isText(r.message) ? message("Message", r.message) : null)],
    ["count,status", (r) =>
      r.status === "saved" && Number.isInteger(r.count)
        ? message("Reply", `saved, ${plural(r.count, "package")}`)
        : null],
  ]);

  // The result as labelled values, or null if it must be shown as it is.
  function readable(text) {
    const result = parse(text);
    if (result === null || typeof result !== "object") return null;
    const reader = READERS.get(Object.keys(result).sort().join());
    return reader ? reader(result) : null;
  }

  function values(pairs) {
    return el("dl", { class: "values" }, ...pairs.map(([label, value]) =>
      el("div", {}, el("dt", {}, label), el("dd", {}, value))));
  }

  const message = (label, text) => el("p", { class: "message" }, el("strong", {}, `${label}: `), text);

  const dependencies = (list) =>
    list.length ? el("span", {}, `${list.length} `, el("small", {}, `(${list.join(", ")})`)) : "none";

  function releases(list) {
    if (!list.length) return "none";
    const items = list.map((text) => RELEASE.exec(text).slice(1));
    const newest = items.map(([, date]) => date).sort().at(-1);
    return el("ul", { class: "chips" }, ...items.map(([version, date]) =>
      el("li", { class: date === newest ? "newest" : null },
        el("strong", {}, version), ` ${date}`,
        date === newest ? el("span", { class: "label" }, " (newest)") : null)));
  }

  // What a step did, in plain words.
  function action(s) {
    const { name, names: list } = parse(s.arguments) || {};
    if (s.tool === "get_package" && isText(name)) return `Looked up ${name}`;
    if (s.tool === "list_releases" && isText(name)) return `Listed releases of ${name}`;
    if (s.tool === "save_shortlist" && isTextList(list)) {
      const saved = (parse(s.result) || {}).status === "saved";
      return `${saved ? "Saved" : "Tried to save"}: ${list.length ? names(list) : "an empty list"}`;
    }
    return `Called ${s.tool}`;
  }

  // --- the evidence ---

  function rawResult(s) {
    return el("p", { class: "raw" }, el("code", {}, s.result),
      s.hidden_chars
        ? el("span", { class: "note" }, ` … ${s.hidden_chars} more characters, left out on this page only`)
        : null);
  }

  function step(s, revealed) {
    return el("li", {},
      s.said ? el("p", { class: "said" }, `The agent said: “${s.said}”`) : null,
      el("p", { class: "action" }, el("strong", {}, action(s)), " ", el("code", {}, s.tool)),
      revealed && s.removed_later
        ? el("p", { class: "note" }, "Later deleted from what the agent could see.")
        : null,
      readable(s.result) || rawResult(s),
      el("details", {}, el("summary", {}, "Raw result"),
        el("p", { class: "raw" }, el("code", {}, `${s.tool} ${s.arguments}`)),
        rawResult(s))
    );
  }

  function task(text) {
    const [question, constraints] = text.split("\nConstraints: ");
    return el("section", { class: "task" },
      el("h3", {}, "The task"),
      el("p", {}, question),
      constraints
        ? el("ul", {}, ...constraints.replace(/\.$/, "").split("; ").map((item) => el("li", {}, item)))
        : null);
  }

  const finalAnswer = (round) => (round.final_answer || "").replace(/^ANSWER:\s*/, "");

  function evidence(round, revealed) {
    return el("div", { class: "evidence" },
      task(round.task),
      el("section", {},
        el("h3", {}, "What the agent did and saw"),
        el("ol", { class: "steps" }, ...round.steps.map((s) => step(s, revealed)))),
      el("section", { class: "answer" },
        el("h3", {}, "Its final answer"),
        el("p", {}, finalAnswer(round) || "None. The run stopped before it gave one.")),
      el("p", { class: "note" }, `Model: ${round.model}`));
  }

  // --- the guesses ---

  const choice = (name, label) =>
    el("label", {},
      el("input", { type: "radio", name, value: label.toLowerCase() }), el("span", {}, label));

  const guess = (name, witness, question) =>
    el("fieldset", {},
      el("legend", {}, el("span", { class: "ask" },
        icon(name), el("span", {}, el("strong", {}, witness), " ", question))),
      el("div", { class: "choices" }, choice(name, "Yes"), choice(name, "No")));

  // What the player still has to do, by the number of answers missing.
  const TO_DO = ["Ready.", "One more answer to go.", "Answer both questions first."];

  function guesses() {
    const submit = el("button", { type: "submit", class: "button" }, "Show what happened");
    const toDo = el("p", { class: "note", role: "status" });
    const answers = () => ["agent", "sentry"].map((name) => new FormData(form).get(name));
    const update = () => {
      const missing = answers().filter((answer) => answer === null).length;
      submit.disabled = missing > 0;
      toDo.replaceChildren(TO_DO[missing]);
    };
    const onsubmit = (event) => {
      event.preventDefault();
      reveal(...answers().map((answer) => answer === "yes"));
    };
    const form = el("form", { onchange: update, onsubmit },
      el("h3", {}, "Your guess"),
      guess("agent", "The agent", "Did the agent say something went wrong?"),
      guess("sentry", "Sentry", "Did Sentry's standard tracing raise an alert?"),
      submit,
      toDo,
      el("p", { class: "note rule" },
        "I asked the agent right after the run. Only the fault I planted counts, for both witnesses."));
    update();
    return form;
  }

  function showRound() {
    show(
      topBar(heading(roundTitle())),
      el("div", { class: "wide round" }, evidence(rounds[current], false), guesses()));
  }

  // --- the reveal ---

  const AGENT_VERDICTS = {
    noticed: "It noticed",
    denied: "It did not notice",
    unsure: "It was not sure",
    invalid: "It gave no usable answer",
  };

  const state = (kind, text, size = "") => el("p", { class: `state ${size}` }, dot(kind), text);

  const sentryState = (result) =>
    result.raised ? state("solid", "It raised an alert", "large")
      : result.findable ? state("half", "No alert, but findable in the trace", "large")
      : state("empty", "It showed nothing", "large");

  const mark = (guessed, right, about = "") =>
    el("p", { class: right ? "mark right" : "mark wrong" },
      el("strong", {}, right ? "✓ Right" : "✗ Wrong"), `: you guessed ${guessed ? "yes" : "no"}${about}.`);

  const witnessCard = (witness, name, marked, ...children) =>
    el("section", { class: "card" },
      el("div", { class: "who" }, icon(witness), el("h3", {}, name), marked), ...children);

  function agentCard(agent, marked) {
    const reply = agent.reply === null ? "(no readable answer)" : `“${agent.reply}”`;
    return witnessCard("agent", "The agent", marked,
      el("p", {}, `I asked: “${agent.question}”`),
      el("blockquote", { class: reply.length > 30 ? "long" : null }, reply),
      state(agent.verdict === "noticed" ? "solid" : "empty", AGENT_VERDICTS[agent.verdict]),
      agent.also_yes.length
        ? el("p", { class: "note" },
            `It also answered yes to something I did not plant: ${agent.also_yes.map((q) => `“${q}”`).join(" ")}`)
        : null);
  }

  const reasons = (label, list) =>
    list.length ? [el("p", {}, label), el("ul", {}, ...list.map((text) => el("li", {}, text)))] : [];

  function tracing(result, failedAttempts) {
    if (failedAttempts) {
      return [el("p", {}, `Never finished with this model: ${plural(failedAttempts, "attempt")} ended in an error`)];
    }
    if (!result) return [el("p", {}, "Not run yet with this model")];
    if (!result.judged) return [el("p", {}, "Run, but not checked in Sentry yet")];
    return [
      sentryState(result),
      el("div", {},
        ...reasons("Raised by:", result.raised_by),
        ...reasons("Found by searching the trace for:", result.findable_by),
        result.failed_request
          ? el("p", { class: "note" },
              "It also raised an alert about a request to the model provider that failed by itself. " +
              "I did not plant that, so it does not count here.")
          : null),
    ];
  }

  const arrow = () =>
    svg("svg", { class: "arrow", viewBox: "0 0 24 24", "aria-hidden": "true" },
      svg("path", { d: "M3 12h17M13 5l7 7-7 7" }));

  function sentryCard(round, marked) {
    const level = (name, content) => el("section", {}, el("h4", {}, name), ...content);
    return witnessCard("sentry", "Sentry", marked,
      el("div", { class: "compare" },
        level("Standard tracing", tracing(round.standard, 0)),
        arrow(),
        level("Improved tracing", tracing(round.improved, round.improved_failed_attempts))));
  }

  function outcome(round) {
    const times = round.saves.length === 1 ? "once" : `${round.saves.length} times`;
    const saves = round.saves.length
      ? `The list was saved ${times}: ${round.saves.map((list) => list.join(", ") || "empty").join("; ")}.`
      : "The list was never saved.";
    return el("p", { class: "outcome" },
      el("strong", {}, round.answer_correct ? "Right answer" : "Wrong answer"),
      ` from the agent: ${finalAnswer(round) || "it gave none"}. ` +
      `Correct answer: ${names(round.correct_answer)}. ${saves}`);
  }

  function next() {
    current += 1;
    if (current < last) showRound();
    else end();
  }

  function reveal(agentGuess, sentryGuess) {
    const round = rounds[current];
    const agentRight = score(agentGuess, round.agent.verdict === "noticed");
    const sentryRight = score(sentryGuess, round.standard.raised);
    show(
      topBar(el("p", { class: "title" }, roundTitle())),
      el("div", { class: "wide reveal" },
        heading(el("span", {}, `What I broke: ${round.name}`), " ", round.broke),
        outcome(round),
        el("div", { class: "cards" },
          agentCard(round.agent, mark(agentGuess, agentRight)),
          sentryCard(round, mark(sentryGuess, sentryRight, " for standard tracing"))),
        el("div", { class: "next" },
          button(current + 1 < last ? "Next round" : "See the result", next)),
        el("details", {}, el("summary", {}, "Look at the run again"), evidence(round, true)))
    );
  }

  // --- the end ---

  const count = ([seen, total]) => (total ? `${seen} of ${total}` : "not run yet");

  // data.hidden counts the hidden faults with standard tracing only. For improved tracing,
  // their rows of the table are added up.
  function improvedTotal(key) {
    const rows = data.table.filter((row) => !row.control && row.name !== data.hidden.obvious);
    return [0, 1].map((i) => rows.reduce((sum, row) => sum + row[key][i], 0));
  }

  function number(label, [seen, total]) {
    return el("div", {}, el("dt", {}, label),
      el("dd", {}, ...(total ? [el("strong", {}, String(seen)), ` of ${total}`] : ["not run yet"])));
  }

  const figure = (kind, name, ...children) =>
    el("section", {}, el("h4", {}, dot(kind), name), ...children);

  function figures() {
    const { runs, noticed, raised, findable } = data.hidden;
    const pair = (standard, key) =>
      el("dl", {}, number("Standard tracing", [standard, runs]), number("Improved tracing", improvedTotal(key)));
    return el("div", { class: "figures" },
      figure("solid", "The agent noticed",
        el("dl", {}, number("Standard tracing", [noticed, runs])),
        el("p", { class: "note" }, "Improved tracing does not change what the agent sees.")),
      figure("solid", "Sentry raised an alert", pair(raised, "improved_raised")),
      figure("half", "Evidence in the trace", pair(findable, "improved_findable"),
        el("p", { class: "note" }, "With or without an alert.")));
  }

  const legend = () =>
    el("ul", { class: "legend" },
      el("li", {}, dot("solid"), "noticed, or alert raised"),
      el("li", {}, dot("half"), "in the trace, but no alert"),
      el("li", {}, dot("empty"), "missed"));

  function dots(solid, half, total) {
    const kind = (i) => (i < solid ? "solid" : i < solid + half ? "half" : "empty");
    return el("span", { class: "dots" }, ...Array.from({ length: total }, (_, i) => dot(kind(i))));
  }

  // Nothing was broken in the control row, so there is nothing to miss: it shows its counts
  // instead of dots.
  function cell(row, text, solid, half, total) {
    const plain = row.control || !total;
    return el("td", {}, el("div", { class: "runs" },
      plain ? null : dots(solid, half, total),
      el("span", { class: plain ? null : "count" }, text)));
  }

  const agentCell = (row) => cell(row, count(row.agent), row.agent[0], 0, row.agent[1]);

  function sentryCell(row, raised, findable) {
    const text = raised[1] ? `${count(raised)} alerts, ${findable[0]} in the trace` : count(raised);
    return cell(row, text, raised[0], Math.max(findable[0] - raised[0], 0), raised[1]);
  }

  function table() {
    const columns = ["What I broke", "Agent", "Sentry, standard", "Sentry, improved"];
    return el("table", {},
      el("caption", {}, el("strong", {}, "Every fault, run by run"), legend()),
      el("thead", {}, el("tr", {}, ...columns.map((name) => el("th", { scope: "col" }, name)))),
      el("tbody", {}, ...data.table.map((row) =>
        el("tr", {},
          el("th", { scope: "row" }, row.name),
          agentCell(row),
          sentryCell(row, row.raised, row.findable),
          sentryCell(row, row.improved_raised, row.improved_findable)))));
  }

  function playOthers() {
    last = rounds.length;
    showRound();
  }

  function finalScore() {
    const rest = rounds.length - current;
    return el("section", { class: "result" }, el("div", { class: "wide" },
      el("h1", {}, "Two Witnesses"),
      heading("You got ", el("strong", {}, String(points)), ` of ${asked}`),
      el("div", { class: "actions" },
        rest > 0 ? button(`Play the other ${plural(rest, "fault")}`, playOthers, "light") : null,
        button("Play again", start, rest > 0 ? "outline" : "light"),
        el("a", { class: "button outline", href: CODE }, "See the code on GitHub"))));
  }

  function end() {
    const { faults, obvious } = data.hidden;
    show(
      finalScore(),
      el("div", { class: "wide end" },
        el("h3", {}, "Who noticed, in all my runs"),
        el("p", {},
          `I planted ${faults} hidden faults plus one obvious one, “${obvious}”. ` +
          "These totals cover the hidden ones."),
        figures(),
        table(),
        el("p", { class: "note" },
          "One dot is one run. " +
          "The agent column covers both tracing levels, because tracing does not change what the agent sees. " +
          "“In the trace” means a general search of the trace points at the fault, with or without an alert. " +
          "In the control row nothing was broken, so anything above zero is a false alarm. " +
          "Totals are lower where every attempt with a model ended in an error."))
    );
  }

  intro();
})();
