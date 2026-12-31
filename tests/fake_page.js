// Just enough of a browser to run the panel's own scripts in Node: no layout, no 3D and no
// real clock. It says motion is reduced by default so whatever moves gets there at once.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { createHmac, randomFillSync } = require("node:crypto");

const PANEL = path.join(__dirname, "..", "src", "astromech", "panel");

class Element {
  constructor(page, tag, className = "") {
    Object.assign(this, { page, tag, className, children: [], parentElement: null, listeners: [], attributes: {}, dataset: {} });
    Object.assign(this, { hidden: false, disabled: false, inert: false, open: false, value: "", tabIndex: -1, width: 1, height: 1 });
    for (const size of ["offsetLeft", "offsetTop", "offsetWidth", "offsetHeight", "clientWidth", "clientHeight", "scrollTop", "scrollHeight"]) this[size] = 0;
    this.words = "";
    this.style = { setProperty() {}, removeProperty() {} };
  }

  get classes() { return this.className.split(" ").filter(Boolean); }
  get classList() {
    const set = (name, on) => { this.className = [...this.classes.filter((one) => one !== name), ...(on ? [name] : [])].join(" "); };
    return {
      contains: (name) => this.classes.includes(name),
      add: (name) => set(name, true),
      remove: (name) => set(name, false),
      toggle: (name, on = !this.classes.includes(name)) => set(name, on),
    };
  }

  get textContent() { return this.words + this.children.map((child) => child.textContent).join(""); }
  set textContent(words) { this.replaceChildren(); this.words = String(words); }
  get childElementCount() { return this.children.length; }
  get firstElementChild() {
    if (!this.children.length) this.append(new Element(this.page, "span"));
    return this.children[0];
  }

  append(...added) {
    for (const child of added) {
      child.remove();
      child.parentElement = this;
      this.children.push(child);
    }
  }
  prepend(...added) { this.replaceChildren(...added, ...this.children); }
  replaceChildren(...added) {
    for (const child of this.children) child.parentElement = null;
    this.children = [];
    this.append(...added);
  }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((child) => child !== this);
    this.parentElement = null;
  }
  contains(other) { return other === this || this.children.some((child) => child.contains(other)); }

  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }

  // Only ".class", "tag" and '[tabindex="0"]', which is all these tests need.
  matches(selector) {
    return selector.split(", ").some((one) => one === '[tabindex="0"]' ? this.tabIndex === 0
      : one === this.tag || (one.startsWith(".") && this.classes.includes(one.slice(1))));
  }
  closest(selector) { return this.matches(selector) ? this : this.parentElement?.closest?.(selector) ?? null; }
  querySelectorAll(selector) {
    return this.children.flatMap((child) => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  // HTML given as text isn't read, so a part that is asked for is made then.
  querySelector(selector) {
    const [found] = this.querySelectorAll(selector);
    if (found) return found;
    const made = new Element(this.page, "div", selector.replace(/^\./, ""));
    this.append(made);
    return made;
  }

  addEventListener(type, heard) { this.listeners.push([type, heard]); }
  focus() { this.page.document.activeElement = this; }
  send(type, more = {}) {
    const event = { type, target: this, preventDefault() {}, ...more };
    for (let at = this; at; at = at.parentElement) at.hear(event);
    this.page.hear(event);
  }
  hear(event) { for (const [type, heard] of this.listeners) if (type === event.type) heard(event); }
  click() { if (!this.disabled) this.send("click"); }

  getBoundingClientRect() { return { left: 0, top: 0, width: 0, height: 0 }; }
  scrollIntoView() {}
  animate() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  getContext(kind) { return kind === "2d" ? pen() : null; }
}

function pen() {
  const dots = (wide, tall) => ({ data: new Uint8ClampedArray(wide * tall * 4) });
  const can = {
    createImageData: dots, getImageData: (x, y, wide, tall) => dots(wide, tall), measureText: () => ({ width: 0 }),
    createRadialGradient: () => ({ addColorStop() {} }), createLinearGradient: () => ({ addColorStop() {} }),
  };
  return new Proxy(can, { get: (all, name) => all[name] ?? (() => {}) });
}

// The one store the page uses, over a Map of panel id to record that outlasts a page.
function database(records) {
  const all = {
    get(panel) {
      const asked = { result: records.get(panel) };
      setImmediate(() => asked.onsuccess?.());
      return asked;
    },
    put(record) { records.set(record.panel, record); return {}; },
    delete(panel) { records.delete(panel); return {}; },
  };
  const opened = {
    createObjectStore() {}, close() {},
    transaction() {
      const doing = { objectStore: () => all };
      setImmediate(() => setImmediate(() => doing.oncomplete?.()));  // after its requests
      return doing;
    },
  };
  return {
    open() {
      const opening = { result: opened };
      setImmediate(() => opening.onsuccess());
      return opening;
    },
  };
}

// Keys that sign at once. What they were made with is kept, for a test to look at.
const webCrypto = {
  getRandomValues: (bytes) => randomFillSync(bytes),
  subtle: {
    async importKey(format, bytes, algorithm, extractable, usages) {
      return { format, algorithm: { ...algorithm }, extractable, usages: [...usages], secret: Buffer.from(bytes) };
    },
    async sign(_, key, data) { return Uint8Array.from(createHmac("sha256", key.secret).update(data).digest()).buffer; },
  },
};

// Opens the panel's page. `answers` has what the server says to each path, as a function of
// the request: what it gives is the JSON, or { status, body }, and what it throws is no answer.
function openPage({ hash = "#the-key", kept = {}, answers, reducedMotion = true, hostname = "localhost", frames = false, browsers = new Map(), serviceWorker }) {
  const ids = new Map(), listeners = [], intervals = new Map(), sized = [];
  let timer = 0, elapsed = 0;
  const page = {
    asked: [], replaced: [], reloads: 0, timers: new Map(), answers,
    kept: new Map(Object.entries(kept)),
    hear(event) { for (const [type, heard] of listeners) if (type === event.type) heard(event); },
    $(id) {
      if (!ids.has(id)) ids.set(id, new Element(page, "div"));
      return ids.get(id);
    },
    // Lets every answer that has come be read.
    async settle() { for (let i = 0; i < 20; i++) await new Promise(setImmediate); },
    roomy: false,
    // The window is wide, and has been laid out. Called before the first answer is read.
    widen() { page.roomy = true; for (const told of sized) told([]); },
    // Time goes by, and each timeout runs when it is due.
    async pass(ms) {
      const until = elapsed + ms;
      for (;;) {
        const [next] = [...page.timers].filter(([, { at }]) => at <= until).sort(([, a], [, b]) => a.at - b.at);
        if (!next) break;
        const [id, { at, run }] = next;
        page.timers.delete(id);
        elapsed = Math.max(elapsed, at);
        run();
        await page.settle();
      }
      elapsed = until;
    },
    // A second goes by, giving each due interval one turn.
    async second() {
      elapsed += 1000;
      const due = [...page.timers].filter(([, { ms }]) => ms <= 1000);
      for (const [id, { run }] of due) if (page.timers.delete(id)) run();
      for (const [id, { ms, run }] of [...intervals]) if (ms <= 1000 && intervals.has(id)) run();
      await page.settle();
    },
  };
  const refuse = (what) => ({ get() { throw new Error(`the page used ${what}`); } });
  page.document = Object.defineProperty({
    hidden: false, activeElement: null, documentElement: new Element(page, "html"), body: new Element(page, "body"),
    getElementById: page.$, createElement: (tag) => new Element(page, tag), createElementNS: (_, tag) => new Element(page, tag),
    querySelectorAll: () => [], addEventListener: (...one) => listeners.push(one),
    querySelector(selector) {
      if (selector !== "dialog[open]") throw new Error(`the fake page can't look for ${selector}`);
      return [...ids.values()].find((one) => one.open) ?? null;
    },
  }, "cookie", refuse("a cookie"));
  const world = {
    console, performance: { now: () => elapsed }, document: page.document, devicePixelRatio: 1, innerWidth: 1000, innerHeight: 800,
    navigator: { serviceWorker },
    location: { hash, hostname, pathname: "/", search: "", reload() { page.reloads++; } },
    indexedDB: database(browsers), crypto: webCrypto, TextEncoder,
    history: { replaceState(_, __, address) { page.replaced.push(address); world.location.hash = ""; } },
    sessionStorage: { getItem: (name) => page.kept.get(name) ?? null, setItem: (name, value) => page.kept.set(name, value), removeItem: (name) => page.kept.delete(name) },
    matchMedia: (query) => ({ get matches() { return query.startsWith("(max-width: 870px)") ? !page.roomy : query !== "(prefers-reduced-motion: reduce)" || reducedMotion; }, addEventListener() {} }),
    addEventListener: (...one) => listeners.push(one), removeEventListener() {},
    setTimeout(run, ms, ...given) { page.timers.set(++timer, { ms, at: elapsed + (ms ?? 0), run: () => run(...given) }); return timer; },
    clearTimeout: (id) => page.timers.delete(id),
    setInterval(run, ms, ...given) { intervals.set(++timer, { ms, run: () => run(...given) }); return timer; },
    clearInterval: (id) => intervals.delete(id),
    // Nothing is drawn unless a test asks for frames, which then come as its time goes by.
    requestAnimationFrame: (run) => frames ? world.setTimeout(() => run(elapsed), 16) : 0,
    cancelAnimationFrame: (id) => page.timers.delete(id),
    ResizeObserver: class { constructor(told) { sized.push(told); } observe() {} unobserve() {} }, DOMMatrix: class {}, Path2D: class {},
    Image: class { async decode() { throw new Error("there are no pictures"); } },
    AudioContext: class { async resume() {} },
    async fetch(address, { method = "GET", headers = {}, body } = {}) {
      const name = address.split("?")[0];
      page.asked.push({ address, name, method, key: headers["X-Astromech-Key"], body: body && JSON.parse(body) });
      if (!page.answers[name]) throw new Error(`nothing answers ${name}`);
      const said = await page.answers[name](address);
      const { status, body: json } = said?.status ? said : { status: 200, body: said };
      return { status, ok: status < 400, json: async () => json };
    },
  };
  Object.defineProperty(world, "localStorage", refuse("local storage"));
  vm.createContext(world);
  const scripts = [...fs.readFileSync(path.join(PANEL, "page.html"), "utf8").matchAll(/<script src="([\w.]+)"/g)];
  for (const [, name] of scripts) vm.runInContext(fs.readFileSync(path.join(PANEL, name), "utf8"), world, { filename: name });
  page.go = (link) => { world.location.hash = link; page.hear({ type: "hashchange" }); };
  return page;
}

module.exports = { openPage };
