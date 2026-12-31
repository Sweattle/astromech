// What the panel's page does, tried by running its own scripts on a fake page.
// test_panel.py runs this. By hand: node tests/panel_page.js
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const { createHmac } = require("node:crypto");
const { openPage } = require("./fake_page.js");

const AIS = ["ClaudeCode", "Codex", "Grok", "Gemini", "Splice"];
const SIGNED_OUT = "Codex is signed out";
const checked = (problems = {}, asking = false) => () => ({ problems, asking });
const noAnswer = () => { throw new Error("no answer"); };

function runbook(ais = AIS, page = 1) {
  const droids = ais && { value: ais.includes("Codex") ? "Codex" : ais[0], choices: ais.map((value) => ({ value, name: value, description: "" })) };
  return {
    page, droids, runbook: "demo", set: null, lists_parameters: true, can_pick: false, groups: null, labels: {},
    show: null, tick: null, resource_hidden: true, user: "me", fields: droids ? [{ name: "models", value: droids.value }] : [],
  };
}

function answers({ about = runbook(), checks = checked(), ...more } = {}) {
  const now = {
    page: about.page, run_id: null, state: "ready", stage: null, stages: [], boards: [{ state: "ready", stages: [] }],
    buttons: ["start"], since: null, worked: 0, usage: null, link: null, message: null, command: null, hidden: {},
    needs: null, parameters: null, environment: null, locked: false, for_approval: null, resource: null, ...more,
  };
  const log = { log: "", after: [0, 0], lines: [], restarted: false };
  return { about: () => about, now: () => ({ ...now, log }), checks, limits: () => ({ limits: [] }), start: () => ({}) };
}

async function opened(given, more = {}) {
  const page = openPage({ answers: answers(given), ...more });
  await page.settle();
  const hold = page.$("droid-bay"), rack = hold.querySelector(".rack"), start = page.$("start");
  return {
    page, start, rack, latch: hold.querySelector(".latch"), says: page.$("droid-says"),
    keyOf: (value) => rack.children.find((key) => key.dataset.value === value),
    count: (name) => page.asked.filter((one) => one.name === name).length,
    async submit() {
      page.$("form").send("submit");
      await page.settle();
      return page.asked.filter((one) => one.name === "start").map((one) => one.body.parameters);
    },
  };
}

// An answer that comes when the test says so.
function later() {
  const waiting = [];
  return { waiting, answer: () => new Promise((give, fail) => { waiting.push({ give, fail }); }) };
}

const NO_TOKENS = { agents: [], last: false, limit: null, cached: null };
const TOKENS = { ...NO_TOKENS, agents: [{ name: "Build", tokens: 3 }, { name: "Read", tokens: 1 }] };
const lights = (page) => page.$("usage-bars").children.map((column) => column.children.map((light) => light.className));
const heights = (page) => lights(page).map((column) => column.filter(Boolean).length);

function assertPattern(page) {
  const all = lights(page).flat();
  assert.ok(all.includes("green"));
  assert.ok(all.includes(""));
  assert.equal(page.$("usage-who").children.length, 0);
  for (const column of page.$("usage-bars").children) {
    assert.ok(!column.title);
    assert.ok(column.children.every((light) => !light.title && !light.textContent));
  }
}

test("the usage LEDs hold a random pattern while there are no tokens to show", async () => {
  const idle = { about: runbook(null), usage: NO_TOKENS };
  const { page } = await opened(idle, { reducedMotion: false });
  assertPattern(page);
  const first = lights(page);

  for (let worked = 1; worked <= 3; worked++) {
    page.answers.now = answers({ ...idle, worked }).now;
    await page.second();
    assert.deepEqual(lights(page), first);
  }

  page.answers.now = answers({ ...idle, usage: TOKENS }).now;
  await page.second();
  assert.deepEqual(heights(page), [12, 4]);
  page.answers.now = answers(idle).now;
  await page.second();
  assertPattern(page);
});

test("a panel that opens with token numbers draws only the real bars", async () => {
  const { page } = await opened({ about: runbook(null), usage: TOKENS });
  assert.deepEqual(heights(page), [12, 4]);
});

// -- the bay ------------------------------------------------------------------ //

const stage = (id, more = {}) => ({ id, light: "", light_says: "", state: "not-started", gated: false, reversibility: "reversible", ...more });
// Opens a runbook without droids, in a window with room for the bay.
async function schematic(stages, { reducedMotion, frames, ...more } = {}) {
  const page = openPage({ reducedMotion, frames, answers: answers({ about: runbook(null), stages, boards: [{ state: "ready", stages, ...more }], ...more }) });
  Object.assign(page.$("bay"), { offsetWidth: 548, offsetHeight: 672 });
  page.widen();
  await page.settle();
  const bulbs = () => page.$("bulbs").children.filter((one) => one.classes.includes("stage"));
  return { page, bulbs, says: () => bulbs().map((one) => [one.classes[1] ?? "", one.querySelectorAll("p")[0].textContent]) };
}

test("a runbook without droids has a bulb for each of its stages, which says how it is", async () => {
  const stages = [stage("check", { state: "completed" }), stage("not-needed", { idle: true }), stage("fail-over-sql", { gated: true }),
    stage("move_traffic", { gated: true })];
  const { page, says } = await schematic(stages, { run_id: "7", state: "waiting", stage: "fail-over-sql" });
  assert.deepEqual(says(), [["done", "CheckDone"], ["skipped", "Not neededSkipped"], ["needs", "Fail over SQLNeeds your OK"], ["", "Move trafficAsks first"]]);
  assert.equal(page.$("schematic").style.visibility, "visible");
  assert.equal(page.$("widgets").style.visibility, "hidden");
  assert.equal(page.$("usage").hidden, true);

  const failed = stages.map((one) => one.id === "fail-over-sql" ? { ...one, state: "failed" } : one);
  page.answers.now = answers({ about: runbook(null), run_id: "7", state: "failed", stage: "fail-over-sql", stages: failed,
    boards: [{ state: "failed", stage: "fail-over-sql", stages: failed }] }).now;
  await page.second();
  assert.deepEqual(says()[2], ["failed", "Fail over SQLFailed"]);
});

test("every number of stages is drawn, or the schematic says there are too many", async () => {
  for (const many of [1, 2, 3, 5, 8, 13, 21]) {
    const { bulbs } = await schematic(Array.from({ length: many }, (_, at) => stage(`step-${at}`)));
    assert.equal(bulbs().length, many);
  }
  const { page, bulbs } = await schematic(Array.from({ length: 200 }, (_, at) => stage(`step-${at}`)));
  assert.equal(bulbs().length, 0);
  assert.match(page.$("bulbs").textContent, /too many stages/);
});

test("one bulb is burnt, picked at random, and it stays the one while its set is shown", async () => {
  const names = ["one", "two", "three", "four"], picked = new Set();
  for (let tries = 0; tries < 60; tries++) {
    const { page, bulbs } = await schematic(names.map((name) => stage(name)));
    const burnt = () => bulbs().flatMap((one, at) => one.querySelectorAll(".burnt").length ? [at] : []);
    const [first, ...more] = burnt();
    assert.deepEqual(more, []);
    picked.add(first);
    const stages = names.map((name) => stage(name, { state: "completed" }));
    page.answers.now = answers({ about: runbook(null), stages, boards: [{ state: "succeeded", stages }] }).now;
    await page.second();
    assert.deepEqual(burnt(), [first]);
    assert.ok(bulbs().every((one) => one.classes.includes("done")));
  }
  assert.ok(picked.size > 1);
});

// Presses the burnt bulb of a set with four stages.
async function burntSet(more) {
  const stages = ["one", "two", "three", "four"].map((name) => stage(name));
  const { page, bulbs } = await schematic(stages, more);
  return { page, bulbs, burnt: () => bulbs().filter((one) => one.querySelectorAll(".burnt").length).length };
}

test("with less motion, pressing the burnt bulb just mends it, until another set is shown", async () => {
  const { page, burnt } = await burntSet();
  assert.equal(page.$("repair").hidden, false);
  page.$("repair").click();
  assert.equal(burnt(), 0);
  assert.equal(page.$("hazard").classes.includes("open"), false);
  assert.equal(page.$("repair").hidden, true);

  const show = (number, names) => {
    const stages = names.map((name) => stage(name));
    Object.assign(page.answers, answers({ about: runbook(null, number), stages, boards: [{ state: "ready", stages }] }));
  };
  show(2, ["one", "two", "three", "four"]);
  await page.second();
  assert.equal(burnt(), 0);
  show(3, ["five", "six"]);
  await page.second();
  assert.equal(burnt(), 1);
  assert.equal(page.$("repair").hidden, false);
});

const isOut = (page) => page.$("hazard").classes.includes("open");

test("Spider comes out of its hatch, mends the bulb and goes home, while the bulbs go on saying how the stages are", async () => {
  const { page, bulbs, burnt } = await burntSet({ reducedMotion: false, frames: true });
  page.$("repair").click();
  page.$("repair").click();
  await page.pass(100);
  assert.deepEqual([isOut(page), burnt(), page.$("repair").hidden], [true, 1, true]);

  const stages = ["one", "two", "three", "four"].map((name) => stage(name, { state: "completed" }));
  page.answers.now = answers({ about: runbook(null), stages, boards: [{ state: "succeeded", stages }] }).now;
  await page.second();
  assert.ok(bulbs().every((one) => one.classes.includes("done")));

  let mendedWhileOut = false;
  for (let seconds = 0; seconds < 30 && isOut(page); seconds++) {
    await page.pass(1000);
    mendedWhileOut ||= isOut(page) && burnt() === 0;
  }
  assert.deepEqual([mendedWhileOut, isOut(page), burnt(), page.$("repair").hidden], [true, false, 0, true]);
});

test("the bulb is mended even if Spider never gets there, as in a tab that isn't drawn", async () => {
  const { page, burnt } = await burntSet({ reducedMotion: false });
  page.$("repair").click();
  await page.pass(10000);
  assert.equal(burnt(), 1);
  await page.pass(40000);
  assert.equal(burnt(), 0);
});

test("Spider goes when another set is shown, and the new set has its own burnt bulb", async () => {
  const { page, burnt } = await burntSet({ reducedMotion: false, frames: true });
  page.$("repair").click();
  await page.pass(100);
  assert.equal(isOut(page), true);
  const stages = [stage("five"), stage("six")];
  Object.assign(page.answers, answers({ about: runbook(null, 2), stages, boards: [{ state: "ready", stages }] }));
  await page.second();
  assert.deepEqual([isOut(page), burnt()], [false, 1]);
  await page.pass(50000);
  assert.deepEqual([burnt(), page.$("repair").hidden], [1, false]);
});

test("changing between a runbook with droids and one without swaps what is in the bay", async () => {
  const { page } = await opened();
  const showing = () => ["widgets", "schematic"].filter((one) => page.$(one).style.visibility === "visible");
  assert.deepEqual(showing(), ["widgets"]);
  for (const [number, ais, expected] of [[2, null, "schematic"], [3, AIS, "widgets"]]) {
    Object.assign(page.answers, answers({ about: runbook(ais, number) }));
    await page.second();
    assert.deepEqual(showing(), [expected]);
    assert.equal(page.$("droids").hidden, expected === "schematic");
    assert.equal(page.$("usage").hidden, expected === "schematic");
  }
});

// -- what holds Run back --------------------------------------------------- //

test("a droid that isn't ready holds Run, and only an answer lets it go", async () => {
  const { page, start, says, count, submit } = await opened({ checks: checked({ Codex: SIGNED_OUT }) });
  assert.equal(start.disabled, true);
  assert.equal(start.title, SIGNED_OUT);
  assert.equal(says.textContent, SIGNED_OUT);
  assert.deepEqual(await submit(), []);

  page.answers.checks = noAnswer;
  page.hear({ type: "focus" });
  await page.settle();
  for (let asked = count("checks"), i = 0; i < 3; i++) {
    assert.equal(start.disabled, true);
    await page.second();
    assert.equal(count("checks"), ++asked);  // it keeps asking
  }
  page.answers.checks = checked();
  await page.second();
  assert.equal(start.disabled, false);
  assert.equal(start.title, "");
  const asked = count("checks");
  await page.second();
  assert.equal(count("checks"), asked);  // it knows, so it stops
});

test("a droid that can't be used lights both lamps and takes the small monitor, until it can", async () => {
  const { page } = await opened({ checks: checked({ Codex: SIGNED_OUT }) });
  const lit = () => ["red-light", "blue-light"].map((id) => page.$(id).classList.contains("on"));
  assert.deepEqual(lit(), [true, true]);
  assert.match(page.$("page-words").textContent, /aren't the droids you're looking for.*Codex is signed out/s);
  await page.second();  // the next look at the run leaves them be
  assert.deepEqual(lit(), [true, true]);

  page.answers.checks = checked();
  page.hear({ type: "focus" });
  await page.settle();
  assert.deepEqual(lit(), [false, false]);
  assert.equal(page.$("page-words").textContent, "");
});

test("a droid that isn't picked, or a run that has its droid, isn't held back", async () => {
  const other = await opened({ checks: checked({ Grok: "Grok is signed out" }) });
  assert.equal(other.start.disabled, false);
  const going = await opened({ checks: checked({ Codex: SIGNED_OUT }), run_id: "7", state: "running", buttons: ["pause"], parameters: { models: "Codex" } });
  assert.equal(going.says.textContent, "");
});

test("it looks until the checks are done, and starts them only once", async () => {
  const { page, start } = await opened({ checks: checked({}, true) });
  page.asked.length = 0;
  await page.second();
  page.answers.checks = checked({ Codex: SIGNED_OUT });
  await page.second();
  await page.second();
  assert.deepEqual(page.asked.filter((one) => one.name === "checks").map((one) => one.address), ["checks", "checks"]);
  assert.equal(start.disabled, true);
});

test("an old answer about the droids is ignored", async () => {
  const { waiting, answer } = later();
  const { page, start } = await opened({ checks: answer });
  page.hear({ type: "focus" });
  await page.settle();
  const old = waiting.slice(0, -1), newest = waiting.at(-1);
  assert.ok(old.length > 0);
  newest.give({ problems: { Codex: SIGNED_OUT }, asking: false });
  await page.settle();
  assert.equal(start.disabled, true);
  for (const one of old) one.give({ problems: {}, asking: true });
  await page.settle();
  assert.equal(start.disabled, true);
  await page.second();
  assert.equal(waiting.length, old.length + 1);  // nor does it ask again because of one
});

test("a problem stays with the runbook it was found for", async () => {
  const { page, start, says } = await opened({ checks: checked({ Codex: SIGNED_OUT }) });
  assert.equal(start.disabled, true);
  page.answers = answers({ about: runbook(AIS, 2), checks: noAnswer });
  await page.second();
  assert.equal(start.disabled, false);

  const { waiting, answer } = later();
  page.answers.checks = answer;
  page.hear({ type: "focus" });
  await page.settle();
  page.answers = answers({ about: runbook(null, 3) });
  await page.second();
  for (const one of waiting) one.give({ problems: { Codex: SIGNED_OUT }, asking: true });
  await page.settle();
  assert.equal(start.disabled, false);
  assert.equal(says.textContent, "");
});

// -- the key ----------------------------------------------------------------- //

const KEPT_AS = "astromech-key";

test("the key is taken from the link and kept for the tab", async () => {
  const { page } = await opened({}, { hash: "#fresh", kept: { [KEPT_AS]: "stale" } });
  assert.equal(page.kept.get(KEPT_AS), "fresh");
  assert.deepEqual(page.replaced, ["/"]);  // it is out of the address bar
  assert.ok(page.asked.length > 0 && page.asked.every((one) => !one.key || one.key === "fresh"));

  const again = await opened({}, { hash: "", kept: { [KEPT_AS]: "kept" } });  // a refresh
  assert.equal(again.page.asked[0].key, "kept");
});

const paths = (page) => page.asked.map((one) => one.name);
const times = (page, name) => paths(page).filter((one) => one === name).length;

test("without a key it asks only to sign in, and shows how to connect", async () => {
  const { page } = await opened({}, { hash: "" });
  await page.second();
  assert.deepEqual(paths(page), ["challenge"]);
  assert.equal(page.$("landing").open, true);
  assert.equal(page.document.activeElement, page.$("landing"));
  assert.equal(page.$("trouble").textContent, "");
  assert.equal(page.$("console").style.minHeight, "");  // set when it's fitted to the window
});

// What a browser that the panel remembers has kept.
const known = () => new Map([["p", { panel: "p", browser: "b", key: { secret: Buffer.alloc(32, 7) } }]]);
const signing = { challenge: () => ({ panel: "p", number: "n" }), "sign-in": () => ({ key: "new" }) };
const refusal = () => ({ status: 403, body: { message: "No" } });
const restarted = () => ({ ...answers(), ...signing, about: refusal, now: refusal, checks: refusal });

test("a remembered browser signs in on a page that has no key", async () => {
  const page = openPage({ hash: "", browsers: known(), answers: { ...answers(), ...signing } });
  await page.settle();
  assert.equal(page.kept.get(KEPT_AS), "new");
  assert.equal(page.$("landing").open, false);
  const { body } = page.asked.find((one) => one.name === "sign-in");
  const proof = createHmac("sha256", Buffer.alloc(32, 7)).update('["p","b","n"]').digest("hex");
  assert.deepEqual(body, { browser: "b", number: "n", proof });
  assert.equal(page.asked.find((one) => one.name === "now").key, "new");
});

test("after the panel restarts it signs in once and reloads", async () => {
  const page = openPage({ hash: "", kept: { [KEPT_AS]: "old" }, browsers: known(), answers: restarted() });
  await page.settle();
  assert.equal(page.reloads, 1);
  assert.equal(page.kept.get(KEPT_AS), "new");
  await page.second();
  assert.equal(times(page, "sign-in"), 1);
  assert.equal(page.reloads, 1);
});

test("a reload that is called off leaves the page looking with the new key", async () => {
  const all = { ...answers(), ...signing };
  const usual = all.now;
  let old = true;
  all.now = (address) => {
    if (!old) return usual(address);
    old = false;
    return refusal();
  };
  const page = openPage({ hash: "", kept: { [KEPT_AS]: "old" }, browsers: known(), answers: all });
  await page.settle();
  assert.equal(page.reloads, 1);  // the fake page stays, as one does when the person says so
  const before = times(page, "now");
  await page.second();
  await page.second();
  assert.equal(times(page, "now"), before + 2);
  assert.equal(page.asked.findLast((one) => one.name === "now").key, "new");
  assert.equal(page.$("landing").open, false);
});

test("two tabs leave one remembered browser, and either can forget it", async () => {
  const browsers = new Map(), inPanel = new Set();
  let made = 0;
  const all = {
    ...answers(),
    remembering: () => ({ usual: true, panel: "p", browsers: [...inPanel] }),
    remember: () => {
      inPanel.add(`b${++made}`);
      return { panel: "p", browser: `b${made}` };
    },
    forget: () => null,
  };
  const tab = () => openPage({ hostname: "127.0.0.1", browsers, answers: all });
  const first = tab(), second = tab();
  await first.settle();
  await second.settle();
  const press = async (page) => {
    page.$("remember").click();
    await page.settle();
    for (const { name, body } of page.asked.splice(0)) if (name === "forget") inPanel.delete(body.browser);
  };

  await press(first);
  await press(second);
  assert.deepEqual([...inPanel], ["b2"]);
  await press(first);  // it still says Forget, about the one that was replaced
  assert.deepEqual([...inPanel], []);
  assert.equal(browsers.size, 0);
});

test("a key that is refused after signing in isn't tried again", async () => {
  const browsers = known();
  const first = openPage({ hash: "", kept: { [KEPT_AS]: "old" }, browsers, answers: restarted() });
  await first.settle();
  const second = openPage({ hash: "", kept: Object.fromEntries(first.kept), browsers, answers: restarted() });
  await second.settle();
  await second.second();
  await second.second();
  assert.equal(times(second, "sign-in"), 0);
  assert.equal(second.reloads, 0);
  assert.equal(second.$("landing").open, true);
});

test("a browser is remembered only when asked, and forgotten on both sides", async () => {
  const browsers = new Map();
  const { page } = await opened({}, { hostname: "127.0.0.1", browsers });
  assert.equal(page.$("remember").hidden, true);  // nothing answered whether the port is the usual one

  page.answers.remembering = () => ({ usual: true, panel: "p", browsers: [] });
  page.answers.remember = () => ({ panel: "p", browser: "b" });
  page.answers.forget = () => null;
  const usual = openPage({ hostname: "127.0.0.1", browsers, answers: page.answers });
  await usual.settle();
  const button = usual.$("remember");
  assert.equal(button.hidden, false);
  assert.equal(times(usual, "remember"), 0);
  assert.equal(browsers.size, 0);

  button.click();
  await usual.settle();
  const { secret } = usual.asked.find((one) => one.name === "remember").body;
  const { key } = browsers.get("p");
  assert.equal(secret.length, 64);
  assert.equal(key.extractable, false);
  assert.deepEqual(key.algorithm, { name: "HMAC", hash: "SHA-256" });
  assert.deepEqual(key.usages, ["sign"]);
  assert.equal(button.textContent, "Forget this browser");

  page.answers.forget = () => ({ status: 500, body: { message: "Broken" } });
  button.click();
  await usual.settle();
  assert.equal(browsers.size, 1);
  assert.match(usual.$("trouble").textContent, /couldn't be forgotten/);

  page.answers.forget = () => null;
  button.click();
  await usual.settle();
  assert.equal(browsers.size, 0);
  assert.equal(button.textContent, "Remember this browser");
});

test("a browser that refuses to keep the key says so, and can be pressed again", async () => {
  const browsers = new Map();
  browsers.set = () => { throw new Error("not a key it can keep"); };
  const all = {
    ...answers(),
    remembering: () => ({ usual: true, panel: "p", browsers: [] }),
    remember: () => ({ panel: "p", browser: "b" }),
    forget: () => null,
  };
  const page = openPage({ hostname: "127.0.0.1", browsers, answers: all });
  await page.settle();
  const button = page.$("remember");
  button.click();
  await page.settle();
  assert.match(page.$("trouble").textContent, /couldn't be remembered/);
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, "Remember this browser");
  assert.deepEqual(page.asked.find((one) => one.name === "forget").body, { browser: "b" });
});

test("a new link in the same tab is noticed", async () => {
  const { page } = await opened();
  page.go("#the-key");
  assert.equal(page.reloads, 0);
  page.go("#newer");
  assert.equal(page.reloads, 1);
  assert.equal(page.kept.get(KEPT_AS), "newer");
});

test("only a refusal drops the key", async () => {
  const { page, start } = await opened();
  for (const failure of [noAnswer, () => ({ status: 500, body: { message: "Broken" } }), () => ({ status: 400, body: { message: "No" } })]) {
    page.answers.now = failure;
    await page.second();
    assert.equal(page.$("state").textContent, "Not connected");
    assert.equal(page.kept.get(KEPT_AS), "the-key");
  }
  page.answers = answers();
  await page.second();
  assert.equal(start.disabled, false);  // it came back by itself

  page.answers.now = page.answers.checks = () => ({ status: 403, body: { message: "No" } });
  page.hear({ type: "focus" });
  await page.second();
  assert.equal(page.kept.has(KEPT_AS), false);
  page.asked.length = 0;
  await page.second();
  assert.deepEqual(page.asked, []);
  assert.ok([...page.timers.values()].every(({ ms }) => ms > 1000));  // asking again would be no use
});

test("a refusal of an older key leaves the newer one", async () => {
  const { waiting, answer } = later();
  const { page } = await opened({ checks: answer });
  page.go("#newer");
  for (const one of waiting) one.give({ status: 403, body: { message: "No" } });
  await page.settle();
  assert.equal(page.kept.get(KEPT_AS), "newer");
});

// -- the splash screen -------------------------------------------------------- //

const splashing = (page) => page.document.documentElement.classList.contains("splashing");

test("the splash goes after the first answer, and not before 1.8 seconds", async () => {
  const { page } = await opened();
  await page.pass(1799);
  assert.equal(splashing(page), true);
  await page.pass(1);
  assert.equal(splashing(page), false);
});

test("an answer that comes late puts the splash away at once", async () => {
  const { waiting, answer } = later();
  const all = answers();
  const page = openPage({ answers: { ...all, now: answer } });
  await page.settle();
  await page.pass(2000);
  assert.equal(splashing(page), true);
  waiting[0].give(all.now());
  await page.settle();
  assert.equal(splashing(page), false);
});

test("the splash never covers the landing screen or an error", async () => {
  const unconnected = await opened({}, { hash: "" });
  assert.equal(unconnected.page.$("landing").open, true);
  assert.equal(splashing(unconnected.page), false);

  const failed = openPage({ answers: { ...answers(), now: noAnswer } });
  await failed.settle();
  assert.notEqual(failed.$("trouble").textContent, "");
  assert.equal(splashing(failed), false);
});

test("the splash goes in the end when nothing ever answers", async () => {
  const page = openPage({ answers: { ...answers(), now: later().answer } });
  await page.settle();
  await page.pass(9999);
  assert.equal(splashing(page), true);
  await page.pass(1);
  assert.equal(splashing(page), false);
});

test("the page's own reload doesn't show the splash, and the next refresh does", async () => {
  const reopened = (page) => openPage({ answers: answers(), kept: Object.fromEntries(page.kept) });
  const signedIn = openPage({ hash: "", kept: { [KEPT_AS]: "old" }, browsers: known(), answers: restarted() });
  await signedIn.settle();
  assert.equal(signedIn.reloads, 1);
  assert.equal(splashing(signedIn), true);  // signing in keeps it
  const { page: linked } = await opened();
  linked.go("#newer");
  for (const before of [signedIn, linked]) {
    const after = reopened(before);
    assert.equal(splashing(after), false);
    assert.equal(splashing(reopened(after)), true);
  }
});

// -- the service worker ------------------------------------------------------- //

test("the worker is registered only at the usual address, and a refusal shows nothing", async () => {
  for (const [hostname, usual, expected] of [["127.0.0.1", true, 1], ["127.0.0.1", false, 0], ["localhost", true, 0]]) {
    const registered = [];
    const page = openPage({
      hostname,
      answers: { ...answers(), remembering: () => ({ usual, panel: "p", browsers: [] }) },
      serviceWorker: { register: async (name) => { registered.push(name); throw new Error("refused"); } },
    });
    await page.settle();
    assert.deepEqual(registered, Array(expected).fill("worker.js"));
    assert.equal(page.$("trouble").textContent, "");
  }
});

const PANEL = path.join(__dirname, "..", "src", "astromech", "panel");
const ORIGIN = "http://127.0.0.1:32187";
const AWAY = ["/away.html?away", "/away.css?away", "/away.js?away", "/parts/plate.webp?away",
  "/parts/nameplate.webp?away", "/parts/screen.webp?away", "/parts/key.webp?away"];

// Runs worker.js with a fake cache and network, and installs it.
async function installed(network = async () => ({ status: 200 })) {
  const heard = {}, stores = new Map(), writes = [], fetched = [];
  const full = (address) => new URL(address, ORIGIN).href;
  const caches = {
    async open(name) {
      if (!stores.has(name)) stores.set(name, new Map());
      const store = stores.get(name);
      const write = (address) => { writes.push(address); store.set(full(address), `kept ${address}`); };
      return { async addAll(all) { for (const one of all) write(one); }, async add(one) { write(one); }, async put(one) { write(one); } };
    },
    async keys() { return [...stores.keys()]; },
    async delete(name) { return stores.delete(name); },
    async match(address, { cacheName }) { return stores.get(cacheName)?.get(full(address)); },
  };
  const world = {
    URL, caches, location: { origin: ORIGIN }, skipped: false,
    skipWaiting() { world.skipped = true; },
    addEventListener: (type, hear) => { heard[type] = hear; },
    async fetch(request) { fetched.push(request.url); return network(request); },
  };
  vm.runInNewContext(fs.readFileSync(path.join(PANEL, "worker.js"), "utf8"), world);
  async function step(type) {
    let done;
    heard[type]({ waitUntil: (work) => { done = work; } });
    await done;
  }
  await step("install");
  return {
    world, stores, writes, fetched, step,
    ask(address, mode = "no-cors") {
      let answer;
      heard.fetch({ request: { url: full(address), mode }, respondWith(given) { answer = given; } });
      return answer;
    },
  };
}

test("the worker keeps exactly what draws the page that says the panel isn't running", async () => {
  const worker = await installed();
  assert.deepEqual(worker.writes, AWAY);
  assert.equal(worker.world.skipped, true);
  const read = (name) => fs.readFileSync(path.join(PANEL, name), "utf8");
  const named = [...read("away.html").matchAll(/(?:href|src)="([^"]+)"/g), ...read("away.css").matchAll(/url\(([^)]+)\)/g)];
  assert.deepEqual(named.map((one) => one[1]).sort(), AWAY.slice(1).sort());
});

test("the worker removes what an older one of it kept, and nothing else", async () => {
  const worker = await installed();
  const [current] = worker.stores.keys();
  worker.stores.set("astromech-away-0", new Map());
  worker.stores.set("another", new Map());
  await worker.step("activate");
  assert.deepEqual([...worker.stores.keys()].sort(), ["another", current].sort());
});

test("a page load shows the kept page only when it gets no answer", async () => {
  for (const status of [200, 403, 500]) {
    const worker = await installed(async () => ({ status }));
    assert.equal((await worker.ask("/", "navigate")).status, status);
  }
  const gone = await installed(async () => { throw new Error("no answer"); });
  assert.equal(await gone.ask("/#secret", "navigate"), "kept /away.html?away");
  assert.deepEqual(gone.writes, AWAY);  // nothing about the load is stored
});

test("the worker leaves the panel's other requests alone", async () => {
  const worker = await installed();
  for (const address of ["/page.css", "/page.js", "/about", "/now?from=0,0", "/away.css", "/parts/plate.webp",
    "/parts/key.webp", "http://127.0.0.1:1/away.css?away"]) {
    assert.equal(worker.ask(address), undefined, address);
  }
  assert.equal(await worker.ask("/parts/key.webp?away"), "kept /parts/key.webp?away");
  assert.deepEqual(worker.fetched, []);
  assert.deepEqual(worker.writes, AWAY);
});

// -- the bay ------------------------------------------------------------------ //

// For each number of keys, where each arrow goes from each key.
const MOVES = {
  5: { ArrowUp: [3, 3, 4, 0, 1], ArrowDown: [3, 3, 4, 0, 1], ArrowRight: [1, 2, 3, 4, 0], ArrowLeft: [4, 0, 1, 2, 3] },
  4: { ArrowUp: [2, 3, 0, 1], ArrowDown: [2, 3, 0, 1], ArrowRight: [1, 2, 3, 0], ArrowLeft: [3, 0, 1, 2] },
  3: { ArrowUp: [2, 2, 0], ArrowDown: [2, 2, 0], ArrowRight: [1, 2, 0], ArrowLeft: [2, 0, 1] },
  2: { ArrowUp: [0, 1], ArrowDown: [0, 1], ArrowRight: [1, 0], ArrowLeft: [1, 0] },
};

for (const [count, moves] of Object.entries(MOVES)) {
  test(`the arrow keys move the way they point among ${count} keys`, async () => {
    const { page, rack, latch } = await opened({ about: runbook(AIS.slice(0, count)) });
    latch.click();
    assert.equal(rack.children.length, Number(count));
    const picked = () => rack.children.map((key) => key.attributes["aria-checked"]).join();
    const before = picked();
    for (const [key, to] of Object.entries(moves)) {
      assert.deepEqual(rack.children.map((from) => {
        from.focus();
        from.send("keydown", { key });
        return rack.children.indexOf(page.document.activeElement);
      }), to, key);
    }
    assert.equal(picked(), before);  // here they only move
  });
}

test("the latch says what it is about", async () => {
  const { page, latch } = await opened();
  const says = () => [latch.textContent, latch.attributes["aria-label"]];
  assert.deepEqual(says(), ["", "Open the Droid Bay"]);
  latch.click();
  assert.deepEqual(says(), ["Back", "Back from the Droid Bay"]);
  page.answers = answers({ run_id: "7", state: "running", buttons: ["pause"], parameters: { models: "Codex" } });
  await page.second();
  assert.deepEqual(says(), ["Locked", "Locked: Droid Bay"]);
});

// -- the model picker --------------------------------------------------------- //

const model = (value, newer = "", efforts = ["low", "medium", "high"]) => ({ value, name: value.toUpperCase(), description: "", efforts, newer });

// The usual crew here: each role, its model and effort, and whose work it reviews.
const CREW = [["planner", "new", "high", ""], ["coder", "old", "medium", ""], ["enforcer", "new", "high", "coder"]];

// Some droids have a crew. `value` is what the crew box starts with.
async function crewed({ value = "", byVariable = false, picked = "Codex", ais = AIS, crew = CREW, connects = [], models = () => ({ models: [model("new"), model("quick", "", ["low"]), model("old", "new")] }) } = {}) {
  const about = runbook(ais);
  about.droids.value = about.fields[0].value = picked;
  for (const choice of about.droids.choices.filter((one) => ["ClaudeCode", "Codex", "Gemini", "Copilot", "Qwen"].includes(one.value))) {
    choice.details = { title: choice.value, maker: "", rows: [], note: "" };
    choice.connects = connects.includes(choice.value);
    choice.crew = crew.map(([role, usual, effort, reviews]) => ({ value: role, name: role, description: "", model: usual, effort, reviews }));
  }
  about.fields.push({ name: "crew", value, by_variable: byVariable });
  const all = await opened({ about }, {});
  all.page.answers = { ...answers({ about }), models };
  const { page } = all, face = page.$("droid-bay").querySelector(".press");
  return {
    ...all, face, words: page.$("crew-words"),
    async open() { face.click(); await page.settle(); },
    press(part, number) { page.$(part).children[number].click(); },
    async sent() { return (await all.submit()).at(-1).crew; },
  };
}

test("pressing the medallion picks a model for a role, and the run gets it", async () => {
  const { page, open, press, sent, says } = await crewed();
  await open();
  assert.equal(page.$("models").open, true);
  press("model-list", 1);   // the planner's: it has only low effort
  press("crew", 1);         // the coder, on an older model
  assert.equal(page.$("use-newer").hidden, false);
  page.$("use-newer").click();
  press("efforts", 2);
  assert.match(says.textContent, /2 changed\.$/);
  assert.equal(await sent(), "planner=quick:low, coder=new:high");
});

// What the hologram says of a droid.
const wordsOf = (page, droid) => page.$("droids").querySelectorAll("p").find((one) => one.id === `droid-details-${droid}`).textContent;

test("the hologram says which models are set, not only the usual ones", async () => {
  const { page, open, press, face } = await crewed();
  const says = () => wordsOf(page, "Codex");
  // Its list hasn't come yet, so these have no names.
  assert.match(says(), /planner: new, high effort\. coder: old, medium effort.*Its usual models\. Press the medallion/);
  assert.equal(face.dataset.value, "Codex");  // pointing at it shows the same
  await open();
  press("model-list", 1);
  assert.match(says(), /planner: QUICK, low effort\. coder: OLD, medium effort.*1 changed\. Press the medallion/);
  page.$("usual").click();
  assert.match(says(), /planner: NEW, high effort.*Its usual models/);
});

test("what is usual isn't sent", async () => {
  const { page, open, press, sent, says } = await crewed({ value: "coder = new:high" });
  await open();
  press("model-list", 1);
  page.$("usual").click();
  assert.doesNotMatch(says.textContent, /changed\.$/);
  assert.equal(await sent(), "");
});

test("going back to usual stops a variable from filling it again", async () => {
  const { page, open, sent } = await crewed({ value: "coder=new:high", byVariable: true });
  assert.equal(await sent(), "coder=new:high");
  await open();
  page.$("usual").click();
  assert.equal(await sent(), ",");
});

for (const picked of ["Codex", "Copilot"]) {
  for (const chosen of ["new", "fusion-standard", "fusion-high", "fusion-max"]) {
    test(`${picked}: matching ${chosen} models warn unless Copilot chooses with Fusion`, async () => {
      const { open, press, words } = await crewed({
        picked, ais: [...AIS, "Copilot"], value: `coder=${chosen}, enforcer=${chosen}`,
        models: () => ({ models: [model("new"), model(chosen)] }),
      });
      await open();
      press("crew", 1);
      if (picked === "Copilot" && chosen.startsWith("fusion-")) assert.equal(words.textContent, "");
      else assert.match(words.textContent, /^The coder has the same model as the enforcer/);
    });
  }
}

test("each droid keeps its own models", async () => {
  const { latch, keyOf, sent } = await crewed({ value: "coder=new:high" });
  for (const [droid, crew] of [["ClaudeCode", ""], ["Codex", "coder=new:high"]]) {
    latch.click();
    keyOf(droid).click();
    assert.equal(await sent(), crew);
  }
});

test("a crew that can't be read is sent as it is, so the run can say why", async () => {
  const { open, words, sent } = await crewed({ value: "codr=new" });
  await open();
  assert.match(words.textContent, /can't be read.*codr=new/);
  assert.equal(await sent(), "codr=new");
});

test("a crew is read the way the runbook reads it", async () => {
  for (const [value, crew] of [
    ["coder=codex-max", "coder=codex-max:medium"],  // only Gemini's names end with the effort
    ["coder=new:v1:low", "coder=new:v1:low"],
    ["coder=new:hihg", "coder=new:hihg"], ["coder=new:", "coder=new:"],  // the run refuses these
  ]) {
    assert.equal(await (await crewed({ value })).sent(), crew);
  }
  for (const [value, crew] of [
    ["coder=gemini-x-low", "coder=gemini-x:low"], ["coder=gemini-x-low:high", "coder=gemini-x:high"],
    ["coder=gemini-x", "coder=gemini-x:medium"],
  ]) {
    assert.equal(await (await crewed({ value, picked: "Gemini" })).sent(), crew);
  }
});

test("a crew that can't be read is still there after looking at another droid", async () => {
  const { latch, keyOf, sent, says } = await crewed({ value: "coder=new:hihg", byVariable: true });
  for (const [droid, crew] of [["ClaudeCode", ","], ["Codex", "coder=new:hihg"]]) {
    latch.click();
    keyOf(droid).click();
    assert.equal(await sent(), crew);
  }
  assert.match(says.textContent, /can't be read/);
});

test("another model keeps the effort, or has the nearest below it", async () => {
  for (const [value, efforts, crew] of [
    ["coder=old:low", ["medium", "high", "max"], "coder=big:medium"],  // not the most it can
    ["coder=old:medium", ["low", "high", "xhigh"], "coder=big:low"],
    ["coder=old:high", ["low", "high", "max"], "coder=big:high"],
  ]) {
    const { open, press, sent } = await crewed({ value, models: () => ({ models: [model("big", "", efforts), model("old")] }) });
    await open();
    press("crew", 1);
    press("model-list", 0);
    assert.equal(await sent(), crew);
  }
});

test("a model that isn't in the AI's list keeps the effort it was given", async () => {
  const { page, open, sent } = await crewed({ value: "planner=mine:xhigh", models: noAnswer });
  await open();
  assert.equal(page.$("efforts").children.length, 4);
  page.$("spread").click();
  assert.equal(await sent(), "planner=mine:xhigh, enforcer=mine:xhigh");

  const other = await crewed({ value: "planner=mine:high" });
  await other.open();
  const mine = other.page.$("model-list").children.findIndex((row) => row.querySelector("b").textContent === "mine");
  other.press("model-list", 0);
  other.press("model-list", mine);  // it is still there to go back to
  assert.equal(await other.sent(), "planner=mine:high");
});

test("only a role's own reviewers are said to have its model", async () => {
  const { open, words } = await crewed({ crew: [["planner", "new", "high", ""], ["checker", "old", "high", "planner"], ["coder", "old", "high", ""], ["enforcer", "new", "high", "coder"]] });
  await open();
  assert.equal(words.textContent, "");
  const alone = await crewed({ crew: [["planner", "new", "high", "nobody"]] });
  await alone.open();
  assert.equal(alone.page.$("models").open, true);
});

test("the picker doesn't open over another dialog", async () => {
  const { waiting, answer } = later();
  const { page, open } = await crewed({ models: answer });
  await open();
  page.$("library").showModal();
  for (const one of waiting) one.give({ models: [model("new")] });
  await page.settle();
  assert.equal(page.$("models").open, false);
});

test("the words under the hold and the hologram both say that a crew can't be read", async () => {
  const { page, says } = await crewed({ value: "codr=new" });
  assert.match(says.textContent, /Its crew can't be read\.$/);
  assert.match(wordsOf(page, "Codex"), /Its crew can't be read\. Press the medallion to see why/);
});

test("one press gives everyone but the coder the same model", async () => {
  const { page, open, press, sent } = await crewed();
  await open();
  press("model-list", 1);  // the planner's
  page.$("spread").click();
  assert.equal(await sent(), "planner=quick:low, enforcer=quick:low");
  press("crew", 1);
  assert.equal(page.$("spread").hidden, true);  // the coder's own model isn't for its reviewers
});

test("the older models have a list of their own", async () => {
  const { page, open, press, sent } = await crewed();
  await open();
  const listed = () => page.$("model-list").children.map((row) => row.querySelector("b").textContent);
  assert.deepEqual(listed(), ["NEW", "QUICK"]);
  page.$("older-on").checked = true;
  page.$("older-on").send("change");
  assert.deepEqual(listed(), ["OLD"]);
  press("model-list", 0);
  assert.equal(await sent(), "planner=old:high");
});

const running = (page) => ({ ...page.answers, ...answers({ run_id: "7", state: "running", buttons: ["pause"], parameters: { models: "Codex", crew: "" } }), about: page.answers.about });

test("the picker closes when a run starts, and doesn't open over one", async () => {
  const { page, open } = await crewed();
  await open();
  page.answers = running(page);
  await page.second();
  assert.equal(page.$("models").open, false);

  const { waiting, answer } = later();
  const slow = await crewed({ models: answer });
  await slow.open();  // it waits for the list
  assert.equal(slow.page.$("models").open, false);
  slow.page.answers = running(slow.page);
  await slow.page.second();
  for (const one of waiting) one.give({ models: [model("new")] });
  await slow.page.settle();
  assert.equal(slow.page.$("models").open, false);
});

test("the picker doesn't open for a droid that is no longer picked", async () => {
  const { waiting, answer } = later();
  const { page, open, latch, keyOf } = await crewed({ models: answer });
  await open();
  latch.click();
  keyOf("ClaudeCode").click();
  for (const one of waiting) one.give({ models: [model("new")] });
  await page.settle();
  assert.equal(page.$("models").open, false);
});

test("a parameter called crew is an ordinary box if no droid has roles", async () => {
  const about = runbook();
  about.droids.crew = "night shift";  // as the last run had
  about.fields.push({ name: "crew", value: "day shift", description: "Who is on" });
  const { page, says, submit } = await opened({ about });
  assert.equal(page.$("fields").querySelectorAll("input").length, 1);
  assert.doesNotMatch(says.textContent, /can't be read/);
  assert.equal((await submit()).at(-1).crew, "day shift");
});

test("the picker closes when the page it is about goes", async () => {
  const { page, open, press } = await crewed();
  await open();
  press("crew", 1);
  const about = { ...page.answers.about(), page: 2 };
  page.answers = { ...page.answers, ...answers({ about }) };
  await page.second();
  assert.equal(page.$("models").open, false);
  await open();
  assert.equal(page.$("models").open, true);
});

test("a list that comes while the picker is open is shown everywhere in it", async () => {
  const lists = later();
  const { page, open, press } = await spliced({ models: (query) => String(query).includes("ClaudeCode") ? lists.answer() : { models: [] } });
  await open();
  await press("ais", 0);
  const key = page.$("ais").children[0], tile = page.$("crew").children[0], row = page.$("model-list").children[0];
  row.focus();
  for (const one of lists.waiting) one.give({ models: [model("opus", "newest"), model("newest")] });
  await page.settle();
  assert.equal(page.$("ais").children[0], key);
  assert.match(tile.textContent, /OPUS.*older/);
  assert.match(page.$("crew-words").textContent, /OPUS is an older version/);

  const focused = () => page.document.activeElement;
  assert.notEqual(focused(), row);  // the row is a new one, and the keyboard is on it
  assert.ok(page.$("model-list").contains(focused()) && focused().tabIndex === 0);
  for (const name of ["use-newer", "usual"]) {  // these go, or can't be pressed again
    page.$(name).focus();
    page.$(name).click();
    assert.equal(focused(), page.$("crew").children[0], name);
  }
});

test("the usual models are there when the AI doesn't say", async () => {
  const { page, open, words } = await crewed({ models: noAnswer });
  await open();
  assert.equal(page.$("model-list").children.length, 2);
  assert.match(words.textContent, /didn't say which models it has/);
});

// -- Splice: an AI for each role ------------------------------------------------ //

// Splice starts from Codex's crew, and Claude Code has models of its own. `value` is the crew:
// what its box holds, or what an earlier runbook's run has (`locked`), or what the set hides.
async function spliced({ value = "", locked = false, hidden = false, kept, picked = "Splice", ...more } = {}) {
  const about = runbook(["ClaudeCode", "Codex", "Splice"]);
  const usual = { ClaudeCode: ["opus", "sonnet"], Codex: ["sol", "luna"], Splice: ["sol", "luna"] };
  for (const choice of about.droids.choices) {
    choice.details = { title: choice.value, maker: "", rows: [], note: "" };
    choice.crew = ["planner", "coder"].map((role, at) => (
      { value: role, name: role, description: "", model: usual[choice.value][at], effort: "high", reviews: "", ai: choice.value === "Splice" ? "Codex" : "" }));
  }
  Object.assign(about.droids, { value: picked, kept });
  about.fields = locked ? [] : [{ name: "models", value: picked }, ...(hidden ? [] : [{ name: "crew", value }])];
  if (locked || hidden) about.droids.crew = value;
  const page = openPage({ answers: { ...answers({ about }), models: () => ({ models: [] }), "keep-crew": () => null, ...more } });
  await page.settle();
  return {
    page, words: page.$("crew-words"), start: page.$("start"),
    async open() { page.$("droid-bay").querySelector(".press").click(); await page.settle(); },
    async press(part, number) { page.$(part).children[number].click(); await page.settle(); },
    async sent() {
      page.$("form").send("submit");
      await page.settle();
      return page.asked.filter((one) => one.name === "start").at(-1)?.body.parameters;
    },
  };
}

test("each of Splice's roles can have another AI", async () => {
  const { page, open, press, sent } = await spliced();
  await open();
  assert.equal(page.$("ais").hidden, false);
  assert.equal(page.$("ais").children.length, 2);  // not Splice itself
  await press("crew", 1);
  await press("ais", 0);
  assert.deepEqual(await sent(), { models: "Splice", crew: "coder=ClaudeCode/sonnet:high" });
  assert.match(page.$("crew").children[1].querySelector("img").src, /droid-ClaudeCode/);
  await press("model-list", 0);  // another model of that AI
  assert.equal((await sent()).crew, "coder=ClaudeCode/opus:high");
  await press("ais", 1);
  assert.equal((await sent()).crew, "");  // as it was
});

test("what Splice's box holds is read back", async () => {
  for (const [value, crew] of [["coder = ClaudeCode/opus:low", "coder=ClaudeCode/opus:low"], ["coder=ClaudeCode/opus", "coder=ClaudeCode/opus:high"], ["coder=sol", "coder=Codex/sol:high"], ["coder=Codx/sol", "coder=Codx/sol"]]) {
    assert.equal((await (await spliced({ value })).sent()).crew, crew);
  }
});

test("a droid that isn't a mix has no AIs to pick", async () => {
  const { page, open } = await crewed();
  await open();
  assert.equal(page.$("ais").hidden, true);
});

test("Splice is only held back by the AIs it uses", async () => {
  const { page, start, open, press, words } = await spliced({ checks: checked({ ClaudeCode: "Claude is signed out" }) });
  assert.equal(start.disabled, false);
  await open();
  await press("ais", 0);
  assert.equal(start.disabled, true);
  assert.match(start.title, /Claude is signed out/);
  assert.equal(words.textContent, "Claude is signed out");
  await press("ais", 1);
  assert.equal(start.disabled, false);

  await press("ais", 0);
  page.answers.checks = checked({ ClaudeCode: "Claude is signed out", Codex: SIGNED_OUT });
  page.hear({ type: "focus" });
  await page.settle();
  assert.equal(start.title, `Claude is signed out. ${SIGNED_OUT}`);
  page.answers.checks = checked();
  page.hear({ type: "focus" });  // you signed in, and came back to the open picker
  await page.settle();
  assert.equal(start.disabled, false);
  assert.doesNotMatch(words.textContent, /signed out/);
});

test("a crew that the set hides goes to whichever droid is picked", async () => {
  const { page, start } = await spliced({ value: "coder=ClaudeCode/opus:low", hidden: true, picked: "Codex", checks: checked({ ClaudeCode: "Claude is signed out" }) });
  page.$("droid-bay").querySelector(".latch").click();
  page.$("droid-bay").querySelector(".rack").children.find((key) => key.dataset.value === "Splice").click();
  await page.settle();
  assert.match(wordsOf(page, "Splice"), /coder: opus, low effort/);
  assert.equal(start.disabled, true);
});

test("Splice shows the limit that matters most of the AIs it uses", async () => {
  const used = { ClaudeCode: [["5 hours", 8], ["Week", 50]], Codex: [["5 hours", 9], ["Week", null]] };
  const limits = (query) => ({ limits: used[new URLSearchParams(String(query).split("?").at(-1)).get("of")].map(([name, much]) => ({ name, used: much, resets: null })) });
  const { page, open, press } = await spliced({ limits });
  const shown = () => page.$("limits").children.map((row) => row.textContent);
  assert.deepEqual(shown(), ["Codex · 5 hours9% used"]);  // it is all Codex
  await open();
  await press("ais", 0);
  assert.deepEqual(shown(), ["ClaudeCode · week50% used"]);
  used.Codex[0][1] = 11;  // 5 hours counts five times: 11% is more than 50% of a week
  await press("ais", 1);
  await press("ais", 0);
  assert.deepEqual(shown(), ["Codex · 5 hours11% used"]);
  for (const [week, fiveHours, wins] of [[89, 89, "Codex · 5 hours89% used"], [90, 89, "ClaudeCode · week90% used"], [100, 95, "ClaudeCode · week100% used"]]) {
    used.ClaudeCode[1][1] = week;
    used.Codex[0][1] = fiveHours;
    await press("ais", 1);
    await press("ais", 0);
    assert.deepEqual(shown(), [wins]);
  }
});

test("Splice says so when no limit can be read", async () => {
  const { page } = await spliced();
  assert.deepEqual(page.$("limits").children.map((row) => row.textContent), ["LimitsNot available"]);
});

test("a later runbook shows the crew that the run has", async () => {
  const { page } = await spliced({ value: "coder=ClaudeCode/sonnet:low", locked: true });
  assert.match(wordsOf(page, "Splice"), /coder: sonnet, low effort.*1 changed for this run/);
  const face = page.$("droid-bay").querySelector(".press");
  assert.deepEqual([face.hidden, face.getAttribute("aria-disabled")], [false, "true"]);  // to point at, not to press
  face.click();
  await page.settle();
  assert.equal(page.$("models").open, false);
});

// -- what is kept for next time ------------------------------------------------- //

const KEPT = { Splice: "coder=ClaudeCode/opus:low", Codex: "coder=sol:low" };

test("each press saves that droid's picks, and going back to usual clears them", async () => {
  const { page, open, press } = await spliced();
  const saved = () => page.asked.filter((one) => one.name === "keep-crew").map((one) => one.body);
  await open();
  await press("crew", 1);
  assert.deepEqual(saved(), []);  // looking changes nothing
  await press("ais", 0);
  await press("efforts", 0);
  page.$("usual").click();
  await page.settle();
  assert.deepEqual(saved(), ["coder=ClaudeCode/sonnet:high", "coder=ClaudeCode/sonnet:low", ""].map((crew) => ({ droid: "Splice", crew })));
});

test("what was kept comes back for each droid", async () => {
  const { page, sent } = await spliced({ kept: KEPT });
  assert.equal((await sent()).crew, KEPT.Splice);
  page.$("droid-bay").querySelector(".latch").click();
  page.$("droid-bay").querySelector(".rack").children.find((key) => key.dataset.value === "Codex").click();
  await page.settle();
  assert.deepEqual(await sent(), { models: "Codex", crew: KEPT.Codex });
  assert.ok(!page.asked.some((one) => one.name === "keep-crew"));  // it is there already
});

test("a crew that the runbook set gives, or that a run has, beats what was kept", async () => {
  assert.equal((await (await spliced({ kept: KEPT, value: "planner=ClaudeCode/opus:high" })).sent()).crew, "planner=ClaudeCode/opus:high");
  const { page } = await spliced({ kept: KEPT, locked: true });  // the run has the usual one
  assert.doesNotMatch(page.$("droid-says").textContent, /changed/);
});

test("during a run, only the droid that has it is said to be changed for it", async () => {
  const { page } = await spliced({ kept: KEPT });
  assert.match(wordsOf(page, "Codex"), /1 changed\. Press the medallion/);
  const { about } = page.answers;
  page.answers = { ...page.answers, ...answers({ run_id: "7", state: "running", buttons: ["pause"], parameters: { models: "Splice", crew: KEPT.Splice } }), about };
  await page.second();
  assert.match(wordsOf(page, "Splice"), /1 changed for this run/);
  assert.doesNotMatch(wordsOf(page, "Codex"), /changed/);
});

test("kept picks that can't be read are left out", async () => {
  assert.equal((await (await spliced({ kept: { Splice: "nobody=x" } })).sent()).crew, "");
});

test("it says so when picks can't be saved", async () => {
  const { page, open, press, sent } = await spliced({ "keep-crew": noAnswer });
  await open();
  await press("ais", 0);
  const says = () => page.$("trouble").textContent;
  assert.match(says(), /couldn't be saved/);
  page.$("trouble").dataset.from = "looking";  // as it is after the panel has been away
  await press("ais", 1);
  await page.second();
  assert.match(says(), /couldn't be saved/);
  page.answers["keep-crew"] = () => null;
  await press("ais", 0);
  assert.equal(says(), "");
  assert.equal((await sent()).crew, "planner=ClaudeCode/opus:high");
});

test("a save that is refused leaves the words about connecting again", async () => {
  const refused = () => ({ status: 403, body: { message: "No" } });
  const { page, open, press } = await spliced({ "keep-crew": refused });
  await open();
  page.answers.now = refused;
  await page.second();
  assert.equal(page.$("landing").open, true);
  await press("ais", 0);
  assert.equal(page.$("trouble").textContent, "");
});

test("limits that come after the droids have gone are ignored", async () => {
  const { waiting, answer } = later();
  const { page } = await spliced({ limits: answer });
  page.answers = answers({ about: runbook(null, 2) });
  await page.second();
  for (const one of waiting) one.give({ limits: [{ name: "Week", used: 50, resets: null }] });
  await page.settle();  // it would fail here, looking for the droid's name
  assert.equal(page.$("droids").hidden, true);
});

test("without a crew box the hologram doesn't say to press the medallion", async () => {
  const about = runbook(["Codex", "Grok"]);
  about.droids.choices[0].crew = [{ value: "coder", name: "coder", description: "", model: "sol", effort: "low", reviews: "", ai: "" }];
  about.droids.choices[0].details = { title: "Codex", maker: "", rows: [], note: "Its usual team." };
  const { page } = await opened({ about });
  assert.match(wordsOf(page, "Codex"), /Its usual team\.$/);
});

test("the medallion can't be pressed without a crew, or while a run has it", async () => {
  const bare = await opened();
  assert.equal(bare.page.$("droid-bay").querySelector(".press").hidden, true);
  const { page, face, open } = await crewed();
  assert.equal(face.hidden, false);
  page.answers = { ...page.answers, ...answers({ run_id: "7", state: "running", buttons: ["pause"], parameters: { models: "Codex", crew: "" } }), about: page.answers.about };
  await page.second();
  await open();
  assert.equal(page.$("models").open, false);
});

test("the medallion says who has each role in a runbook that can't change them", async () => {
  const about = runbook(["Codex"]);
  about.droids.choices[0].crew = [{ value: "coder", name: "coder", description: "", model: "sol", effort: "low", reviews: "", ai: "" }];
  about.droids.choices[0].details = { title: "Codex", maker: "", rows: [], note: "" };
  const { page } = await opened({ about });
  const face = page.$("droid-bay").querySelector(".press");
  const shows = () => [face.hidden, face.dataset.value, face.getAttribute("aria-disabled")];
  assert.deepEqual(shows(), [false, "Codex", "true"]);
  page.answers = { ...page.answers, ...answers({ run_id: "7", state: "running", buttons: ["pause"], parameters: { models: "Codex" } }), about };
  await page.second();
  assert.deepEqual(shows(), [false, "Codex", "true"]);
  assert.match(wordsOf(page, "Codex"), /coder: sol, low effort/);
  face.click();
  await page.settle();
  assert.equal(page.$("models").open, false);
});

test("New job is offered for a set, and asks before leaving finished work behind", async () => {
  const about = { ...runbook(), set: { name: "s", at: 0, runbooks: ["Plan", "Build"], environments: [] } };
  const boards = [{ state: "succeeded", stages: [] }, { state: "ready", stages: [] }];
  const { page, count } = await opened({ about, boards });
  assert.equal(page.$("new-job").hidden, false);
  page.answers["new-job"] = () => ({});
  page.$("new-job").send("click");
  await page.settle();
  assert.equal(page.$("ask").open, true);
  assert.match(page.$("ask-says").textContent, /Plan finished, but Build hasn't/);
  page.$("ask-no").send("click");
  await page.settle();
  assert.deepEqual([page.$("ask").open, count("new-job")], [false, 0]);
});

test("New job asks the server once you say yes, and a runbook alone has no such button", async () => {
  const about = { ...runbook(), set: { name: "s", at: 0, runbooks: ["Plan", "Build"], environments: [] } };
  const boards = [{ state: "succeeded", stages: [] }, { state: "ready", stages: [] }];
  const { page, count } = await opened({ about, boards });
  page.answers["new-job"] = () => ({});
  page.$("new-job").send("click");
  page.$("ask-yes").send("click");
  await page.settle();
  assert.equal(count("new-job"), 1);
  assert.equal((await opened({})).page.$("new-job").hidden, true);
});

test("the centre panel names the runbook, and keeps a command behind Show fix", async () => {
  const about = { ...runbook(), set: { name: "s", at: 1, runbooks: ["Plan", "Release"], environments: [] } };
  const boards = [{ state: "succeeded", stages: [] }, { state: "changed", stages: [] }];
  const { page } = await opened({ about, boards, state: "changed", message: "It moved.", command: "repin 7" });
  assert.equal(page.$("runbook-title").textContent, "Release");
  assert.equal(page.$("why").textContent, "It moved.");
  assert.equal(page.$("command").hidden, true);
  page.$("show-fix").send("click");
  assert.equal(page.$("command").hidden, false);
});

// -- where a droid is reached -------------------------------------------------- //

// What the server says of a connection. The page draws whatever it is given, so these aren't
// the boxes of any real droid.
const box = (name, more = {}) => ({ name, label: name.toUpperCase(), value: "", secret: false, kept: false, hint: "", ...more });
const link = (more = {}) => ({
  on: false, brief: "Not connected", says: "Say where.", models: [], model: "",
  boxes: [box("where", { value: "http://usual", hint: "Such as this" }), box("secret", { secret: true, hint: "If it has one" })], ...more,
});
const two = [model("m-1"), model("m-2")];

// The picker, open on a droid that has to be connected and isn't.
async function unlinked(more = {}) {
  const all = await crewed({
    ais: ["Qwen", "Codex"], picked: "Qwen", connects: ["Qwen"], crew: CREW.map(([role, , ...rest]) => [role, "", ...rest]), models: () => ({ models: [] }), ...more });
  const { page } = all, about = page.answers.about();
  page.answers.checks = checked({ Qwen: "Qwen isn't connected" });
  page.answers.connection = () => link();
  page.hear({ type: "focus" });  // it asks again what stops each droid
  await page.settle();
  await all.open();
  const sees = (id) => page.$(id).children.map((row) => row.children[1].textContent);
  const type = (label, text) => {
    const input = page.$("link-boxes").children.find((row) => row.textContent === label).children[1];
    input.value = text;
    input.send("input");
  };
  // From now on the server has the droid connected, with this as its usual model.
  const connectedAs = (usual) => {
    const now = structuredClone(about);
    for (const role of now.droids.choices[0].crew) role.model = usual;
    Object.assign(page.answers, { about: () => now, checks: checked(), models: () => ({ models: two }) });
  };
  const connect = async () => { page.$("link-pane").send("submit"); await page.settle(); };
  const holds = () => page.$("link-boxes").children.map((row) => row.children[1]).map(({ type: kind, value, placeholder }) => [kind, value, placeholder]);
  return { ...all, sees, type, holds, connect, connectedAs };
}

test("a droid that isn't connected opens on its connection, and one with none has no tile", async () => {
  const { page, start, holds } = await unlinked();
  assert.equal(start.disabled, true);
  assert.equal(page.$("models").open, true);
  assert.deepEqual(["link", "link-pane", "connect", "role-pane", "usual"].map((id) => page.$(id).hidden), [false, false, false, true, true]);
  assert.equal(page.$("link-says").textContent, "Say where.");
  assert.equal(page.$("link-brief").textContent, "Not connected");
  assert.ok(page.$("link-bulb").classList.contains("bad"));
  assert.deepEqual(holds(), [["text", "http://usual", "Such as this"], ["password", "", "If it has one"]]);
  assert.equal(page.$("link-models").hidden, true);
  assert.match(page.$("crew").textContent, /No model yet/);
  assert.match(wordsOf(page, "Qwen"), /planner: No model yet\./);

  const codex = await crewed();
  await codex.open();
  assert.deepEqual(["link", "link-pane", "role-pane"].map((id) => codex.page.$(id).hidden), [true, true, false]);
});

test("connecting, then picking a model, lets Run go and gives every role that model", async () => {
  const { page, start, press, sees, type, connect, connectedAs, sent } = await unlinked();
  page.answers.connect = () => link({ models: two, says: "Pick one.", brief: "Pick a model" });
  type("SECRET", " s3cret ");
  await connect();
  assert.deepEqual(page.asked.find((one) => one.name === "connect").body, { droid: "Qwen", given: { where: "http://usual", secret: "s3cret" } });
  assert.deepEqual(sees("link-models"), ["M-1", "M-2"]);
  assert.equal(start.disabled, true);

  page.answers["choose-model"] = () => link({ on: true, models: two, model: "m-2", says: "Connected.", brief: "Connected" });
  connectedAs("m-2");
  press("link-models", 1);
  await page.settle();
  assert.deepEqual(page.asked.find((one) => one.name === "choose-model").body, { droid: "Qwen", model: "m-2" });
  assert.equal(start.disabled, false);  // nobody had to leave the window and come back
  assert.ok(page.$("link-bulb").classList.contains("good"));
  assert.equal(page.$("crew-words").textContent, "");
  assert.match(page.$("crew").textContent, /plannerM-2high effort/);

  press("crew", 0);  // the lit role: pressing it leaves the connection
  assert.deepEqual(["link-pane", "role-pane"].map((id) => page.$(id).hidden), [true, false]);
  assert.deepEqual(sees("model-list"), ["M-1", "M-2"]);
  press("model-list", 0);
  assert.equal(await sent(), "planner=m-1:high");  // only what isn't usual
});

test("what was typed outlasts a refusal, and a secret is never shown", async () => {
  const { page, type, holds, connect } = await unlinked();
  type("WHERE", "http://mine");
  type("SECRET", "s3cret");
  page.answers.connect = () => link({ says: "It refused the key." });
  await connect();
  assert.equal(page.$("link-says").textContent, "It refused the key.");
  assert.deepEqual(holds(), [["text", "http://mine", "Such as this"], ["password", "s3cret", "If it has one"]]);

  page.answers.connect = () => link({
    on: true, models: [model("m-1")], model: "m-1", says: "Connected.",
    boxes: [box("where", { value: "http://mine" }), box("secret", { secret: true, kept: true })] });
  await connect();
  assert.deepEqual(holds(), [["text", "http://mine", ""], ["password", "", "Kept. Type to replace it"]]);
});

test("the key to press next is the one that is lit", async () => {
  const { page, press, type, connect, connectedAs } = await unlinked();
  const keys = () => ["connect", "models-done"].map((id) => [page.$(id).textContent, page.$(id).classList.contains("main")]);
  const lit = () => keys().map(([, on]) => on);
  assert.deepEqual(keys()[0], ["Connect", true]);
  page.answers.connect = () => link({ models: two, says: "Pick one.", brief: "Pick a model" });
  await connect();
  assert.equal(keys()[0][0], "Check again");
  assert.deepEqual(lit(), [false, false]);  // a model has to be picked first

  page.answers["choose-model"] = () => link({ on: true, models: two, model: "m-1" });
  connectedAs("m-1");
  press("link-models", 0);
  await page.settle();
  assert.deepEqual(lit(), [false, true]);
  type("SECRET", "new");
  assert.equal(keys()[0][0], "Connect");
  assert.deepEqual(lit(), [true, false]);
  type("SECRET", "");
  assert.deepEqual(lit(), [false, true]);  // taken back, so there is nothing to use
  type("WHERE", "http://other");
  assert.deepEqual(lit(), [true, false]);
  press("crew", 1);
  assert.deepEqual(lit()[1], false);  // a role's own page is as it was
});

for (const [what, risk, brief, lamp] of [
  ["isn't private", "some", "Not private", "some"], ["has no key", "high", "No key", "high"], ["is safe", "", "Connected", "good"],
]) {
  test(`a connection that works and ${what} says so on its tile, before it is opened`, async () => {
    const { page, open } = await crewed({ ais: ["Qwen"], picked: "Qwen", connects: ["Qwen"] });
    page.answers.connection = () => link({ on: true, risk, brief, says: "Mind this.", models: two, model: "m-1" });
    await open();
    assert.equal(page.$("link-pane").hidden, true);  // a role is showing
    assert.equal(page.$("link-brief").textContent, brief);
    assert.ok(page.$("link-bulb").classList.contains(lamp));
    page.$("link-tile").click();
    await page.settle();
    assert.ok(page.$("link-screen").classList.contains(lamp));
    assert.equal(page.asked.filter((one) => one.name === "connection").length, 1);
    assert.ok(page.$("models-done").classList.contains("main"));  // it can still be used
  });
}

test("each time the picker opens, it asks again how the connection is", async () => {
  const { page, open } = await crewed({ ais: ["Qwen"], picked: "Qwen", connects: ["Qwen"] });
  const tile = () => [page.$("link-brief").textContent, page.$("link-bulb").className];
  page.answers.connection = () => link({ on: true, brief: "Connected", says: "Fine.", models: two, model: "m-1" });
  await open();
  assert.deepEqual(tile(), ["Connected", "bulb good"]);

  page.$("models").close();
  page.answers.connection = () => link({ says: "Nothing answers." });  // the server has stopped
  await open();
  assert.deepEqual(tile(), ["Not connected", "bulb bad"]);
  page.$("link-tile").click();
  await page.settle();
  assert.equal(page.$("link-says").textContent, "Nothing answers.");
});

test("what else is worth knowing is under the warning, and goes with the answer it came in", async () => {
  const { page, connect } = await unlinked();
  const note = () => [page.$("link-note").hidden, page.$("link-note").textContent];
  const none = [true, ""], noted = [false, "It lists 145."];
  const answer = (more) => { page.answers.connect = () => link({ on: true, risk: "high", says: "No key.", models: two, model: "m-1", ...more }); };
  assert.deepEqual(note(), none);  // an answer without one

  answer({ note: "It lists 145." });
  await connect();
  assert.equal(page.$("link-says").textContent, "No key.");
  assert.deepEqual(note(), noted);

  answer({ note: "" });
  const asking = connect();
  assert.deepEqual(note(), none);  // while it asks
  await asking;
  assert.deepEqual(note(), none);

  answer({ note: "It lists 145." });
  await connect();
  assert.deepEqual(note(), noted);
  page.answers.connect = noAnswer;
  await connect();
  assert.equal(page.$("link-says").textContent, "The panel isn't answering.");
  assert.deepEqual(note(), none);
});

test("a connection the panel can't change says why, and stays as it was", async () => {
  const { page, holds, connect } = await unlinked();
  const before = holds();
  page.answers.connect = () => ({ status: 409, body: { message: "A run is going" } });
  await connect();
  assert.equal(page.$("link-says").textContent, "A run is going");
  assert.deepEqual(holds(), before);
  page.answers.connect = noAnswer;
  await connect();
  assert.equal(page.$("link-says").textContent, "The panel isn't answering.");
  assert.equal(page.$("connect").disabled, false);
});

test("a model with no efforts has no gauge, so it can't be set to what does nothing", async () => {
  const { page, open, press } = await crewed({ models: () => ({ models: [model("new", "", []), model("old")] }) });
  await open();
  assert.deepEqual(["effort-word", "efforts"].map((id) => page.$(id).hidden), [true, true]);
  assert.doesNotMatch(page.$("crew").children[0].textContent, /effort/);
  press("crew", 1);
  assert.equal(page.$("efforts").hidden, false);
});
