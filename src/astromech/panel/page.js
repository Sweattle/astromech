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
  $("groups").textContent = set ? `Variable groups: ${using.map((group) => group.name).join(", ") || "none"}`
    : "Variable groups";
  $("no-set").textContent = ["Pick a runbook set to light the board.", about.groups?.error].filter(Boolean).join(" ");
  refreshLibrary();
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
  // One that sent the work back is dark too, until it looks again.
  const back = stage.sent_back && stage.state === "completed";
  const state = stage.idle || back ? "not-started" : stageState(stage, run);
  const waiting = state === "waiting";
  const item = element("li", "", state);
  const says = element("span", waiting ? "Needs your OK" : stage.idle ? "Skipped" : back ? "Sent back" : STAGES[state] ?? state);
  const asks = stage.gated && !stage.approved_by && !waiting && !stage.idle;
  // A small tile's own light says it hasn't started.
  if (small && state === "not-started" && !stage.idle && !back) says.className = "unseen";
  item.append(element("b", stage.light || stage.id), says);
  if (stage.light_says) item.append(element("span", stage.light_says));
  if (asks) item.append(element("span", stage.asks_if_needed ? "May ask" : "Asks first"));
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
  // Work that was sent back goes back to an earlier light, so the count does too.
  const here = now.stages.findIndex((stage) => stage.id === now.stage && stage.state !== "completed");
  const done = now.stages.filter((stage) => stage.state === "completed").length;
  const at = now.run_id === null ? 0 : here >= 0 ? here + 1 : Math.min(done + 1, now.stages.length);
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
  $("pace-name").textContent = stage.light || stage.id;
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
  const { state } = now;
  const hidePage = state === "running" || (state === "succeeded" && !now.link?.your_turn);
  const link = hidePage ? null : now.link;
  const words = (link && state === "waiting" ? "" : screenWords()) || (link?.url ?? "");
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
// The variable groups' library: a list of them, the chosen one to change, and the
// holo pad. Nothing is sent until Save or Delete.
const MOST_BYTES = 1_000_000;  // the biggest request the panel takes
const STILL = matchMedia("(prefers-reduced-motion: reduce)");
let draft = null;   // the chosen group as it is on the page
let made = 0;       // tells one new group or new image from the next
let saving = false;
let holoKey = null; // what the hologram is showing, or is about to
let holoTimer = 0;
let holoImage;      // the picture it shows, null for the name, or undefined until it is known
const hologram = Hologram.on($("hologram"));

function libraryTrouble(message) {
  $("library-trouble").textContent = message ?? "";
  $("library-trouble").hidden = !message;
  // A small window scrolls as one, so the message could be out of sight.
  if (message) $("library-trouble").scrollIntoView({ block: "nearest" });
}

const said = (error) => (error.answered ? error.message : "The panel isn't answering.");
const groupOf = (id) => about.groups.all.find((group) => group.id === id);
const rowsNow = () => [...$("variables").children].map((row) => [...row.querySelectorAll("input")].map((box) => box.value));
const state = () => [$("group-name").value, JSON.stringify(rowsNow()), draft.mark, $("group-scope").value];
// A copy is nowhere until it is saved.
const dirty = () => draft !== null && (draft.copy || state().join("\n") !== draft.before.join("\n"));
// What the form was filled from, to tell when it has to be filled again.
const seenOf = (group) => JSON.stringify([group && { ...group, copy: null }, about.groups.set,
  about.set?.runbooks, group ? null : about.groups.unset]);

function warnOfLeaving(event) {
  event.preventDefault();
  event.returnValue = "";
}

function guard() {
  if (dirty()) addEventListener("beforeunload", warnOfLeaving);
  else removeEventListener("beforeunload", warnOfLeaving);
}

const mayLeave = () => !saving && (!dirty() || confirm("This group has changes that aren't saved. Leave without saving them?"));

function drawList() {
  const { all, unset, error } = about.groups;
  const words = $("group-search").value.toLowerCase();
  const hits = all.filter((group) => [group.name, ...Object.keys(group.variables), ...Object.values(group.variables)]
    .some((text) => text.toLowerCase().includes(words)));
  const focused = $("group-list").contains(document.activeElement) ? document.activeElement.dataset.id : null;
  $("group-list").replaceChildren(...hits.map((group) => {
    const button = element("button", group.name);
    button.type = "button";
    button.dataset.id = group.id;
    button.setAttribute("aria-current", String(draft?.id === group.id));
    if (group.used) button.append(element("small", group.runbook === null ? "Everything" : `Only ${group.runbook}`));
    button.addEventListener("click", () => pickGroup(group.id));
    return button;
  }));
  if (focused !== null) ($("group-list").querySelector(`[data-id="${focused}"]`) ?? $("group-search")).focus();
  $("group-count").textContent = words && !hits.length ? "No group matches." : "";
  $("library-says").textContent = error || (unset.length ? `This set still needs: ${unset.join(", ")}.` : "");
}

function showNone() {
  draft = null;
  $("group").hidden = true;
  $("no-group").hidden = false;
  $("no-group").textContent = about.groups.all.length ? "Choose a group on the left, or make a new one."
    : "There are no groups yet. A group keeps values, such as a repo and a branch, so you don't type them each time.";
  showHologram();
  guard();
}

function addVariable(name = "", value = "") {
  const row = document.createElement("tr");
  const inputs = [name, value].map((text) => {
    const box = document.createElement("input");
    box.value = text;
    box.autocomplete = "off";
    box.spellcheck = false;
    const cell = document.createElement("td");
    cell.append(box);
    row.append(cell);
    return box;
  });
  const remove = element("button", "Remove", "plain");
  remove.type = "button";
  const label = () => {
    const called = inputs[0].value || "this variable";
    inputs[0].setAttribute("aria-label", "Variable name");
    inputs[1].setAttribute("aria-label", `Value of ${called}`);
    remove.setAttribute("aria-label", `Remove ${called}`);
  };
  label();
  inputs[0].addEventListener("input", label);
  remove.addEventListener("click", () => {
    const next = row.nextElementSibling ?? row.previousElementSibling;
    row.remove();
    (next?.querySelector("input") ?? $("add-variable")).focus();
    guard();
  });
  const cell = document.createElement("td");
  cell.append(remove);
  row.append(cell);
  $("variables").append(row);
  return inputs;
}

// What the group is for in the loaded set. By place, not name: a runbook could be called anything.
function fillScope(group) {
  const runbooks = about.set?.runbooks ?? [];
  draft.setFile = about.groups.set;
  draft.runbooks = runbooks;
  $("group-for").hidden = !about.set;
  $("group-scope").replaceChildren(...["Not used", "Everything", ...runbooks.map((name) => `Only ${name}`)]
    .map((text, at) => new Option(text, String(at))));
  $("group-scope").value = String(!group?.used ? 0 : group.runbook === null ? 1 : runbooks.indexOf(group.runbook) + 2);
}

// Fills the form with a group, with a copy of one, or with a new one.
function openDraft(group, copy = false) {
  const id = group && !copy ? group.id : null;
  draft = {
    id, copy, version: about.groups.version, seen: seenOf(group),
    key: id !== null && draft?.id === id ? draft.key : id ?? `new ${++made}`,
    from: group?.id, token: group?.image ?? "", mark: 0, preview: null, picture: null,
    image: copy && group.image ? { copy: group.id } : null,
  };
  libraryTrouble(null);
  $("no-group").hidden = true;
  $("group").hidden = false;
  $("group-name").value = copy ? group.copy : group?.name ?? "";
  $("group-id").textContent = id === null ? "" : `ID ${id}`;
  $("variables").replaceChildren();
  // A new group starts with the names this set is still missing.
  const starts = group ? Object.entries(group.variables) : about.groups.unset.map((name) => [name, ""]);
  for (const [name, value] of starts) addVariable(name, value);
  if (!starts.length) addVariable();
  fillScope(copy ? null : group);
  draft.before = state();
  $("delete-group").hidden = $("copy-group").hidden = id === null;
  $("uses").replaceChildren(...((id !== null && group.uses.length) ? group.uses.map((one) =>
    element("li", `${one.file}: ${one.runbook === null ? "everything" : `only ${one.runbook}`}`))
    : [element("li", "No set uses it.")]));
  showImageButtons();
  drawList();
  showHologram();
  guard();
}

function pickGroup(id) {
  if (draft?.id === id && !dirty() && draft.version === about.groups.version) return;
  if (mayLeave()) openDraft(groupOf(id));
}

// The panel looked again. What is being changed stays as it is.
function refreshLibrary() {
  if (!$("library").open || !about.groups) return;
  drawList();
  if (saving) return;
  if (!draft) {
    showNone();
    return;
  }
  const group = draft.id === null ? undefined : groupOf(draft.id);
  if (dirty()) {
    if (draft.setFile !== about.groups.set) {
      fillScope(group);
      draft.before[3] = $("group-scope").value;
      libraryTrouble("The loaded set changed, so check what this group is for in it.");
    }
    return;
  }
  if (draft.id !== null && !group) {
    showNone();
    return;
  }
  if (draft.seen === seenOf(group)) {
    draft.version = about.groups.version;
    return;
  }
  const controls = () => [...$("group").querySelectorAll("input, select, button")];
  const at = controls().indexOf(document.activeElement);
  openDraft(group);
  if (at >= 0) controls()[at]?.focus();
}

function hasImage() {
  return draft.image ? Boolean(draft.image.data || draft.image.copy) : draft.token !== "";
}

function showImageButtons() {
  const has = hasImage();
  $("add-image").textContent = has ? "Change image" : "Add image";
  $("remove-image").hidden = !has;
  $("image-says").textContent = has ? "" : "No image";
}

// The hologram: the old one cuts out, then the new one flickers on.
function showHologram() {
  if (!draft) {
    holoKey = null;
    clearTimeout(holoTimer);
    hologram.off();
    return;
  }
  const wanted = JSON.stringify([draft.key, draft.mark, draft.token]);
  if (wanted === holoKey) {
    if (holoImage === null) hologram.show(null, holoName());  // it is being typed
    return;
  }
  holoKey = wanted;
  holoImage = undefined;
  clearTimeout(holoTimer);
  hologram.empty();
  const { image, preview, token, from } = draft;
  holoTimer = setTimeout(() => project(wanted, image, preview, token, from), STILL.matches ? 0 : 120);
}

function holoName() {
  return $("group-name").value.trim() || "New group";
}

async function project(wanted, image, preview, token, from) {
  let source = image?.data ? preview : null, picture = null;
  try {
    if (!image?.data && !image?.remove && token) source = (await ask(`image?id=${from}`)).image;
    if (source) {
      picture = new Image();
      picture.src = source;
      await picture.decode();
    }
  } catch {
    picture = null;  // the name stands in for it
  }
  if (wanted !== holoKey) return;  // another group was chosen meanwhile
  holoImage = hologram.show(picture, holoName()) ? picture : null;
}

function typeOf(bytes) {
  const has = (at, values) => values.every((value, i) => bytes[at + i] === value);
  if (has(0, [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])) return "image/png";
  if (has(0, [0xff, 0xd8, 0xff])) return "image/jpeg";
  if (has(0, [0x52, 0x49, 0x46, 0x46]) && has(8, [0x57, 0x45, 0x42, 0x50])) return "image/webp";
  return null;
}

// The picture no longer than `side` either way, as a data: address. Each of the
// three types is written as itself, so see-through parts stay.
function drawn({ bitmap, type }, side) {
  const scale = Math.min(1, side / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL(type, 0.9);
}

function useImage(address) {
  draft.preview = address;
  draft.image = { data: address.slice(address.indexOf(",") + 1) };
}

$("image-file").addEventListener("change", async () => {
  const file = $("image-file").files[0];
  $("image-file").value = "";  // so the same file can be chosen again
  const mine = draft;
  if (!file || !mine) return;
  let picture = null;
  try {
    const type = typeOf(new Uint8Array(await file.slice(0, 12).arrayBuffer()));
    if (!type) {
      libraryTrouble("Only PNG, JPEG and WebP images work.");
      return;
    }
    picture = { bitmap: await createImageBitmap(file), type, side: 1024 };
  } catch {
    libraryTrouble("That image can't be opened. It may be damaged.");
    return;
  }
  if (draft !== mine) return;
  let address = drawn(picture, picture.side);
  while (address.length > MOST_BYTES * 0.9 && picture.side > 16) {
    picture.side *= 0.8;
    address = drawn(picture, picture.side);
  }
  draft.picture = picture;
  draft.mark = ++made;
  useImage(address);
  libraryTrouble(null);
  showImageButtons();
  showHologram();
  guard();
});
$("add-image").addEventListener("click", () => $("image-file").click());
$("remove-image").addEventListener("click", () => {
  draft.picture = draft.preview = null;
  if (draft.id === null) draft.token = "";  // a copy just goes without one
  // A group that had no saved image is back to how it was.
  draft.image = draft.token ? { remove: true } : null;
  draft.mark = draft.token ? ++made : 0;
  showImageButtons();
  showHologram();
  guard();
  $("add-image").focus();
});

function saveBody() {
  const scope = $("group-scope").value;
  const at = Number(scope);
  const body = {
    version: draft.version, id: draft.id, name: $("group-name").value, variables: rowsNow(), image: draft.image,
    use: about.set && scope !== draft.before[3]
      ? { set: draft.setFile, used: at > 0, runbook: draft.runbooks[at - 2] ?? null } : null,
  };
  const tooBig = () => new TextEncoder().encode(JSON.stringify(body)).length > MOST_BYTES;
  while (tooBig() && draft.picture && draft.picture.side > 16) {
    draft.picture.side *= 0.8;
    useImage(drawn(draft.picture, draft.picture.side));
    body.image = draft.image;
  }
  return tooBig() ? null : body;
}

$("group").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (saving || !draft) return;
  const body = saveBody();
  if (!body) {
    libraryTrouble("That is too much to save at once. Use a smaller image or shorter values.");
    return;
  }
  saving = true;
  $("group-all").disabled = true;
  let id = null;
  try {
    ({ id } = await ask("save-group", body));
    libraryTrouble(null);
    draft.id = id;
    draft.copy = false;
    draft.before = state();
    guard();
  } catch (error) {
    libraryTrouble(said(error));
  }
  try { await lookOnce(); } catch { /* the next look says so */ }
  saving = false;
  $("group-all").disabled = false;
  if (id !== null && groupOf(id)) openDraft(groupOf(id));
  $("save-group").focus();
});

$("delete-group").addEventListener("click", async () => {
  if (saving) return;
  const group = groupOf(draft.id);
  if (!group) {
    libraryTrouble("That group isn't there any more.");
    return;
  }
  const uses = group.uses.map((one) => `${one.file} (${one.runbook === null ? "everything" : `only ${one.runbook}`})`);
  const who = uses.length ? `These sets use it:\n${uses.join("\n")}` : "No set uses it.";
  if (!confirm(`Delete ${group.name}?\n\n${who}`)) return;
  saving = true;
  $("group-all").disabled = true;
  let gone = false;
  try {
    await ask("delete-group", { version: draft.version, id: draft.id });
    gone = true;
    libraryTrouble(null);
    draft = null;
  } catch (error) {
    libraryTrouble(said(error));
  }
  try { await lookOnce(); } catch { /* the next look says so */ }
  saving = false;
  $("group-all").disabled = false;
  if (!gone) {
    $("delete-group").focus();
    return;
  }
  showNone();
  drawList();
  $("group-search").focus();
});

$("copy-group").addEventListener("click", () => {
  const group = groupOf(draft.id);
  if (!group || !mayLeave()) return;
  openDraft(group, true);
  $("group-name").focus();
});
$("new-group").addEventListener("click", () => {
  if (!mayLeave()) return;
  openDraft(null);
  $("group-name").focus();
});
$("add-variable").addEventListener("click", () => {
  addVariable()[0].focus();
  guard();
});
$("group").addEventListener("input", guard);
$("group").addEventListener("change", guard);
$("group-name").addEventListener("input", showHologram);
$("group-search").addEventListener("input", drawList);

$("groups").addEventListener("click", () => {
  libraryTrouble(null);
  $("group-search").value = "";
  draft = null;
  $("library").showModal();
  drawList();
  showNone();
  $("group-search").focus();
});

function closeLibrary() {
  if (!mayLeave()) return;
  draft = null;
  guard();
  showHologram();
  $("library").close();
  $("groups").focus();
}

$("close-library").addEventListener("click", closeLibrary);
// Escape is taken here: a browser may close a dialog on a second one whatever it says.
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !$("library").open) return;
  event.preventDefault();
  if (!event.repeat) closeLibrary();
});
$("library").addEventListener("cancel", (event) => {
  // Backing out of the image chooser sends a cancel that bubbles up to here.
  if (event.target !== $("library")) return;
  event.preventDefault();
  closeLibrary();
});
$("library").addEventListener("close", () => {
  if (dirty()) $("library").showModal();  // closed some other way: nothing is lost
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
