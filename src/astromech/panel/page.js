// The panel: shows where the run is, and sends button presses.
// Everything from the run goes in through textContent, so it can't act as HTML.
"use strict";

const EVERY_MS = 1000;
const KEY = location.hash.slice(1);
const STATES = {
  empty: "Nothing loaded",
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

let flyout = null;  // the log's own window, while it is open
const $ = (id) => document.getElementById(id) ?? flyout?.document.getElementById(id);
const buttons = { start: $("start"), approve: $("approve"), "carry-on": $("carry-on"), pause: $("pause"), "keep-going": $("keep-going"), new: $("new") };
const MIDDLE = ["start", "carry-on", "pause", "keep-going"];  // these share the middle of the port

let about = null;      // the runbook, its parameters and who you are
let now = null;        // where the run is
let boxes = new Map(); // parameter name -> its box
let textFor = null;    // what the text on show is for
let tick = null;       // the runbook's tick box, if its set gives it one
let resource = null;   // the "acts on" box
let pressing = false;
let logName = "";
let after = [0, 0];    // how much of each log file we have
let rows = [];         // {line, element} for every log line
let chosen = "All";    // whose lines are showing
const streams = new Map();  // who -> their button
let stageShown = null;    // the port turns when this changes
let twist = 0;
let pictureOf = null;     // the address the small monitor has a picture of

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

// What a parameter is called on the page: the set's words for it, or its own name.
function called(name) {
  const plain = name === "resource" ? "Acts on" : name.replace(/[-_]+/g, " ");
  return about.labels[name] ?? plain.charAt(0).toUpperCase() + plain.slice(1);
}

function addBox(name, help, value, required, note = "") {
  const label = element("label", called(name));
  const box = document.createElement("input");
  box.value = value;
  box.required = required;
  box.autocomplete = "off";
  box.spellcheck = false;
  // One line: where the value came from, or else what the box is for.
  if (note) label.append(element("span", note, "note"));
  else if (help) label.append(element("span", help));
  box.title = value;  // a long path doesn't fit in the box
  box.addEventListener("input", () => { box.title = box.value; });
  box.addEventListener("change", showText);
  label.append(box);
  $("fields").append(label);
  return box;
}

function addBrowse(name, box) {
  const row = document.createElement("div");
  row.className = "row";
  const browse = element("button", "Browse", "plain");
  browse.type = "button";
  browse.setAttribute("aria-label", `Browse for ${called(name)}`);
  browse.addEventListener("click", (event) => {
    event.preventDefault();  // it sits in the box's label
    openPicker(`Pick a file for ${called(name)}`, `files?parameter=${encodeURIComponent(name)}`,
      (path) => {
        box.value = box.title = path;
        showText();
      });
  });
  box.replaceWith(row);
  row.append(box, browse);
}

// Draws what is loaded: the set, its runbooks, and this one's boxes.
function build() {
  const { set } = about;
  $("fields").replaceChildren();
  boxes = new Map();
  resource = null;
  $("runbook").textContent = set?.name ?? about.runbook ?? "No set loaded";
  document.title = `${set?.name ?? about.runbook ?? "Pick a set"} - Astromech`;
  $("no-list").hidden = about.lists_parameters;
  $("set").hidden = !about.can_pick;
  $("set").classList.toggle("on", set !== null);
  $("set-name").textContent = set?.name ?? "Pick a runbook set";
  $("set-says").textContent = set ? "Press to change" : "Press to choose";
  $("no-set").hidden = about.runbook !== null;
  const books = set && set.runbooks.length > 1 ? set.runbooks : [];
  $("boards").classList.toggle("many", books.length > 0);
  $("boards").replaceChildren(...(books.length ? books : [null]).map((name, at) => {
    const board = document.createElement("div");
    board.className = "board";
    if (name !== null) {
      const button = element("button", `${at + 1}. ${name}`);
      button.type = "button";
      button.append(element("small", ""));
      button.setAttribute("aria-pressed", String(at === set.at));
      board.classList.toggle("chosen", at === set.at);
      board.addEventListener("click", () => { if (at !== set.at) press("choose", { page: about.page, at }); });
      board.append(button);
    }
    const stages = document.createElement("ol");
    stages.setAttribute("aria-label", name === null ? "Stages" : `Stages of ${name}`);
    board.append(stages);
    return board;
  }));
  $("environments").hidden = !set?.environments.length;
  $("environments").replaceChildren(...(set?.environments ?? []).map((name) => {
    const button = element("button", "");
    button.type = "button";
    button.append(document.createElement("i"), element("span", name));
    button.addEventListener("click", () => press("environment", { page: about.page, name }));
    return button;
  }));
  const using = (about.groups?.all ?? []).filter((group) => group.used);
  $("groups").hidden = !about.groups;
  $("groups").textContent = `Variable groups: ${using.map((group) => group.name).join(", ") || "none"}`;
  if (about.runbook === null) return;
  if (!about.resource_hidden) resource = addBox("resource", "What this run works on.",
    about.resource, !about.resource_by_variable, about.resource_note);
  for (const field of about.fields) {
    const usual = field.default && !field.by_variable ? `Left empty, it uses "${field.default}".` : "";
    const help = [field.description, usual].filter(Boolean).join(" ");
    // A box a variable fills can be left empty: the panel fills it, or says why not.
    const needed = field.required && field.default === null && !field.by_variable;
    const box = addBox(field.name, help, field.value, needed, field.note);
    boxes.set(field.name, box);
    if (field.browse) addBrowse(field.name, box);
  }
  tick = null;
  if (about.tick) {
    const label = element("label", ` ${about.tick.label}`, "tick");
    tick = document.createElement("input");
    tick.type = "checkbox";
    label.prepend(tick);
    $("fields").append(label);
  }
  $("fields").classList.toggle("many", boxes.size > 2);
}

function stageState(stage, now) {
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
  const whole = $("console");
  root.style.setProperty("--fit", 1);
  whole.style.minHeight = "";
  if (NARROW.matches) return;
  const across = innerWidth / whole.offsetWidth;
  const usual = whole.offsetHeight;
  const down = (innerHeight - 16) / usual;
  // It leaves room for the lights on the walls, unless the window is too narrow.
  const wide = across * (innerWidth < 1160 ? 0.98 : 0.87);
  // During a run it only gets smaller, so it doesn't jump about.
  fitted = Math.max(SMALLEST, Math.min(fitted, wide, down));
  root.style.setProperty("--fit", fitted);
  // In a tall window its plates get longer, up to a point, and then it sits in the middle.
  whole.style.minHeight = `${Math.min((innerHeight - 16) / fitted, usual * 1.3)}px`;
  root.classList.toggle("no-room", innerWidth - whole.offsetWidth * fitted < 150);
}

function fitAgain() {
  fitted = LARGEST;
  fit();
}

function showStage(stage, run, small) {
  // A stage that had nothing to do stays dark, and says it was skipped.
  const state = stage.idle ? "not-started" : stageState(stage, run);
  const waiting = state === "waiting";
  const item = element("li", "", state);
  const says = element("span", waiting ? "Needs your OK" : stage.idle ? "Skipped" : STAGES[state] ?? state);
  const asks = stage.gated && !stage.approved_by && !waiting;
  // A small tile's own light says it hasn't started.
  if (small && state === "not-started" && !stage.idle) says.className = "unseen";
  item.append(element("b", stage.id), says);
  if (asks) item.append(element("span", "Asks first"));
  if (stage.approved_by) item.append(element("span", `Approved by ${stage.approved_by}`, small ? "unseen" : ""));
  return item;
}

function showStages() {
  const every = $("boards").children;
  const many = every.length > 1;
  [...every].forEach((board, at) => {
    const { state: run, stages } = now.boards[at];
    if (many) board.querySelector("small").textContent = run === "ready" ? "" : STATES[run];
    const list = board.querySelector("ol");
    // Side by side there is less room: long runbooks take more than one row.
    list.dataset.across = !many ? "" : stages.length > 8 ? "7" : stages.length > 4 ? "3" : String(stages.length);
    list.replaceChildren(...stages.map((stage) => showStage(stage, now.boards[at], many)));
  });
  const done = now.stages.filter((stage) => stage.state === "completed").length;
  const at = now.run_id === null ? 0 : Math.min(done + 1, now.stages.length);
  $("boards").hidden = !now.stages.length;
  $("count-now").textContent = !now.stages.length ? "--/--" : `${two(at)}/${two(now.stages.length)}`;
}

const two = (number) => String(number).padStart(2, "0");

function short(seconds) {
  if (seconds < 59.95) return `${seconds < 9.95 ? Number(seconds.toFixed(1)) : Math.round(seconds)}s`;
  const whole = Math.round(seconds);
  return whole < 3600 ? `${Math.floor(whole / 60)}m${two(whole % 60)}s`
    : `${Math.floor(whole / 3600)}h${two(Math.floor(whole / 60) % 60)}m`;
}

function showClock() {
  const going = now.since === null ? 0 : Math.max(0, Date.now() - now.since) / 1000;
  const seconds = Math.floor(now.worked + going);
  const hours = Math.floor(seconds / 3600);
  $("clock-now").textContent = `${hours ? `${hours}:` : ""}${two(Math.floor(seconds / 60) % 60)}:${two(seconds % 60)}`;
}

// How many blocks light up. Three is the usual time and six is twice that. A
// stage less than a second over isn't slow, or quick stages would always flash red.
function blocks(seconds, usual) {
  const lit = Math.floor((seconds / usual) * 3 + 0.3);  // nearly the usual time counts as it
  return Math.max(1, Math.min(lit, seconds - usual < 1 ? 3 : 6));
}

// The graph follows the stage that's going, or the next one, or the last.
function showPace() {
  $("pace").classList.toggle("dark", !now.stages.length);
  if (!now.stages.length) {
    $("pace-bars").replaceChildren(...Array.from({ length: 4 }, () => {
      const column = document.createElement("div");
      column.append(...Array.from({ length: 6 }, () => document.createElement("i")));
      return column;
    }));
    for (const id of ["pace-name", "pace-say"]) $(id).textContent = "";
    for (const under of $("pace-under").children) under.textContent = "";
    return;
  }
  const at = now.stages.findIndex((stage) => stage.state !== "completed" && now.run_id !== null);
  const stage = now.run_id === null ? now.stages[0] : now.stages.at(at);
  const live = stage.id === now.stage && now.stage_since !== null;
  const took = live ? Math.max(0, Date.now() - now.stage_since) / 1000 : stage.seconds;
  const { past } = stage;
  const usual = [...past].sort((a, b) => a - b)[Math.floor(past.length / 2)];
  const columns = [null, null, null, ...past, took].slice(-4);
  $("pace-bars").replaceChildren(...columns.map((seconds) => {
    const lit = seconds === null || usual === undefined ? 0 : blocks(seconds, usual);
    const column = document.createElement("div");
    for (let block = 6; block > 0; block--) {
      column.append(element("i", "", block > lit ? "" : block > 5 ? "red" : block > 3 ? "yellow" : "green"));
    }
    return column;
  }));
  const [before, latest] = $("pace-under").children;
  before.textContent = !past.length ? "no past runs" : past.length === 1 ? "last run" : `last ${past.length} runs`;
  latest.textContent = "now";
  $("pace-name").textContent = stage.id;
  $("pace-say").textContent = !past.length ? (took === null ? "" : short(took))
    : took === null ? `Usually ${short(usual)}` : `${short(took)}, usually ${short(usual)}`;
}

const BAD = ["failed", "stopped", "changed", "unknown"];

function showLights() {
  const waiting = now.state === "waiting";
  $("red-light").classList.toggle("on", BAD.includes(now.state));
  $("blue-light").classList.toggle("on", waiting || Boolean(now.link?.your_turn));
  $("port").classList.toggle("going", now.state === "running");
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
  const blocked = !now.buttons.includes("approve");
  $("asks").textContent = blocked ? `The next stage is "${stage.id}", but ${now.message}`
    : `The next stage is "${stage.id}". ${now.for_approval === null ? "Approve it" : "Read this, then approve it"} and the run carries on.`;
  $("read").textContent = now.for_approval ?? "";
  $("read").hidden = now.for_approval === null;
  const facts = [...(now.environment ? [["Environment", now.environment]] : []), ["Undo", UNDO[stage.reversibility] ?? stage.reversibility], [called("resource"), now.resource],
    ...Object.entries(now.parameters).map(([name, value]) => [called(name), value]), ["Approved as", about.user]];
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
  const again = now.state === "unknown" && now.buttons.includes("carry-on");
  $("why").textContent = (now.message ?? "Every stage finished.")
    + (again ? ` "${now.stage}" can be undone, so Carry on does it again.` : "");
  $("command").textContent = now.command ?? "";
  $("command").hidden = !now.command;
}

// What the small monitor has to say, if anything.
function screenWords() {
  const { state, stage, buttons } = now;
  if (state === "waiting") return `${stage}\n${buttons.includes("approve") ? "needs your OK" : "can't be approved yet"}`;
  if (buttons.includes("keep-going")) return `Pausing after\n${stage}`;
  if (state === "failed" && stage) return `${stage}\nfailed`;
  if (state === "unknown" && stage) return `Check\n${stage}`;
  return BAD.includes(state) ? "Something went wrong" : "";
}

// The small monitor shows the web page the run left, or says what matters now,
// or has the logo. Trouble comes before the page; a question is on the panel anyway.
function showPage() {
  const link = now.link;
  const words = (link && now.state === "waiting" ? "" : screenWords()) || (link?.url ?? "");
  const open = $("open-page");
  const pictured = link?.picture === "ready" && pictureOf === link.url;
  $("page-logo").hidden = Boolean(words);
  if ($("page-words").textContent !== words) $("page-words").textContent = words;
  $("page-words").classList.toggle("address", words === link?.url);
  $("page-picture").hidden = !pictured || words !== link.url;
  $("page-name").textContent = link?.name ?? "";
  if (link) {
    open.href = link.url;
    open.setAttribute("aria-label", `${link.name}: ${link.url}`);
  } else {
    open.removeAttribute("href");  // so there is nothing to click
    open.removeAttribute("aria-label");
  }
  if (link?.picture === "ready" && !pictured) getPicture(link.url);
}

async function getPicture(url) {
  try {
    const { address, picture } = await ask("picture");
    if (!picture || address !== url) return;
    $("page-picture").src = picture;
    await $("page-picture").decode();
    pictureOf = url;
    showPage();
  } catch {
    // The address stays on the screen, and it still opens the page.
  }
}

function showSet() {
  for (const button of $("environments").children) {
    button.setAttribute("aria-pressed", String(button.textContent === now.environment));
    button.disabled = now.locked;
    button.hidden = now.locked && button.textContent !== now.environment;
  }
}

// Joins lines a file broke only to keep them short, so they wrap to the box.
// Short lines, blank lines, lists and indented lines stay as they are.
function unwrap(text) {
  return text.replace(/^(\S.{59,}?)[ \t]*\n(?=\S)(?![-*+#>|`]|\d+[.)])/gm, "$1 ");
}

// The text the set says to show, word for word: the request a run works from.
async function showText() {
  if (now.run_id !== null && !now.parameters) return;  // its records are on their way
  const typed = about.show && boxes.get(about.show.parameter)?.value || "";
  const wanted = JSON.stringify([about.page, now.run_id, now.needs, typed]);
  if (wanted === textFor) return;
  textFor = wanted;
  let text = "";
  try {
    if (about.show && !now.needs) text = (await ask(`shown?typed=${encodeURIComponent(typed)}`)).text;
  } catch {
    if (wanted === textFor) textFor = null;  // the next look tries again
    return;
  }
  if (wanted !== textFor) return;  // something else was picked meanwhile
  $("shown").textContent = unwrap(text);
  $("shown").scrollTop = 0;
  $("shown-name").textContent = about.show ? called(about.show.name) : "";
  $("shown").hidden = !text;
  $("shown-name").hidden = !text || boxes.has(about.show.parameter);  // its box has the name
  if (now.run_id === null) fitAgain();
  else fit();
}

// What the set decides, to look at. It can't be changed here.
function showHidden() {
  const all = Object.entries(now.hidden);
  const list = $("hidden");
  $("show-hidden").hidden = list.hidden = !all.length;
  list.classList.toggle("off", !$("hidden-on").checked);
  const text = JSON.stringify(all);
  if (list.dataset.text === text) return;
  list.dataset.text = text;
  list.replaceChildren(...all.flatMap(([name, value]) =>
    [element("dt", called(name)), element("dd", value)]));
}

$("hidden-on").addEventListener("change", showHidden);

function showBoxes() {
  if (about.runbook === null) return;
  if (now.parameters) {
    if (resource) resource.value = resource.title = now.resource;
    for (const [name, box] of boxes) {
      if (box.value === (now.parameters[name] ?? "")) continue;
      box.value = box.title = now.parameters[name] ?? "";
    }
  }
  if (tick && now.parameters) tick.checked = Boolean(now.parameters[about.tick.parameter]);
  const locked = now.run_id !== null;
  const none = resource === null && boxes.size === 0 && !tick && about.lists_parameters;
  $("parameters").hidden = none;
  $("form-top").hidden = none && $("environments").hidden && $("groups").hidden;
  $("no-boxes").hidden = locked || !(now.needs || (none && !about.show));
  showText();
  showHidden();
  $("no-boxes").textContent = now.needs ? `${now.needs}.` : "Nothing to fill in. Press Run.";
  for (const box of [resource, tick, ...boxes.values()].filter(Boolean)) box.disabled = locked;
  for (const browse of $("fields").querySelectorAll("button")) browse.disabled = locked;
}

function showButtons() {
  for (const [name, button] of Object.entries(buttons)) button.disabled = pressing || !now.buttons.includes(name);
  buttons.new.hidden = !now.buttons.includes("new");
  const shown = MIDDLE.find((name) => now.buttons.includes(name)) ?? "start";
  for (const name of MIDDLE) buttons[name].hidden = name !== shown;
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
    if (about === null || news.page !== about.page) {
      about = await ask("about");
      build();
      fitted = LARGEST;
    }
    now = news;
    showSet();
    $("run-id").textContent = now.run_id ?? "";
    $("state").textContent = STATES[now.state];
    showStages();
    showClock();
    showPace();
    showLights();
    showApproval();
    showOutcome();
    showPage();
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
  const parameters = Object.fromEntries([...boxes].map(([name, box]) => [name, box.value]));
  if (tick) parameters[about.tick.parameter] = tick.checked ? "yes" : "";
  press("start", { page: about.page, parameters, resource: resource?.value ?? "" });
});
buttons.approve.addEventListener("click", () => press("approve", { run_id: now.run_id, stage: now.stage, read: now.for_approval }));
for (const name of ["carry-on", "pause", "keep-going", "new"]) {
  buttons[name].addEventListener("click", () => press(name, { run_id: now.run_id }));
}
// The variable groups: a list that says what each is for, and a form to change one.
let editing = null;  // the group in the form: its version, and its name before

function libraryTrouble(message) {
  $("library-trouble").textContent = message ?? "";
  $("library-trouble").hidden = !message;
}

async function changeGroups(path, body) {
  let done = false;
  try {
    await ask(path, body);
    libraryTrouble(null);
    done = true;
  } catch (error) {
    libraryTrouble(error.answered ? error.message : "The panel isn't answering.");
  }
  try { await lookOnce(); } catch { /* the next look says so */ }
  return done;
}

function showGroups() {
  editing = null;
  $("library-title").textContent = "Variable groups";
  $("library-list").hidden = false;
  $("group").hidden = true;
  const { all, unset } = about.groups;
  $("library-says").textContent = [
    all.length ? "Choose what each group is for in this set. A group for one runbook beats a group for everything."
      : "There are no groups yet. A group keeps values, such as a repo and a branch, so you don't type them each time.",
    unset.length ? `This set still needs: ${unset.join(", ")}.` : "",
  ].filter(Boolean).join(" ");
  const { runbooks } = about.set;
  $("group-rows").replaceChildren(...all.map((group) => {
    const row = element("div", "", "group-row");
    const names = Object.keys(group.variables);
    const open = element("button", group.name, "group-name");
    open.type = "button";
    open.setAttribute("aria-label", `Edit ${group.name}`);
    open.append(element("small", names.join(", ")));
    open.addEventListener("click", () => editGroup(group));
    const scope = document.createElement("select");
    scope.setAttribute("aria-label", `What ${group.name} is for`);
    // By place, not name: a runbook could be called anything.
    scope.append(...["Not used", "Everything", ...runbooks.map((name) => `Only ${name}`)]
      .map((text, at) => new Option(text, String(at))));
    scope.value = String(!group.used ? 0 : group.runbook === null ? 1 : runbooks.indexOf(group.runbook) + 2);
    scope.addEventListener("change", async () => {
      const at = Number(scope.value);
      await changeGroups("use-group", { page: about.page, name: group.name, used: at > 0, runbook: runbooks[at - 2] ?? null });
      showGroups();
      [...$("group-rows").querySelectorAll("select")][all.indexOf(group)]?.focus();
    });
    row.append(open, scope);
    return row;
  }));
}

function addVariable(name = "", value = "") {
  const row = element("div", "", "variable");
  const boxes = [["Name", name], ["Value", value]].map(([called, text]) => {
    const box = document.createElement("input");
    box.value = text;
    box.placeholder = called;
    box.autocomplete = "off";
    box.spellcheck = false;
    box.setAttribute("aria-label", called);
    return box;
  });
  const remove = element("button", "Remove", "plain");
  remove.type = "button";
  remove.setAttribute("aria-label", `Remove ${name || "this variable"}`);
  remove.addEventListener("click", () => row.remove());
  row.append(...boxes, remove);
  $("variables").append(row);
  return boxes;
}

function editGroup(group) {
  editing = { version: about.groups.version, old: group?.name ?? null };
  libraryTrouble(null);
  $("library-title").textContent = group ? group.name : "New group";
  $("library-list").hidden = true;
  $("group").hidden = false;
  $("group-name").value = group?.name ?? "";
  $("variables").replaceChildren();
  // A new group starts with the names this set is still missing.
  const starts = group ? Object.entries(group.variables) : about.groups.unset.map((name) => [name, ""]);
  for (const [name, value] of starts) addVariable(name, value);
  if (!starts.length) addVariable();
  $("delete-group").hidden = !group;
  $("delete-group").textContent = "Delete group";
  $("group-name").focus();
}

$("groups").addEventListener("click", () => {
  libraryTrouble(null);
  showGroups();
  $("library").showModal();
});
$("close-library").addEventListener("click", () => $("library").close());
$("new-group").addEventListener("click", () => editGroup(null));
$("back-to-groups").addEventListener("click", () => { libraryTrouble(null); showGroups(); });
$("add-variable").addEventListener("click", () => addVariable()[0].focus());
$("delete-group").addEventListener("click", async () => {
  if ($("delete-group").textContent === "Delete group") {
    $("delete-group").textContent = "Delete it for every set?";
    return;
  }
  if (await changeGroups("delete-group", { version: editing.version, name: editing.old })) showGroups();
});
$("group").addEventListener("submit", async (event) => {
  event.preventDefault();
  const variables = [...$("variables").children].map((row) => [...row.querySelectorAll("input")].map((box) => box.value));
  if (await changeGroups("save-group", { ...editing, name: $("group-name").value, variables })) showGroups();
});

// One picker for sets and for files. Typing narrows the list down.
let things = [];
let picked = () => {};

function showThings() {
  const words = $("narrow").value.toLowerCase().split(/\s+/).filter(Boolean);
  const hits = things.filter((one) => words.every((word) => one.name.toLowerCase().includes(word)));
  $("things").classList.toggle("narrowed", words.length > 0);
  $("things").replaceChildren(...hits.map((one) => {
    const button = element("button", one.name);
    button.type = "button";
    button.append(element("small", one.note));
    button.addEventListener("click", () => { $("picker").close(); picked(one.pick); });
    return button;
  }));
  $("things").scrollTop = 0;
  $("picker-count").textContent = !things.length ? "There is nothing in this folder."
    : words.length ? `${hits.length} of ${things.length} match` : `${things.length} to pick from`;
}

async function openPicker(title, path, then) {
  try {
    const said = await ask(path);
    things = said.things;
    picked = then;
    $("picker-title").textContent = title;
    $("picker-folder").textContent = said.folder;
    $("narrow").value = "";
    showThings();
    $("picker").showModal();
    $("narrow").focus();
  } catch (error) {
    trouble(error.answered ? error.message : "The panel isn't answering.");
    $("trouble").dataset.from = "pressing";
  }
}

$("narrow").addEventListener("input", showThings);
$("close-picker").addEventListener("click", () => $("picker").close());
$("picker").addEventListener("keydown", (event) => {
  const all = [...$("things").children];
  const at = all.indexOf(document.activeElement);
  if (event.key === "Enter" && event.target === $("narrow")) {
    event.preventDefault();
    if ($("narrow").value.trim()) all[0]?.click();
  } else if (event.key === "ArrowDown" && all.length) {
    event.preventDefault();
    all[Math.min(at + 1, all.length - 1)].focus();
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    (all[at - 1] ?? $("narrow")).focus();
  }
});
$("set").addEventListener("click", () => openPicker("Pick a runbook set", "sets",
  (name) => press("pick", { name })));
// Puts the log in a small window that stays on top, so it and the panel can both
// be seen. A browser that can't do that opens it over the panel instead.
async function flyOut() {
  const side = $("log-side");
  flyout = await documentPictureInPicture.requestWindow({ width: 640, height: 720 });
  for (const sheet of document.querySelectorAll("link[rel=stylesheet]")) {
    const copy = flyout.document.createElement("link");
    copy.rel = "stylesheet";
    copy.href = sheet.href;
    copy.addEventListener("load", () => { $("log").scrollTop = $("log").scrollHeight; });
    flyout.document.head.append(copy);
  }
  flyout.document.title = "Scomp Trace";
  flyout.document.body.className = "flyout";
  flyout.document.body.append(side);
  side.open = true;
  $("pop").textContent = "Click to put back";
  flyout.addEventListener("pagehide", () => {
    $("pop").textContent = "Click to pop out";
    side.open = false;
    document.body.append(side);
    flyout = null;
  });
}

$("open-log").addEventListener("click", async () => {
  if (flyout) {
    flyout.close();
    return;
  }
  if ("documentPictureInPicture" in window) {
    try {
      await flyOut();
      return;
    } catch {
      flyout = null;  // the browser said no
    }
  }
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
setInterval(() => {
  if (now === null || now.since === null) return;
  showClock();
  showPace();
}, 250);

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
