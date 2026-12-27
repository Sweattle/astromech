// What the panel's page does, tried by running its own scripts on a fake page.
// test_panel.py runs this. By hand: node tests/panel_page.js
"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { openPage } = require("./fake_page.js");

const AIS = ["ClaudeCode", "Codex", "Grok", "Gemini"];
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

// -- what holds Run back --------------------------------------------------- //

test("Splice can be looked at, but not run", async () => {
  const { page, start, latch, keyOf, submit } = await opened();
  assert.equal(start.disabled, false);
  latch.click();
  keyOf("Splice").click();
  assert.equal(keyOf("Splice").attributes["aria-checked"], "true");
  assert.equal(start.disabled, true);
  assert.match(start.title, /Splice isn't available yet/);
  assert.deepEqual(await submit(), []);  // Enter in a box doesn't get past it
  assert.ok(!page.asked.some((one) => one.address === "limits?of=Splice"));  // it has no value

  latch.click();
  keyOf("Grok").click();
  await page.settle();
  assert.equal(start.disabled, false);
  assert.deepEqual(await submit(), [{ models: "Grok" }]);
});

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

test("without a key it asks for nothing", async () => {
  const { page } = await opened({}, { hash: "" });
  await page.second();
  assert.deepEqual(page.asked, []);
  assert.match(page.$("trouble").textContent, /isn't connected/);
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
    const { page, rack, latch } = await opened({ about: runbook(AIS.slice(0, count - 1)) });  // and Splice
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

// Codex and Claude Code each have a crew. `value` is what the crew box starts with.
async function crewed({ value = "", byVariable = false, models = () => ({ models: [model("new"), model("quick", "", ["low"]), model("old", "new")] }) } = {}) {
  const about = runbook();
  for (const choice of about.droids.choices.slice(0, 2)) {
    choice.details = { title: choice.value, maker: "", rows: [], note: "" };
    choice.crew = [["planner", "new", "high", ""], ["coder", "old", "medium", ""], ["enforcer", "new", "high", "coder"]]
      .map(([role, usual, effort, reviews]) => ({ value: role, name: role, description: "", model: usual, effort, reviews }));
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

test("the hologram says which models are set, not only the usual ones", async () => {
  const { page, open, press, face } = await crewed();
  const says = () => page.$("droids").querySelectorAll("p").find((one) => one.id === "droid-details-Codex").textContent;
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

test("a coder with its reviewer's model is pointed out", async () => {
  const { open, press, words } = await crewed({ value: "coder=new" });
  await open();
  press("crew", 1);
  assert.match(words.textContent, /^The coder has the same model as the enforcer/);
});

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

test("the usual models are there when the AI doesn't say", async () => {
  const { page, open, words } = await crewed({ models: noAnswer });
  await open();
  assert.equal(page.$("model-list").children.length, 2);
  assert.match(words.textContent, /didn't say which models it has/);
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
