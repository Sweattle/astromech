// Scomp Trace: asks for new log lines, and shows one stream of them.
// Log text only ever goes in through textContent, so it can't act as HTML.
"use strict";

const ALL = "All";
const EVERY_MS = 500;

const river = document.getElementById("river");
const streams = document.getElementById("streams");
const search = document.getElementById("search");
const live = document.getElementById("live");
const state = document.getElementById("state");
const empty = document.getElementById("empty");

let position = 0;      // how much of the log we have, in bytes
let logName = null;
let connected = false;
let following = true;  // keep the newest line in view
let lastTop = 0;       // where the river was at the last scroll
let chosen = ALL;
let rows = [];         // {who, words, element} for every line
let tabs = new Map();  // speaker -> {button, count, total}

function addTab(name) {
  const button = document.createElement("button");
  const count = document.createElement("span");
  button.type = "button";
  button.append(name, count);
  button.setAttribute("aria-pressed", String(name === chosen));
  button.addEventListener("click", () => choose(name));
  count.className = "count";
  count.textContent = "0";
  streams.append(button);
  tabs.set(name, { button, count, total: 0 });
}

function choose(name) {
  chosen = name;
  for (const [tab, { button }] of tabs) button.setAttribute("aria-pressed", String(tab === name));
  filter();
}

function matches(row) {
  return (chosen === ALL || row.who === chosen)
    && row.words.includes(search.value.trim().toLowerCase());
}

function filter() {
  for (const row of rows) row.element.hidden = !matches(row);
  afterChange();
}

function afterChange() {
  const shown = rows.some((row) => !row.element.hidden);
  empty.hidden = shown;
  empty.textContent = rows.length ? "No lines match" : "Waiting for the first line";
  if (following) river.scrollTop = river.scrollHeight;
  showState();
}

function showState() {
  state.textContent = !connected ? "Not connected" : following ? "Live" : "Paused";
  live.hidden = following;
}

function cell(name, text) {
  const span = document.createElement("span");
  span.className = name;
  span.textContent = text;
  return span;
}

function addLine(line) {
  // "All" is this page's own stream, so a speaker can't share its name.
  const who = line.who === ALL ? "Unknown" : line.who;
  if (!tabs.has(who)) addTab(who);
  for (const name of [ALL, who]) {
    const tab = tabs.get(name);
    tab.total += 1;
    tab.count.textContent = tab.total;
  }
  const element = document.createElement("div");
  const colour = ([...tabs.keys()].indexOf(who) - 1) % 6;
  element.className = `line level-${line.level} speaker-${colour}`;
  const time = cell("time", line.time);
  time.title = line.date;
  element.append(time, cell("who", who), cell("text", line.text));
  const row = { who, words: `${who} ${line.text}`.toLowerCase(), element };
  element.hidden = !matches(row);
  rows.push(row);
  return element;
}

function startAgain() {
  rows = [];
  tabs = new Map();
  chosen = ALL;
  river.replaceChildren();
  streams.replaceChildren();
  addTab(ALL);
}

async function look() {
  try {
    const answer = await fetch(`lines?from=${position}`);
    if (!answer.ok) throw new Error(await answer.text());
    const news = await answer.json();
    connected = true;
    if (logName !== null && logName !== news.log) {
      location.reload();  // Scomp Trace was started again on another log
      return;
    }
    if (logName === null) {
      logName = news.log;
      document.getElementById("log-name").textContent = logName;
      document.title = `${logName.split(/[\\/]/).pop()} - Scomp Trace`;
    }
    if (news.restarted) startAgain();
    position = news.position;
    if (news.lines.length || news.restarted) {
      river.append(...news.lines.map(addLine));
      afterChange();
    }
    showState();
  } catch (error) {
    connected = false;
    showState();
  }
  setTimeout(look, EVERY_MS);
}

// Scrolling up pauses; scrolling back to the bottom goes live again.
river.addEventListener("scroll", () => {
  const atBottom = river.scrollHeight - river.scrollTop - river.clientHeight < 30;
  if (atBottom) following = true;
  else if (river.scrollTop < lastTop) following = false;
  lastTop = river.scrollTop;
  showState();
});
// A new window size moves the bottom. That isn't you scrolling, so stay live.
new ResizeObserver(() => {
  if (following) river.scrollTop = river.scrollHeight;
}).observe(river);
live.addEventListener("click", () => {
  following = true;
  afterChange();
});
search.addEventListener("input", filter);

startAgain();
look();
