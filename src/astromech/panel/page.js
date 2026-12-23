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
let stageShown = null;    // the port turns when this changes
let twist = 0;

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
  $("fields").classList.toggle("many", boxes.size > 2);
}

function stageState(stage) {
  const state = stage.state ?? "not-started";
  if (stage.id !== now.stage || state === "completed") return state;
  if (now.state === "waiting" || now.state === "failed") return now.state;
  // Its record still says it's going, but nothing is running it.
  return now.state !== "running" && state !== "not-started" ? "stopped" : state;
}

// Sizes the console so all of it fits in the window. A phone is too small for
// that, so there it scrolls.
const NARROW = matchMedia("(max-width: 680px)");
const SMALLEST = 0.6;  // any smaller and nobody could read it
const LARGEST = 1.6;
let fitted = LARGEST;

function fit() {
  const root = document.documentElement;
  root.style.setProperty("--fit", 1);
  if (NARROW.matches) return;
  const whole = $("console");
  const across = innerWidth / whole.offsetWidth;
  const down = (innerHeight - 16) / whole.offsetHeight;
  // Above its usual size, it leaves room for the lights on the walls.
  const wide = Math.max(Math.min(across * 0.98, 1), across * 0.84);
  // During a run it only gets smaller, so it doesn't jump about.
  fitted = Math.max(SMALLEST, Math.min(fitted, wide, down));
  root.style.setProperty("--fit", fitted);
  root.classList.toggle("no-room", innerWidth - whole.offsetWidth * fitted < 150);
}

function fitAgain() {
  fitted = LARGEST;
  fit();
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
  const done = now.stages.filter((stage) => stage.state === "completed").length;
  const two = (number) => String(number).padStart(2, "0");
  const at = now.run_id === null ? 0 : Math.min(done + 1, now.stages.length);
  $("count-now").textContent = `${two(at)}/${two(now.stages.length)}`;
}

function showLights() {
  const waiting = now.state === "waiting";
  const bad = ["failed", "stopped", "changed", "unknown"].includes(now.state);
  $("red-light").classList.toggle("on", bad);
  $("blue-light").classList.toggle("on", waiting);
  $("port").classList.toggle("going", now.state === "running");
  $("lights-say").textContent = waiting ? `${now.stage} needs your OK. Read what it will do, then press Approve.`
    : bad ? "Something went wrong. The middle of the panel says what." : "Nothing needs you right now.";
  const stage = now.state === "running" ? now.stage ?? "" : null;
  if (stage !== null && stage !== stageShown) turnPort();
  stageShown = stage;
}

function turnPort() {
  twist += (Math.random() < 0.3 ? -1 : 1) * (70 + Math.random() * 80);
  $("port").style.setProperty("--twist", `${twist.toFixed(1)}deg`);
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
  for (const [name, button] of Object.entries(buttons)) button.disabled = pressing || !now.buttons.includes(name);
  buttons.new.hidden = !now.buttons.includes("new");
  // Both sit in the middle of the port, so only one of them shows.
  buttons["carry-on"].hidden = !now.buttons.includes("carry-on");
  buttons.start.hidden = !buttons["carry-on"].hidden;
  buttons.start.textContent = now.state === "running" ? "Running" : "Run";
}

function choose(name) {
  chosen = name;
  for (const row of rows) row.element.hidden = name !== ALL && row.line.who !== name;
  for (const [who, button] of streams) button.setAttribute("aria-pressed", String(who === name));
  // The small screen shows the end of the stream you picked.
  $("last-lines").replaceChildren(...rows.filter((row) => !row.element.hidden).slice(-11)
    .map(({ line }) => element("span", line.who === RUN ? line.text : `${line.who}: ${line.text}`, LEVELS[line.level])));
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
  fit();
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
    showLights();
    showApproval();
    showOutcome();
    showBoxes();
    showButtons();
    if (now.run_id === null) fitAgain();
    else fit();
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
$("open-log").addEventListener("click", () => {
  $("log-side").showModal();
  $("log").scrollTop = $("log").scrollHeight;
});
$("close-log").addEventListener("click", () => $("log-side").close());

function screenColour(colour) {
  document.documentElement.dataset.screen = colour;
  for (const lamp of $("lamps").children) lamp.setAttribute("aria-pressed", lamp.dataset.colour === colour);
}
$("lamps").addEventListener("click", (event) => {
  if (event.target.dataset.colour) screenColour(event.target.dataset.colour);
});
screenColour("green");
addEventListener("resize", fitAgain);

const pen = $("snow").getContext("2d");
const snow = pen.createImageData(150, 100);
function letItSnow() {
  for (let i = 0; i < snow.data.length; i += 4) {
    const bright = Math.random() * 255;
    snow.data.set([bright * 0.6, bright * 0.8, bright, 255], i);
  }
  pen.putImageData(snow, 0, 0);
}
letItSnow();
if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
  setInterval(() => { if (!document.hidden) letItSnow(); }, 80);
}

keepLooking();
