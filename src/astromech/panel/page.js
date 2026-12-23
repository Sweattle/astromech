// The panel: shows where the run is, and sends button presses.
// Everything from the run goes in through textContent, so it can't act as HTML.
"use strict";

const EVERY_MS = 1000;
const KEY = location.hash.slice(1);
const STATES = {
  ready: "Ready", running: "Running", waiting: "Needs your OK", succeeded: "Done",
  failed: "Failed", paused: "Paused", stopped: "Stopped", changed: "Runbook changed",
  unknown: "Needs a look",
};
const STAGES = {
  completed: "Done", stopped: "Stopped", "in-progress": "Running", intended: "Starting", failed: "Failed",
  "not-started": "Not started",
};
const UNDO = {
  reversible: "Can be undone", "read-only": "Only reads",
  irreversible: "Can't be undone", "point-of-no-return": "Can't be undone",
};

const ALL = "All";
const RUN = "Run";  // Astromech's own output
const LEVELS = { 2: "warning", 3: "error" };

const $ = (id) => document.getElementById(id);
const buttons = { start: $("start"), approve: $("approve"), "carry-on": $("carry-on"), new: $("new") };

let about = null;      // the runbook, its inputs and who you are
let now = null;        // where the run is
let boxes = new Map(); // input name -> its box
let resource = null;   // the "acts on" box
let pressing = false;
let logName = "";
let after = [0, 0];    // how much of each log file we have
let rows = [];         // {line, element} for every log line
let chosen = "All";    // whose lines are showing
const streams = new Map();  // who -> their button

async function ask(path, body) {
  const options = { headers: { "X-Astromech-Key": KEY } };
  if (body) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const answer = await fetch(path, options);
  const said = await answer.json();
  if (!answer.ok) {
    const error = new Error(said.message);
    error.answered = true;
    throw error;
  }
  return said;
}

function element(name, text, className = "") {
  const made = document.createElement(name);
  made.textContent = text;
  made.className = className;
  return made;
}

function addBox(name, help, value, required) {
  const label = element("label", name);
  const box = document.createElement("input");
  box.value = value;
  box.required = required;
  box.autocomplete = "off";
  box.spellcheck = false;
  if (help) label.append(element("span", help));
  label.append(box);
  $("fields").append(label);
  return box;
}

function build() {
  $("runbook").textContent = about.runbook;
  document.title = `${about.runbook} - Astromech`;
  $("no-list").hidden = about.lists_inputs;
  resource = addBox("Acts on", "What this run works on. Two runs can't work on the same thing at once.",
    about.resource, true);
  for (const field of about.fields) {
    const usual = field.default ? `Left empty, it uses "${field.default}".` : "";
    const help = [field.description, usual].filter(Boolean).join(" ");
    boxes.set(field.name, addBox(field.name, help, field.value, field.required && field.default === null));
  }
}

function stageState(stage) {
  const state = stage.state ?? "not-started";
  if (stage.id !== now.stage || state === "completed") return state;
  if (now.state === "waiting" || now.state === "failed") return now.state;
  // Its record still says it's going, but nothing is running it.
  return now.state !== "running" && state !== "not-started" ? "stopped" : state;
}

function showStages() {
  $("stages").replaceChildren(...now.stages.map((stage) => {
    const state = stageState(stage);
    const waiting = state === "waiting";
    const item = element("li", "", state);
    item.append(element("b", stage.id), element("span", waiting ? "Needs your OK" : STAGES[state] ?? state));
    if (stage.gated && !stage.approved_by && !waiting) item.append(element("span", "Asks first"));
    if (stage.approved_by) item.append(element("span", `Approved by ${stage.approved_by}`));
    return item;
  }));
}

function showApproval() {
  const waiting = now.state === "waiting";
  $("needs-you").hidden = !waiting;
  $("form").hidden = waiting;  // the question shows the same values
  if (!waiting) return;
  const stage = now.stages.find((one) => one.id === now.stage);
  $("asks").textContent = `The next stage is "${stage.id}". Approve it and the run carries on.`;
  const facts = [["Undo", UNDO[stage.reversibility] ?? stage.reversibility], ["Acts on", now.resource],
    ...Object.entries(now.inputs), ["Approved as", about.user]];
  $("what").replaceChildren(...facts.flatMap(([name, value]) => [element("dt", name), element("dd", value)]));
}

function showOutcome() {
  const titles = {
    ready: "It didn't start", succeeded: "All done", failed: "It failed", paused: "It's paused",
    stopped: "It stopped", changed: "The runbook changed", unknown: "Someone needs to look",
  };
  const shown = now.state === "succeeded" || (now.state in titles && Boolean(now.message));
  $("outcome").hidden = !shown;
  $("outcome-title").textContent = titles[now.state] ?? "";
  $("why").textContent = now.message ?? "Every stage finished.";
  $("command").textContent = now.command ?? "";
  $("command").hidden = !now.command;
}

function showBoxes() {
  if (now.inputs) {
    resource.value = now.resource;
    for (const [name, box] of boxes) box.value = now.inputs[name] ?? "";
  }
  const locked = now.run_id !== null;
  for (const box of [resource, ...boxes.values()]) box.disabled = locked;
}

function showButtons() {
  for (const [name, button] of Object.entries(buttons)) {
    button.hidden = !now.buttons.includes(name);
    button.disabled = pressing;
  }
}

function choose(name) {
  chosen = name;
  for (const row of rows) row.element.hidden = name !== ALL && row.line.who !== name;
  for (const [who, button] of streams) button.setAttribute("aria-pressed", String(who === name));
  $("log").scrollTop = $("log").scrollHeight;
}

function addStream(name) {
  const button = element("button", name);
  button.type = "button";
  button.addEventListener("click", () => choose(name));
  streams.set(name, button);
  $("streams").append(button);
  $("streams").hidden = streams.size < 3;  // with one speaker there's nothing to pick
}

function addLine(line) {
  if (line.who === ALL) line.who = RUN;  // "All" is the page's own word
  if (!streams.has(line.who)) addStream(line.who);
  const row = element("div", "", LEVELS[line.level]);
  const colour = ([...streams.keys()].indexOf(line.who) - 1) % 6;
  row.append(element("time", line.time.slice(0, 8)), element("b", line.who, `speaker-${colour}`), element("span", line.text));
  rows.push({ line, element: row });
  $("log").append(row);
}

function showLog(log) {
  const box = $("log");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  const top = box.scrollTop;
  if (log.restarted) {
    rows = [];
    streams.clear();
    box.replaceChildren();
    $("streams").replaceChildren();
    chosen = ALL;
    addStream(ALL);
  }
  logName = log.log;
  after = log.after;
  if (!log.lines.length && !log.restarted) return;
  log.lines.forEach(addLine);
  choose(chosen);
  if (!atBottom) box.scrollTop = top;
}

function trouble(message) {
  $("trouble").textContent = message ?? "";
  $("trouble").hidden = !message;
}

async function look() {
  const said = await ask(`now?from=${after.join()}&log=${encodeURIComponent(logName)}`);
  const { log, ...news } = said;
  showLog(log);
  // Drawing only what changed keeps the keyboard focus and a screen reader's place.
  if (JSON.stringify(news) !== JSON.stringify(now)) {
    now = news;
    $("run-id").textContent = now.run_id ?? "";
    $("state").textContent = STATES[now.state];
    showStages();
    showApproval();
    showOutcome();
    showBoxes();
  }
  showButtons();
}

let looking = Promise.resolve();
function lookOnce() {  // one at a time, or a log line could be added twice
  looking = looking.then(look, look);
  return looking;
}

async function keepLooking() {
  try {
    if (about === null) {
      about = await ask("about");
      build();
    }
    await lookOnce();
    if ($("trouble").dataset.from === "looking") trouble(null);
  } catch (error) {
    now = null;
    for (const button of Object.values(buttons)) button.disabled = true;
    $("state").textContent = "Not connected";
    trouble(error.answered ? error.message
      : "The panel isn't answering. If you closed it, a run that was going is still going.");
    $("trouble").dataset.from = "looking";
  }
  setTimeout(keepLooking, EVERY_MS);
}

async function press(path, body) {
  if (pressing) return;
  pressing = true;
  showButtons();
  try {
    trouble(null);
    await ask(path, body);
  } catch (error) {
    trouble(error.answered ? error.message : "The panel isn't answering.");
    $("trouble").dataset.from = "pressing";
  }
  try { await lookOnce(); } catch { /* the next look says so */ }
  pressing = false;
  if (now) showButtons();
}

$("form").addEventListener("submit", (event) => {
  event.preventDefault();
  const inputs = Object.fromEntries([...boxes].map(([name, box]) => [name, box.value]));
  press("start", { inputs, resource: resource.value });
});
buttons.approve.addEventListener("click", () => press("approve", { run_id: now.run_id, stage: now.stage }));
buttons["carry-on"].addEventListener("click", () => press("carry-on", { run_id: now.run_id }));
buttons.new.addEventListener("click", () => press("new", { run_id: now.run_id }));

keepLooking();
