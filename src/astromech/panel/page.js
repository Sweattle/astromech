// The panel: shows where the run is, and sends button presses.
// Everything from the run goes in through textContent, so it can't act as HTML.
"use strict";

const EVERY_MS = 1000;
const KEPT_AS = "astromech-key";
const TRIED_AS = "astromech-signed-in-again";  // outlasts the reload, so it can't loop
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

const $ = (id) => document.getElementById(id);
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

// The key comes in the link, after the #. It is kept in this tab, and a duplicate of the tab
// gets a copy. Local storage and cookies would outlive the tab, and every port shares a cookie.
function takeKey() {
  const given = location.hash.slice(1);
  try {
    if (!given) return sessionStorage.getItem(KEPT_AS) ?? "";
    sessionStorage.setItem(KEPT_AS, given);
  } catch {
    return given;  // it can't be kept, so it stays in the address for a refresh
  }
  history.replaceState(null, "", location.pathname + location.search);
  return given;
}

let key = takeKey();

// A new link opened in this tab changes only the part after the #, which loads nothing.
addEventListener("hashchange", () => {
  const before = key;
  key = takeKey();
  if (key === before) return;
  PanelSplash.markReload();
  location.reload();
});

function dropKey() {
  key = "";
  try { sessionStorage.removeItem(KEPT_AS); } catch { /* it was never kept */ }
}

function keepKey(given) {
  key = given;
  try { sessionStorage.setItem(KEPT_AS, given); } catch { /* it lasts as long as the page */ }
}

// What a page that can't sign in shows. A modal dialog keeps the keyboard off what is behind.
function landing() {
  PanelSplash.gone();
  $("state").textContent = "Not connected";
  for (const button of Object.values(buttons)) button.disabled = true;
  fit();  // nothing else does while no answer comes
  if (!$("landing").open) $("landing").showModal();
  $("landing").focus();
}
// Escape mustn't put it away.
$("landing").addEventListener("cancel", (event) => event.preventDefault());
$("landing").addEventListener("close", () => { $("landing").showModal(); });

// The key was refused, as an old one is after the panel starts again. A remembered browser
// signs in and reloads, but not a second time until a key has been accepted.
let renewing = false;
async function renew() {
  if (renewing) return;
  renewing = true;
  let first = false;
  try { first = !sessionStorage.getItem(TRIED_AS); } catch { /* with nowhere to mark it, don't reload */ }
  const fresh = first ? await PanelRemember.signIn() : "";
  if (!key && fresh) {  // a new link may have come meanwhile
    try {
      sessionStorage.setItem(TRIED_AS, "yes");
      sessionStorage.setItem(KEPT_AS, fresh);
      key = fresh;
      PanelSplash.markReload();
      location.reload();
    } catch { /* it couldn't be kept over a reload */ }
  }
  if (!key) return landing();
  // Still here: a reload can be called off, to keep changes that aren't saved.
  renewing = false;
  lookLater();
}

function notConnected() {
  const error = new Error("This tab isn't connected.");
  error.answered = true;
  error.refused = true;
  return error;
}

async function ask(path, body) {
  if (!key) throw notConnected();
  const sent = key;
  const options = { headers: { "X-Astromech-Key": sent } };
  if (body) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const answer = await fetch(path, options);
  // The key changes each time the panel starts. A newer one may have come meanwhile.
  if (answer.status === 403) {
    if (key === sent) {
      dropKey();
      renew();
    }
    throw notConnected();
  }
  if (key === sent) {
    try { sessionStorage.removeItem(TRIED_AS); } catch { /* it was never marked */ }
  }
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
  const plain = name === "resource" ? "Acts on" : name === "models" ? "Droid hold" : name.replace(/[-_]+/g, " ");
  return about.labels[name] ?? plain.charAt(0).toUpperCase() + plain.slice(1);
}

function addBox(name, help, value, required, note = "") {
  const label = element("label", "", "field");
  const box = document.createElement("input");
  box.value = value;
  box.required = required;
  box.autocomplete = "off";
  box.spellcheck = false;
  // The one the set shows the text of goes in its own part, over that text.
  const shows = name === about.show?.parameter;
  if (shows) box.setAttribute("aria-label", called(name));
  else label.append(element("b", called(name)));
  // What it's for shows when it's pointed at, so the plate has only its labels.
  label.title = [help, note].filter(Boolean).join("\n");
  box.setAttribute("aria-description", help);
  const tell = () => { box.title = box.value || label.title; };  // a long path doesn't fit in the box
  tell();
  box.addEventListener("input", tell);
  box.addEventListener("change", showText);
  label.append(box);
  if (!value && note) label.append(element("span", note, "note"));  // why nothing filled it
  $(shows ? "request-box" : "fields").append(label);
  return box;
}

// Buttons that only one of is on. What comes back is used the way a box is, and `changed`
// is told when someone picks another.
function radios(all, choices, picked, changed = () => {}) {
  let value;
  function pick(wanted) {
    if (value === wanted) return;
    box.value = wanted;
    changed(wanted);
  }
  const box = {
    focus() { (all.find((button) => button.tabIndex === 0) ?? all[0])?.focus(); },
    get value() { return value; },
    set value(wanted) {
      if (value === wanted) return;
      value = wanted;
      const at = choices.findIndex((choice) => choice.value === wanted);
      all.forEach((button, number) => {
        button.setAttribute("aria-checked", String(number === at));
        button.tabIndex = number === Math.max(at, 0) ? 0 : -1;
      });
    },
    set disabled(locked) { for (const button of all) button.disabled = locked; },
  };
  all.forEach((button, number) => {
    button.addEventListener("click", () => pick(choices[number].value));
    button.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const next = (number + step + all.length) % all.length;
      pick(choices[next].value);
      all[next].focus();
    });
  });
  box.value = picked;
  return box;
}

// A parameter that can only be one of a few things: a button for each.
function addChoices(field) {
  const group = document.createElement("div");
  group.className = "choices";
  group.setAttribute("role", "radiogroup");
  group.setAttribute("aria-label", called(field.name));
  const all = field.choices.map((choice) => {
    const button = element("button", "");
    button.type = "button";
    button.setAttribute("role", "radio");
    const words = document.createElement("span");
    words.append(element("b", choice.name || choice.value), element("small", choice.description));
    button.append(document.createElement("i"), words);
    return button;
  });
  const box = radios(all, field.choices, field.value);
  const row = document.createElement("div");
  row.className = "wide";
  row.title = field.description;
  group.setAttribute("aria-description", field.description);
  row.append(element("p", called(field.name)), ...(field.note ? [element("span", field.note, "note")] : []), group);
  group.append(...all);
  $("fields").append(row);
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
  $("request-box").replaceChildren();
  boxes = new Map();
  resource = null;
  tick = null;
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
  $("active").hidden = !about.groups;
  $("active-says").textContent = using.length > 1 ? "Active groups" : "Active group";
  $("active-groups").textContent = $("active-groups").title = using.map((group) => group.name).join(", ") || "None";
  $("no-set").textContent = ["Pick a runbook set to light the board.", about.groups?.error].filter(Boolean).join(" ");
  refreshLibrary();
  const models = about.droids && about.fields.find((field) => field.name === "models");
  if (about.droids) $("droids").hidden = false;  // showPanel hides it, once it is out of sight
  // If no droid has roles, a parameter called crew is about something else.
  const haveCrews = Boolean(about.droids?.choices.some((choice) => choice.crew?.length));
  const crewField = models && haveCrews && about.fields.find((field) => field.name === "crew");
  crewWithoutBox = haveCrews ? about.droids.crew ?? "" : "";
  droid = null;
  crewLoaded = false;
  limitsFor = null;
  if (crew !== null) crew.disabled = true;  // if it's open, it is about the last page
  if (about.droids) {
    problems = {};  // they were another runbook's
    addDroids(models ? { ...about.droids, value: models.value } : about.droids);
    if (models) boxes.set("models", hold);
    else hold.disabled = true;  // an earlier runbook picked it, and its crew
    crew ??= ModelPicker.on({
      ask, play, changed: showCrew, light: (dialog) => hold.light(dialog), problems: () => problems, keep: keepCrew,
      connected: renewDroids,
    });
    crewLoaded = true;
    if (crewField) boxes.set("crew", crew);
    const { choices, kept } = about.droids;
    if (crewField) crew.load(choices, droid, crewField.value || null, crewField.by_variable, kept);
    else crew.load(choices, droid, crewWithoutBox);
  }
  if (about.runbook === null) return;
  if (!about.resource_hidden) resource = addBox("resource", "What this run works on.",
    about.resource, !about.resource_by_variable, about.resource_note);
  for (const field of about.fields) {
    if (field === models || field === crewField) continue;
    if (field.choices?.length) {
      boxes.set(field.name, addChoices(field));
      continue;
    }
    const usual = field.default && !field.by_variable ? `Left empty, it uses "${field.default}".` : "";
    const help = [field.description, usual].filter(Boolean).join(" ");
    // A box a variable fills can be left empty: the panel fills it, or says why not.
    const needed = field.required && field.default === null && !field.by_variable;
    const box = addBox(field.name, help, field.value, needed, field.note);
    boxes.set(field.name, box);
    if (field.browse) addBrowse(field.name, box);
  }
  if (about.tick) {
    const label = element("label", ` ${about.tick.label}`, "tick");
    tick = document.createElement("input");
    tick.type = "checkbox";
    label.prepend(tick);
    const field = $("form").querySelector(".field .row")?.closest(".field");
    if (field) {
      const group = element("div", "", "field-with-tick");
      field.replaceWith(group);
      group.append(label, field);
    } else {
      $("fields").append(label);
    }
  }
  $("fields").classList.toggle("many", $("fields").childElementCount > 5);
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
const NARROW = matchMedia("(max-width: 620px)");
const SMALLEST = 0.6;  // any smaller and nobody could read it
const LARGEST = 1.6;
let fitted = LARGEST;

function fit() {
  const root = document.documentElement;
  const whole = $("console");
  root.style.setProperty("--fit", 1);
  root.style.removeProperty("--across");
  whole.style.minHeight = "";
  if (NARROW.matches) return;
  const width = whole.offsetWidth;
  const across = innerWidth / width;
  const usual = whole.offsetHeight;
  const down = (innerHeight - 16) / usual;
  // It leaves room for the lights on the walls. A window under 1366 wide gives that up bit
  // by bit, so the console doesn't get smaller until it has to.
  const share = Math.min(0.98, Math.max(0.87, (1366 * 0.87) / innerWidth));
  const wide = across * share;
  // During a run it only gets smaller, so it doesn't jump about.
  fitted = Math.max(SMALLEST, Math.min(fitted, wide, down));
  root.style.setProperty("--fit", fitted);
  // In a wide window its plates get wider, and in a tall one longer, up to a point.
  // Then it sits in the middle.
  whole.style.minHeight = `${Math.min((innerHeight - 16) / fitted, usual * 1.3)}px`;
  // If it still has to scroll down, the scroll bar takes some of the width.
  root.style.setProperty("--across", `${Math.min((root.clientWidth * share) / fitted, width * 1.3)}px`);
  root.classList.toggle("no-room", innerWidth - whole.offsetWidth * fitted < 100);
}

function fitAgain() {
  fitted = LARGEST;
  fit();
}

// What a stage's light says: its state, and that state in words.
function newsOf(stage, run) {
  // A stage that had nothing to do stays dark, and says it was skipped.
  // One that sent the work back is dark too, until it looks again.
  const back = stage.sent_back && stage.state === "completed";
  const state = stage.idle || back ? "not-started" : stageState(stage, run);
  const says = state === "waiting" ? "Needs your OK" : stage.idle ? "Skipped" : back ? "Sent back" : STAGES[state] ?? state;
  return { state, says, plain: state === "not-started" && !stage.idle && !back };
}

function showStage(stage, run, small) {
  const { state, says: words, plain } = newsOf(stage, run);
  const item = element("li", "", state);
  const says = element("span", words);
  const asks = stage.gated && !stage.approved_by && state !== "waiting" && !stage.idle;
  // A small tile's own light says it hasn't started.
  if (small && plain) says.className = "unseen";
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
    board.style.setProperty("--lights", stages.length > 8 ? 7 : stages.length > 4 ? 3 : stages.length || 1);
    list.replaceChildren(...stages.map((stage) => showStage(stage, now.boards[at], many)));
  });
  // Work that was sent back goes back to an earlier light, so the count does too.
  const here = now.stages.findIndex((stage) => stage.id === now.stage && stage.state !== "completed");
  const done = now.stages.filter((stage) => stage.state === "completed").length;
  const at = now.run_id === null ? 0 : here >= 0 ? here + 1 : Math.min(done + 1, now.stages.length);
  $("boards").hidden = !now.stages.length;
  $("count-now").textContent = !now.stages.length ? "--/--" : `${two(at)}/${two(now.stages.length)}`;
}

// The bay on the left. A runbook with droids has the token graph and the Droid hold in it,
// and any other has a schematic of its set. The bulbs say what the lights along the top do.
const bay = PanelBay.on({ play, spider: PanelSpider.on({ play, weld }) });
const BULBS = { completed: "done", "in-progress": "working", intended: "working", waiting: "needs", failed: "failed", stopped: "failed" };
function showPanel() {
  if (about.droids || now.usage) {
    $("droids").hidden = !about.droids;
    $("usage").hidden = false;
    bay.widgets();
    return;
  }
  getSounds().catch(() => {});
  const names = about.set?.runbooks ?? [about.runbook];
  const plain = (stage) => (stage.light || stage.id).replace(/[-_]+/g, " ").replace(/^./, (first) => first.toUpperCase())
    .replace(/\b(api|dns|pr|sql|vm)\b/gi, (short) => short.toUpperCase());
  const sections = about.runbook === null ? []
    : now.boards.map(({ stages }, number) => ({ number, name: names[number], stages: stages.map(plain) }));
  bay.schematic(sections, about.set?.at ?? 0, () => { $("droids").hidden = $("usage").hidden = true; });
  bay.light(now.boards.map((run) => run.stages.map((stage) => {
    const news = newsOf(stage, run);
    if (stage.idle) return { state: "skipped", says: news.says };
    return { state: BULBS[news.state] ?? "", says: !news.plain ? news.says : stage.gated && !stage.approved_by ? "Asks first" : "" };
  })));
}

const two = (number) => String(number).padStart(2, "0");


function showClock() {
  const going = now.since === null ? 0 : Math.max(0, Date.now() - now.since) / 1000;
  const seconds = Math.floor(now.worked + going);
  const hours = Math.floor(seconds / 3600);
  $("clock-now").textContent = `${hours ? `${hours}:` : ""}${two(Math.floor(seconds / 60) % 60)}:${two(seconds % 60)}`;
}

// Each agent's share of the job's new tokens, which leaves out the cache. The colour is
// how near Build is to its own limit, where it stops to ask.
const LIGHTS = 16;  // in each agent's bar
function showUsage() {
  const { usage } = now;
  const bars = $("usage-bars");
  if (!usage && !about.droids) return;
  // Between jobs there are no numbers, and the last job's would look like this one's.
  const agents = usage && !usage.last ? usage.agents : [];
  const all = agents.reduce((sum, agent) => sum + agent.tokens, 0);
  if (!all) {
    $("usage-who").replaceChildren();
    $("usage-says").replaceChildren(...(now.state === "running"
      ? [element("span", "The numbers come when an agent finishes", "none")] : []));
    if (!bars.classList.contains("wave")) {
      bars.classList.add("wave");  // keeps the compact layout for the placeholder
      drawRandom(bars);
    }
    return;
  }
  bars.classList.remove("wave");
  const colour = lightColour(usage.limit ?? 0);
  for (const id of ["usage-bars", "usage-who"]) $(id).style.setProperty("--columns", Math.max(4, agents.length));
  const means = (tokens) => `${tokens.toLocaleString()} new tokens, not counting the cache`;
  bars.replaceChildren(...agents.map(({ tokens }) => {
    const column = document.createElement("div");
    column.title = means(tokens);
    const lit = tokens ? Math.max(1, Math.round((tokens / all) * LIGHTS)) : 0;
    for (let light = LIGHTS; light > 0; light--) column.append(element("i", "", light > lit ? "" : colour));
    return column;
  }));
  $("usage-who").replaceChildren(...agents.map(({ name, tokens }) => {
    const who = element("span", name);
    who.title = means(tokens);
    who.append(element("b", `${Math.round((tokens / all) * 100)}%`));
    return who;
  }));
  // The cache is for all the agents together, so it says what it is a share of.
  const says = [[usage.limit, " of round limit", colour],
                [usage.cached, " of all input from\u00a0cache", ""]];
  $("usage-says").replaceChildren(...says.map(([much, what, name]) => {
    const one = element("span", what);
    one.prepend(element("b", much === null ? "–" : `${much}%`, much === null ? "" : name));
    return one;
  }));
}

// With no numbers to show, LEDs are lit at random. The pattern means nothing.
function drawRandom(bars) {
  const columns = 15;
  bars.style.setProperty("--columns", columns);
  bars.replaceChildren(...Array.from({ length: columns }, () => {
    const column = document.createElement("div");
    for (let light = 0; light < LIGHTS; light++) column.append(element("i", "", Math.random() < 0.4 ? "green" : ""));
    return column;
  }));
}

const lightColour = (percent) => percent > 90 ? "red" : percent > 70 ? "yellow" : "green";

// The Droid hold: which AI does the work, and how much of its limits is used.
const LIMITS_EVERY_MS = 300000;
let hold = null;       // the hold's own part, once a runbook has needed it
let crew = null;       // the model picker, once a runbook has needed it
let crewLoaded = false;  // it has this runbook's droids
let crewWithoutBox = "";  // the crew where it has no box: the run's, or the one that the set hides
let droid = null;      // the picked one
let problems = {};     // AI -> what stops it from being used here
let limitsFor = null;  // whose limits are showing
let described = "";    // what the server says of the droid that is showing
const CHECKS_AGAIN_MS = 1000;
let checksTimer = 0;
let checksAsked = 0;   // tells one question about the droids from the next

// After this `hold` is used the way a box is, on the runbook that asks.
function addDroids(droids) {
  if (hold === null) {
    const hologram = DroidHologram.on($("droids"), $("droid-bay"));
    hold = DroidHold.on($("droid-bay"), {
      changed: showDroid, play, quiet, hologram, pressed: () => crew.open(),
      details: (choice, locked) => crewLoaded ? crew.details(choice, locked) : choice.details,
    });
    getSounds().catch(() => {});  // it works without them
  }
  hold.load(droids);
}

function showDroid(choice) {
  droid = choice?.value ?? null;
  described = choice?.description ?? "";
  if (crewLoaded) {
    crew.show(droid);
    if (!boxes.has("crew")) crew.value = crewWithoutBox;  // the run gets it whoever is picked
  }
  showDroidWords();
  startChecks();
  if (now) showButtons();
}

// The crew changed, or there are names for its models.
function showCrew() {
  if (!crewLoaded) return;  // the names came for a runbook that has gone
  hold.problems = crew.withMixes(problems);
  hold.pressable = boxes.has("crew") && crew.usable;
  hold.retell();
  showDroidWords();
  if (whoseLimits() !== limitsFor) askLimits();
  if (now) showButtons();
}

// Saves a droid's picks for the next time the panel opens, one after another so the last wins.
let keeping = Promise.resolve();
function keepCrew(value, text) {
  keeping = keeping.then(() => ask("keep-crew", { droid: value, crew: text })).then(
    () => { if ($("trouble").dataset.from === "keeping") trouble(null); },
    (error) => {
      if (error.refused) return;  // the page says how to connect again, which comes first
      trouble("Your picks work for now, but they couldn't be saved for next time.");
      $("trouble").dataset.from = "keeping";
    });
}

// A droid was connected, so it and any that share its connection can have other models, and
// what holds Run may have been put right.
async function renewDroids() {
  startChecks();
  const page = about.page;
  try {
    const { droids } = await ask("about");
    if (about.page === page) crew.renew(droids?.choices.filter((choice) => choice.connects) ?? []);
  } catch { /* the page says when nothing answers */ }
}

function showDroidWords() {
  $("droid-says").textContent = hold.held || [described, crewLoaded ? crew.news : ""].filter(Boolean).join(" ");
  $("droid-says").classList.toggle("held", hold.held !== "");
  warnDroid();
}

// Why a run can't start with what is picked, if it can't.
const heldBack = () => boxes.get("models")?.held ?? "";

// The small monitor's title for a droid that can't be used. Under it is why.
const NOT_THESE = "These aren't the droids you're looking for";
let warned = null;  // the droid it has sounded for

// A droid that can't be used lights Failed and Needs you, takes the small monitor, and
// sounds once when it is picked.
function warnDroid() {
  const held = heldBack() && droid;
  if (held && held !== warned) play("nope");
  warned = held || null;
  if (!now) return;
  showLights();
  showPage();
}

// Whether each droid can be used here. This has the server find out, which it does in the
// background, and then looks until it is done.
const startChecks = () => lookAtChecks("checks?ask=1");

// Only the newest question's answer counts. Without an answer, what was known still stands,
// and the same question is asked again for as long as this tab is connected.
async function lookAtChecks(question) {
  clearTimeout(checksTimer);
  const mine = ++checksAsked;
  if (!about?.droids) return;
  const page = about.page;
  let known = null;
  try { known = await ask(question); } catch { /* it is asked again below */ }
  if (mine !== checksAsked || about.page !== page) return;
  if (known) {
    problems = known.problems;
    hold.problems = crew.withMixes(problems);
    crew.problemsChanged();
    showDroidWords();
    if (now) showButtons();
  }
  const next = !known ? question : known.asking ? "checks" : null;
  if (next !== null && key) checksTimer = setTimeout(lookAtChecks, CHECKS_AGAIN_MS, next);
}
addEventListener("focus", startChecks);  // you may have just signed in

async function askLimits() {
  if (!crewLoaded) return;
  const { ais } = crew, wanted = whoseLimits();
  if (limitsFor !== wanted) showLimits(null);  // never another droid's numbers
  limitsFor = wanted;
  const all = await Promise.all(ais.map((ai) => ask(`limits?of=${encodeURIComponent(ai)}`)
    .then(({ limits }) => limits, () => [])));  // the page says it has none
  if (limitsFor === wanted) showLimits(crew.mixed ? worst(ais, all) : all[0] ?? []);
}

const whoseLimits = () => [droid, ...crew.ais].join();

// A mix has one bar, for the limit that matters most of all that its AIs have. 5 hours is a
// small part of a week, about an eighth, so its percentage counts for more. One that is nearly
// used up comes before any that isn't, and between those the highest percentage wins.
const FIVE_HOURS_COUNT = 5, NEARLY_USED_UP = 90;
function worst(ais, all) {
  const weight = ({ name, used }) => used >= NEARLY_USED_UP ? used * 100 : name === "5 hours" ? used * FIVE_HOURS_COUNT : used;
  const [most] = all.flatMap((limits, number) => limits.map((limit) => ({ ...limit, ai: ais[number] })))
    .filter(({ used }) => used !== null).sort((a, b) => weight(b) - weight(a));
  if (!most) return [];
  const { details } = about.droids.choices.find((choice) => choice.value === most.ai);
  return [{ name: `${details.title} · ${most.name.toLowerCase()}`, used: most.used }];
}

// 20 lights, 5% each: the first 14 are green, the next 4 yellow and the last 2 red.
// Not every account has both limits. One that is missing gets no bar, unless both are missing.
// One that couldn't be read comes without a number, and says "Not available".
function showLimits(limits) {
  const limitOf = (name) => limits?.find((one) => one.name === name);
  const order = ({ name }) => ["5 hours", "Week", "Month"].indexOf(name);
  const names = limits?.length ? [...limits].sort((a, b) => order(a) - order(b)).map(({ name }) => name)
    : crew.mixed ? ["Limits"] : ["5 hours", "Week"];
  $("limits").replaceChildren(...names.map((name) => {
    const limit = limitOf(name), used = limit?.used ?? null;
    const row = document.createElement("div"), bar = element("div", "", "bar"), top = document.createElement("p");
    bar.setAttribute("aria-hidden", "true");
    top.append(element("span", name), element("b", used !== null ? `${used}% used` : limits ? "Not available" : "Checking"),
      element("span", limit?.resets ? `resets ${moment(limit.resets)}` : ""));
    const lit = Math.ceil((used ?? 0) / 5);
    for (let light = 1; light <= 20; light++) bar.append(element("i", "", light > lit ? "" : lightColour(light * 5)));
    row.append(top, bar);
    return row;
  }));
}

function moment(at) {
  const when = new Date(at), time = { hour: "numeric", ...(when.getMinutes() && { minute: "2-digit" }) };
  const today = when.toDateString() === new Date().toDateString();
  // Further off than the week's days can tell apart, as a month's limit can be.
  if (at - Date.now() > 6 * 24 * 3600 * 1000) return when.toLocaleDateString([], { month: "short", day: "numeric" });
  return when.toLocaleString([], today ? time : { weekday: "short", ...time });
}

const BAD = ["failed", "stopped", "changed", "unknown"];

function showLights() {
  const waiting = now.state === "waiting";
  const held = heldBack() !== "";
  $("red-light").classList.toggle("on", held || BAD.includes(now.state));
  $("blue-light").classList.toggle("on", held || waiting || Boolean(now.link?.your_turn));
  callOut(waiting ? `${now.run_id} ${now.stage} ${now.buttons.includes("approve")}` : now.link?.your_turn ? `${now.run_id} next` : "");
  $("port").classList.toggle("going", now.state === "running");
  const stage = now.state === "running" ? now.stage ?? "" : null;
  if (stage !== null && stage !== stageShown) turnPort();
  stageShown = stage;
}

// The comlink beeps once each time a run starts to need you, and once more if Approve
// only comes later, such as when checks finish. It doesn't for a run that already
// needed you when you opened the page or changed to it.
let needed = null;  // what the run on show needs you for
let neededOn = null;
let speaker = null;
function callOut(need) {
  if (need && need !== needed && neededOn === now.page && $("comlink").ariaPressed === "true") beep(WAKE_SECONDS);
  needed = need;
  neededOn = now.page;
}

function wakeSpeaker() {  // a browser allows no sound until you press something
  speaker ??= new AudioContext();
  if (speaker.state === "suspended") speaker.resume().catch(() => {});
}
for (const pressed of ["pointerdown", "pointerup", "keydown"]) addEventListener(pressed, wakeSpeaker);

const FADE = [0, 0.6, 0.95, 1, 0.9, 0.7, 0.45, 0.28, 0.16, 0.07, 0];  // how loud a bip is, start to end
// A struck metal bar's overtones: how high each is, how loud, and how many seconds it rings
const METAL = [[1, 1, 0.055], [2.76, 0.3, 0.1], [5.4, 0.14, 0.13]];
const WAKE_SECONDS = 1.5;
function beep(wake = 0) {  // two short bips, whose pitch wobbles fast enough to warble
  if (speaker?.state !== "running") return;
  const start = speaker.currentTime + wake;
  if (wake) {  // a monitor's speakers sleep when it is quiet: a hum too soft to hear wakes them
    const hum = new OscillatorNode(speaker, { frequency: 60 });
    hum.connect(new GainNode(speaker, { gain: 0.002 })).connect(speaker.destination);
    hum.start();
    hum.stop(start + 0.5);
  }
  for (const [wait, loud] of [[0.03, 0.25], [0.25, 0.28]]) {
    const at = start + wait;
    const wobble = new OscillatorNode(speaker, { frequency: 87 });
    const depth = new GainNode(speaker, { gain: 137 });
    wobble.connect(depth);
    wobble.start(at);
    wobble.stop(at + 0.14);
    for (const [times, share, rings] of METAL) {
      const tone = new OscillatorNode(speaker, { frequency: 1150 * times });
      const volume = new GainNode(speaker, { gain: 0 });
      volume.gain.setValueCurveAtTime(FADE.map((part) => part * loud * share), at, rings);
      depth.connect(tone.frequency);
      tone.connect(volume).connect(speaker.destination);
      tone.start(at);
      tone.stop(at + rings + 0.005);
    }
  }
}

// The Droid hold's sounds, the bay's, Spider's and the toggles', and how loud each is. "nope" is for a droid that
// can't be used.
const SOUNDS = { click: 0.52, clamp: 0.68, coin: 0.68, lift: 1, servo: 0.68, nope: 0.8, toggle: 0.6, chirp: 0.6, tick: 5 };
const sounds = new Map();   // name -> the sound, once it is here
const playing = new Map();  // name -> what is playing it
let gotSounds = null;
const getSounds = () => gotSounds ??= loadSounds();
async function loadSounds() {
  const decoder = new OfflineAudioContext(1, 1, 44100);  // unlike the speaker, it can start before a press
  await Promise.all(Object.keys(SOUNDS).map(async (name) => {
    const file = await fetch(`parts/droid-${name}.${name === "tick" ? "wav" : "mp3"}`);
    sounds.set(name, await decoder.decodeAudioData(await file.arrayBuffer()));
  }));
}

const muted = () => $("comlink").ariaPressed !== "true"
  || navigator.userActivation?.hasBeenActive === false;  // it would wait, and sound at your first press

// Gives how many milliseconds it takes to be heard, for a movement that keeps time with it.
// A `rate` under 1 is slower and lower. `from` and `lasts` pick out a part of it, in seconds.
function play(name, rate = 1, from = 0, lasts = undefined) {
  if (muted() || !sounds.has(name)) return 0;
  return sound(name, sounds.get(name), SOUNDS[name], rate, from, lasts);
}

function sound(name, buffer, loud, rate = 1, from = 0, lasts = undefined) {
  wakeSpeaker();
  playing.get(name)?.stop();
  const source = new AudioBufferSourceNode(speaker, { buffer, playbackRate: rate });
  source.connect(new GainNode(speaker, { gain: loud })).connect(speaker.destination);
  source.start(0, from, lasts);
  playing.set(name, source);
  return speaker.state === "running" ? Math.min(60, (speaker.outputLatency || 0) * 1000) : 0;
}

// An electric arc for this many seconds: a mains buzz, a hiss that beats with it, and sharp crackles
function weld(seconds) {
  if (muted()) return;
  wakeSpeaker();
  const rate = speaker.sampleRate, buffer = new AudioBuffer({ length: Math.ceil(seconds * rate), sampleRate: rate });
  const wave = buffer.getChannelData(0);
  let crackle = 0, gust = 1, soft = 0;
  for (let at = 0; at < wave.length; at++) {
    const time = at / rate, beat = Math.abs(Math.sin(Math.PI * 120 * time)), noise = Math.random() * 2 - 1;
    if (Math.random() < 95 / rate) crackle = 0.4 + Math.random() * 0.6;
    if (Math.random() < 24 / rate) gust = 0.35 + Math.random() * 0.65;
    crackle *= Math.exp(-420 / rate);
    soft += (noise - soft) * 0.45;  // takes the edge off the hiss
    const ends = Math.min(1, time / 0.008, (seconds - time) / 0.04);
    wave[at] = ends * (soft * (0.1 + 0.32 * beat ** 3) * gust + noise * crackle * 0.75 + (beat - 0.64) * 0.16);
  }
  sound("weld", buffer, 0.55);
}

// Every toggle clicks as its cap lands, a little lower on the way back.
document.addEventListener("change", ({ target }) => {
  if (target.type === "checkbox" && target.closest(".tick")) play("toggle", target.checked ? 1 : 0.82);
});

function quiet() {
  for (const sound of playing.values()) sound.stop();
  playing.clear();
}

$("comlink").addEventListener("click", () => {
  const on = $("comlink").ariaPressed !== "true";
  $("comlink").ariaPressed = String(on);
  $("comlink").title = on ? "Beeps when a run needs you, and the Droid hold makes its sounds. Press to mute."
    : "Muted. Press to hear a beep when a run needs you, and the Droid hold's sounds.";
  if (on) beep();
  else quiet();
});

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

// The head of the centre panel: the runbook that is showing, and what is going on with it.
// A command that would put things right waits behind "Show fix".
function showOutcome() {
  const { set } = about;
  $("runbook-title").textContent = set ? set.runbooks[set.at] : about.runbook ?? "";
  $("why").textContent = now.message ?? "";
  const command = now.command ?? "";
  if ($("command").textContent !== command) showFix(false);
  $("command").textContent = command;
  $("show-fix").hidden = !command;
}

function showFix(open) {
  $("command").hidden = !open;
  $("show-fix").setAttribute("aria-expanded", String(open));
  $("show-fix").textContent = open ? "Hide fix" : "Show fix";
}
$("show-fix").addEventListener("click", () => showFix($("command").hidden));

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
  const why = heldBack(), held = why !== "";
  const words = held ? NOT_THESE + why
    : (link && state === "waiting" ? "" : screenWords()) || (link?.url ?? "");
  const open = $("open-page");
  const pictured = link?.picture === "ready" && pictureOf === link.url;
  $("page-logo").hidden = Boolean(words);
  if ($("page-words").textContent !== words) {
    if (held) $("page-words").replaceChildren(element("b", NOT_THESE), element("small", why));
    else $("page-words").textContent = words;
  }
  $("page-words").classList.toggle("nope", held);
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
  const boxed = about.show && boxes.has(about.show.parameter);
  $("shown-name").textContent = about.show ? called(boxed ? about.show.parameter : about.show.name) : "";
  $("request").hidden = !text && !boxed;
  showHidden();
  if (now.run_id === null) fitAgain();
  else fit();
}

// What the set decides, to look at. It can't be changed here. It takes the
// place of the text on the screen while the switch is on.
function showHidden() {
  const all = Object.entries(now.hidden);
  const list = $("hidden");
  const worded = $("shown").textContent !== "";
  $("show-hidden").hidden = !all.length;
  list.hidden = !all.length || !$("hidden-on").checked;
  $("shown").hidden = !worded || !list.hidden;
  // Its space is kept while it's off, so the switch moves nothing.
  $("screen").hidden = !worded && !all.length;
  $("screen").classList.toggle("off", !worded && list.hidden);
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
  const locked = now.run_id !== null;
  if (tick) {
    if (locked && now.parameters) tick.checked = Boolean(now.parameters[about.tick.parameter]);
    if (!locked && tick.disabled) tick.checked = false;
  }
  const none = resource === null && boxes.size === 0 && !tick && about.lists_parameters;
  $("no-boxes").hidden = locked || !(now.needs || (none && !about.show));
  showText();
  showHidden();
  $("no-boxes").textContent = now.needs ? `${now.needs}.` : "Nothing to fill in. Press Run.";
  for (const box of [resource, tick, ...boxes.values()].filter(Boolean)) box.disabled = locked;
  if (about.droids) showDroidWords();  // locked, it doesn't say what is wrong
  for (const browse of document.querySelectorAll("#fields button, #request-box button")) browse.disabled = locked;
}

function showButtons() {
  for (const [name, button] of Object.entries(buttons)) button.disabled = pressing || !now.buttons.includes(name);
  buttons.start.disabled ||= heldBack() !== "";
  buttons.start.title = heldBack();
  buttons.new.hidden = !now.buttons.includes("new");
  $("new-job").hidden = !about?.set;
  $("new-job").disabled = pressing || now.boards.some((board) => board.state === "running");
  const shown = MIDDLE.find((name) => now.buttons.includes(name)) ?? "start";
  for (const name of MIDDLE) buttons[name].hidden = name !== shown;
  buttons.start.textContent = now.state === "running" ? "Running" : "Run";
}

function choose(name) {
  chosen = name;
  for (const row of rows) row.element.hidden = name !== ALL && row.line.who !== name;
  for (const [who, button] of streams) button.setAttribute("aria-pressed", String(who === name));
  // The small screen shows the end of the stream you picked.
  $("last-lines").replaceChildren(...rows.filter((row) => !row.element.hidden).slice(-8)
    .map(({ line }) => element("span", line.who === RUN ? line.text : `${line.who}: ${line.text}`, LEVELS[line.level])));
  $("log").scrollTop = $("log").scrollHeight;
}

function addStream(name) {
  const button = element("button", name, "plain");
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

// Every so often, never on a beat, a line rolls down the lower monitor.
function sweepLater() {
  setTimeout(() => {
    if (!document.hidden && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      $("sweep").animate([{ opacity: 1, transform: "none" },
        { opacity: 1, transform: `translateY(${$("page-tube").offsetHeight + 34}px)` }],
      { duration: 1400 + Math.random() * 1400 });
    }
    sweepLater();
  }, 7000 + Math.random() * 18000);
}

sweepLater();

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
  if (message) PanelSplash.gone();  // it mustn't cover what is wrong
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
    showUsage();
    showPanel();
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

let nextLook = 0;
function lookLater() {  // only ever one waiting
  clearTimeout(nextLook);
  nextLook = setTimeout(keepLooking, EVERY_MS);
}

async function keepLooking() {
  try {
    await lookOnce();
    PanelSplash.ready();
    if ($("trouble").dataset.from === "looking") trouble(null);
  } catch (error) {
    now = null;
    for (const button of Object.values(buttons)) button.disabled = true;
    $("state").textContent = "Not connected";
    trouble(error.refused ? null : error.answered ? error.message
      : "The panel isn't answering. If you closed it, a run that was going is still going.");
    $("trouble").dataset.from = "looking";
    if (key || !error.refused) lookLater();  // without a key, asking is no use
    return;
  }
  lookLater();
}

async function press(path, body) {
  if (pressing) return;
  pressing = true;
  showButtons();
  try {
    trouble(null);
    await ask(path, body);
  } catch (error) {
    if (!error.refused) trouble(error.answered ? error.message : "The panel isn't answering.");
    $("trouble").dataset.from = "pressing";
  }
  try { await lookOnce(); } catch { /* the next look says so */ }
  pressing = false;
  if (now) showButtons();
}

$("form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (heldBack()) return;
  const parameters = Object.fromEntries([...boxes].map(([name, box]) => [name, box.value]));
  if (tick) parameters[about.tick.parameter] = tick.checked ? "yes" : "";
  press("start", { page: about.page, parameters, resource: resource?.value ?? "" });
});
buttons.approve.addEventListener("click", () => press("approve", { run_id: now.run_id, stage: now.stage, read: now.for_approval }));
for (const name of ["carry-on", "pause", "keep-going", "new"]) {
  buttons[name].addEventListener("click", () => press(name, { run_id: now.run_id }));
}
// A new job puts every runbook's run away. It asks first if work that finished would be
// left without the last runbook having finished too.
$("new-job").addEventListener("click", () => {
  const states = now.boards.map((board) => board.state);
  const last = states.length - 1;
  const done = states.slice(0, last).lastIndexOf("succeeded");
  const { runbooks } = about.set;
  if (done < 0 || states[last] === "succeeded") return startJob();
  question("New job", `${runbooks[done]} finished, but ${runbooks[last]} hasn't. Start a new job anyway? The old runs are kept.`, "Start new job")
    .then((yes) => { if (yes) startJob(); });
});

// The panel's own "are you sure?". Cancel, or Escape, is a no.
let answer = null;
function question(title, words, yes) {
  answer?.(false);
  $("ask-title").textContent = title;
  $("ask-says").textContent = words;
  $("ask-yes").textContent = yes;
  if (!$("ask").open) $("ask").showModal();
  return new Promise((give) => { answer = give; });
}
function settle(yes) {
  const give = answer;
  answer = null;
  $("ask").close();
  give?.(yes);
}
$("ask-no").addEventListener("click", () => settle(false));
$("ask-yes").addEventListener("click", () => settle(true));
// Closed some other way. By the time this is heard, the next question may be up.
$("ask").addEventListener("close", () => { if (!$("ask").open) settle(false); });

// The key clicks, and stays down and dark until the screen has cleared.
async function startJob() {
  play("click");
  $("new-job").classList.add("out");
  await press("new-job", { page: about.page });
  $("new-job").classList.remove("out");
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

const mayLeave = async () => !saving && (!dirty() || question("Unsaved changes",
  "This group has changes that aren't saved. Leave without saving them?", "Leave without saving"));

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

async function pickGroup(id) {
  if (draft?.id === id && !dirty() && draft.version === about.groups.version) return;
  if (await mayLeave()) openDraft(groupOf(id));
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
  const { id, version } = draft;  // what was asked about: the server says no if it has changed
  if (!await question("Delete group", `Delete ${group.name}?\n\n${who}`, "Delete") || saving) return;
  saving = true;
  $("group-all").disabled = true;
  let gone = false;
  try {
    await ask("delete-group", { version, id });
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

$("copy-group").addEventListener("click", async () => {
  const group = groupOf(draft.id);
  if (!group || !await mayLeave()) return;
  openDraft(group, true);
  $("group-name").focus();
});
$("new-group").addEventListener("click", async () => {
  if (!await mayLeave()) return;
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

async function closeLibrary() {
  if (!await mayLeave()) return;
  draft = null;
  guard();
  showHologram();
  $("library").close();
  $("groups").focus();
}

$("close-library").addEventListener("click", closeLibrary);
// Escape is taken here: a browser may close a dialog on a second one whatever it says.
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !$("library").open || $("ask").open) return;  // the question takes its own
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
    if (error.refused) return;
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

// Scomp Trace opens in a window of its own. A browser that won't open one shows
// the plain log over the panel instead.
$("open-log").addEventListener("click", async () => {
  // Opened now, while the browser still counts this as the click's doing.
  const trace = window.open("", "scomp-trace", "popup,width=1000,height=720");
  if (!trace) {
    $("log-side").showModal();
    $("log").scrollTop = $("log").scrollHeight;
    return;
  }
  try {
    const { url } = await ask("scomp", {});
    trace.location.replace(url);
    trace.focus();
  } catch (error) {
    trace.close();
    if (error.refused) return;
    trouble(error.answered ? error.message : "The panel isn't answering.");
  }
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
}, 250);

setInterval(() => {
  if (document.hidden) return;
  askLimits();
  startChecks();
}, LIMITS_EVERY_MS);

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

// The logic display: each square is lit through a colour wheel that turns behind
// it, so it drifts from one colour to the next. It's quicker while a run is going,
// red when it fails, and a slow amber pulse when it needs you.
const DIM = [16, 14, 12];
const WHEELS = {
  usual: [[245, 248, 255], [150, 156, 166], DIM, [60, 120, 255], [215, 222, 235], [96, 102, 112], DIM, [245, 248, 255], [120, 126, 138], [36, 78, 220]],
  bad: [[255, 48, 30], DIM, [150, 20, 12], DIM, [255, 120, 70], DIM],
  needs: [[255, 176, 46], DIM, [255, 226, 150], [214, 116, 16], DIM, [255, 150, 30]],
};
const ACROSS = 40;
const DOWN = 6;
const squares = Array.from({ length: ACROSS * DOWN }, (_, at) => ({
  turn: (at % ACROSS) / ACROSS + Math.random() * 0.5,
  speed: (0.5 + Math.random()) * (Math.random() < 0.3 ? -1 : 1),
}));
const board = $("logic").firstElementChild.getContext("2d");
let beat = 0;
function turnWheels(seconds) {
  const wheel = $("red-light").classList.contains("on") ? WHEELS.bad
    : $("blue-light").classList.contains("on") ? WHEELS.needs : WHEELS.usual;
  const pace = now?.state === "running" ? 0.3 : 0.05;  // turns a second
  beat += seconds;
  board.globalAlpha = wheel === WHEELS.needs ? 0.65 + 0.35 * Math.cos(beat * 3) : 1;
  board.clearRect(0, 0, ACROSS * 10, DOWN * 10);
  squares.forEach((square, at) => {
    square.turn = (square.turn + square.speed * pace * seconds + 1) % 1;
    const place = square.turn * wheel.length;
    const from = wheel[Math.floor(place) % wheel.length];
    const to = wheel[(Math.floor(place) + 1) % wheel.length];
    const mixed = from.map((part, i) => Math.round(part + (to[i] - part) * (place % 1)));
    board.fillStyle = `rgb(${mixed})`;
    board.fillRect((at % ACROSS) * 10 + 1, Math.floor(at / ACROSS) * 10 + 1, 8, 8);
  });
}
turnWheels(0);
setInterval(() => {
  if (!document.hidden) turnWheels(matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 0.08);
}, 80);

let remembered = null;  // what this browser keeps for this panel, if the panel knows it

function sayRemember() {
  $("remember").textContent = remembered ? "Forget this browser" : "Remember this browser";
}

// The worker that says the panel isn't running. The page works without it.
function registerWorker() {
  try {
    navigator.serviceWorker?.register("worker.js").catch(() => {});
  } catch { /* refused at once */ }
}

// Only at the panel's usual address, or the browser wouldn't find what it kept next time.
async function offerRemember() {
  $("remember").hidden = true;
  if (location.hostname !== "127.0.0.1" || typeof indexedDB === "undefined") return;
  try {
    const { usual, panel, browsers } = await ask("remembering");
    if (!usual) return;
    registerWorker();
    const record = await PanelRemember.kept(panel);
    remembered = record && browsers.includes(record.browser) ? record : null;
  } catch {
    return;
  }
  sayRemember();
  $("remember").hidden = false;
}

$("remember").addEventListener("click", async () => {
  const focused = document.activeElement === $("remember");
  $("remember").disabled = true;
  try {
    if (remembered) {
      await PanelRemember.forget(ask, remembered);
      remembered = null;
    } else {
      remembered = await PanelRemember.remember(ask);
    }
    trouble(null);
  } catch (error) {
    if (!error.refused) {
      trouble(remembered ? "This browser couldn't be forgotten, so don't count on it being gone."
        : "This browser couldn't be remembered.");
      $("trouble").dataset.from = "pressing";
    }
  }
  sayRemember();
  $("remember").disabled = false;
  if (focused) $("remember").focus();  // disabling it let go of it
});

async function begin() {
  if (!key) {
    const fresh = await PanelRemember.signIn();  // once: nothing here tries again
    if (!key && fresh) keepKey(fresh);
    if (!key) return landing();
  }
  offerRemember();
  keepLooking();
}
begin();
