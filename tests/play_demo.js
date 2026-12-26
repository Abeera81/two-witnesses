// Plays the demo page in Node, on a minimal stand-in for the browser's document, and prints
// every screen as JSON. Usage: node play_demo.js game.js data.js yes|no
//
// Only what game.js uses exists here, so markup set through innerHTML, or a network request,
// would fail or be missing from the output.
"use strict";
const fs = require("fs");
const vm = require("vm");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.attributes = {};
    this.listeners = {};
    this.children = [];
    this.disabled = false;
    this.checked = false;
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  append(...nodes) {
    for (const node of nodes) this.children.push(node instanceof Element ? node : String(node));
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  find(test) {
    return this.children.flatMap((c) =>
      c instanceof Element ? [...(test(c) ? [c] : []), ...c.find(test)] : []);
  }
  all(tag) { return this.find((e) => e.tag === tag); }
  querySelector(tag) { return this.all(tag)[0]; }
  focus() { focused = this; }
  scrollIntoView() {}
  // Pieces of text are divided by "|" here, and joined as a reader sees them in `plain`.
  get text() { return this.children.map((c) => (c instanceof Element ? c.text : c)).join("|"); }
  get plain() { return this.children.map((c) => (c instanceof Element ? c.plain : c)).join(""); }
}
Object.defineProperty(Element.prototype, "innerHTML", {
  set() { throw new Error("innerHTML was used"); },
});

// Like the browser's: the value of the chosen radio button, or null.
class FormData {
  constructor(form) { this.form = form; }
  get(name) {
    const chosen = this.form.all("input").find((i) => i.attributes.name === name && i.checked);
    return chosen ? chosen.attributes.value : null;
  }
}

const [gamePath, dataPath, guess] = process.argv.slice(2);
let focused = null;
const roots = { game: new Element("main"), about: new Element("div") };
const context = vm.createContext({
  window: {},
  document: {
    createElement: (tag) => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    getElementById: (id) => roots[id],
  },
  FormData,
});
vm.runInContext(fs.readFileSync(dataPath, "utf8"), context);
vm.runInContext(fs.readFileSync(gamePath, "utf8"), context);

const game = roots.game;
const screens = [];
const button = (label) => game.all("button").find((b) => b.plain.startsWith(label));
const hasClass = (element, name) => (element.attributes.class || "").split(" ").includes(name);

// Each step of the run: its plain words, the result as shown, and the "Raw result" part.
function steps() {
  const list = game.all("ol").find((e) => hasClass(e, "steps"));
  return !list ? [] : list.children.map((item) => {
    const [shown] = item.children.filter((c) => ["values", "message", "raw"].some((name) => hasClass(c, name)));
    return {
      action: item.find((e) => hasClass(e, "action"))[0].children[0].plain,
      kind: shown.attributes.class,
      shown: shown.plain,
      newest: shown.find((e) => hasClass(e, "newest")).map((e) => e.plain),
      raw: item.querySelector("details").all("p").map((e) => e.plain),
    };
  });
}

function table() {
  const rows = game.querySelector("table") ? game.querySelector("tbody").children : [];
  return rows.map((row) => row.children.map((cell) => ({
    text: cell.plain,
    dots: cell.all("svg").map((svg) => svg.attributes.class.replace("dot ", "")),
  })));
}

function record() {
  screens.push({
    text: game.text,
    plain: game.plain,
    tags: [...new Set(game.find(() => true).map((e) => e.tag))],
    headingFocused: focused !== null && focused === game.querySelector("h2"),
    steps: steps(),
    figures: game.all("dd").filter((dd) => dd.children[0].tag === "strong").map((dd) => dd.plain),
    table: table(),
  });
}

// Answers the questions one at a time and notes when the form can be sent.
function answer(form) {
  const submit = form.all("button")[0];
  const status = form.find((e) => e.attributes.role === "status")[0];
  const states = [{ disabled: submit.disabled, status: status.plain }];
  for (const name of ["sentry", "agent"]) {
    form.all("input").find((i) => i.attributes.name === name && i.attributes.value === guess).checked = true;
    form.listeners.change();
    states.push({ disabled: submit.disabled, status: status.plain });
  }
  screens.at(-1).form = states;
  if (!submit.disabled) form.listeners.submit({ preventDefault() {} });
}

record();
button("Start").listeners.click();
for (let i = 0; i < 100; i += 1) {
  record();
  const form = game.querySelector("form");
  if (form) answer(form);
  else {
    const next = button("Next round") || button("See the result") || button("Play the other");
    if (!next) break;
    next.listeners.click();
  }
}
console.log(JSON.stringify({ about: roots.about.text, screens }));
