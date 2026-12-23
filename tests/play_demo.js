// Plays the demo page in Node, on a minimal stand-in for the browser's document, and prints
// the text of every screen as JSON. Usage: node play_demo.js game.js data.js yes|no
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
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  append(...nodes) {
    for (const node of nodes) this.children.push(node instanceof Element ? node : String(node));
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  all(tag) {
    return this.children.flatMap((c) =>
      c instanceof Element ? [...(c.tag === tag ? [c] : []), ...c.all(tag)] : []);
  }
  querySelector(tag) { return this.all(tag)[0]; }
  focus() { focused = this; }
  scrollIntoView() {}
  get text() {
    return this.children.map((c) => (c instanceof Element ? c.text : c)).join("|");
  }
}
Object.defineProperty(Element.prototype, "innerHTML", {
  set() { throw new Error("innerHTML was used"); },
});

const [gamePath, dataPath, guess] = process.argv.slice(2);
let focused = null;
const roots = { game: new Element("main"), about: new Element("div") };
const context = vm.createContext({
  window: {},
  document: { createElement: (tag) => new Element(tag), getElementById: (id) => roots[id] },
  FormData: class { get() { return guess; } },
});
vm.runInContext(fs.readFileSync(dataPath, "utf8"), context);
vm.runInContext(fs.readFileSync(gamePath, "utf8"), context);

const game = roots.game;
const screens = [];
function record() {
  screens.push({
    text: game.text,
    tags: [...new Set(game.all("input").length ? ["input"] : []), ...(game.all("img").length ? ["img"] : [])],
    headingFocused: focused !== null && focused === game.querySelector("h2"),
  });
}
const button = (label) => game.all("button").find((b) => b.text.startsWith(label));

record();
button("Start").listeners.click();
for (let i = 0; i < 100; i += 1) {
  record();
  const form = game.querySelector("form");
  if (form) form.listeners.submit({ preventDefault() {} });
  else {
    const next = button("Next round") || button("See the result") || button("Play the other");
    if (!next) break;
    next.listeners.click();
  }
}
console.log(JSON.stringify({ about: roots.about.text, screens }));
