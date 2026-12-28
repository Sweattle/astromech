// Scomp Trace: asks for the log's new lines and shows them in Monaco, a stream for each
// speaker and each CLI. The log is text written by AIs, so it only ever goes into the
// editor as text.

const EVERY_MS = 500;
const ALL = "All";
const DIFFS = "Diffs";
// A CLI's stream is private to its own tab: "All" is the run's log only.
const CLIS = [["claude-code", "Claude Code CLI"], ["codex", "Codex CLI"], ["grok", "Grok CLI"],
  ["gemini", "Gemini CLI"], ["copilot", "Copilot CLI"]];
const LANGUAGES = { py: "python", js: "javascript", ts: "typescript", md: "markdown", css: "css",
  html: "html", ps1: "powershell", yml: "yaml", yaml: "yaml", xml: "xml", sh: "shell", cs: "csharp" };
const BLANK = "\u00a0";

const $ = (id) => document.getElementById(id);

let editor = null;
let differ = null;
let position = 0;
let cliPositions = {};
let logName = null;
let connected = false;
let following = true;
let lastTop = 0;
let chosen = ALL;
let streams = new Map();  // name -> {button, count, total, model, margin}
let speakers = [];        // in the order first heard, which picks each one's colour
let changes = [];         // every EDIT, WRITE and DELETE in the log
let writing = new Map();  // speaker -> the change its next lines belong to
let open = null;          // the change on show

function streamFor(name) {
  if (streams.has(name)) return streams.get(name);
  const button = document.createElement("button");
  const count = document.createElement("span");
  button.type = "button";
  button.append(name, count);
  button.setAttribute("aria-pressed", String(name === chosen));
  button.addEventListener("click", () => choose(name));
  count.className = "count";
  count.textContent = "0";
  // Diffs stays last.
  $("streams").insertBefore(button, streams.get(DIFFS)?.button ?? null);
  const model = name === DIFFS ? null : monaco.editor.createModel("", "scomp");
  const stream = { button, count, total: 0, model, margin: [] };
  streams.set(name, stream);
  return stream;
}

function tally(stream) {
  stream.total += 1;
  stream.count.textContent = stream.total;
}

function choose(name) {
  chosen = name;
  for (const [other, { button }] of streams) button.setAttribute("aria-pressed", String(other === name));
  $("river").hidden = name === DIFFS;
  $("changes").hidden = name !== DIFFS;
  if (name !== DIFFS) {
    const { model, margin } = streams.get(name);
    editor.setModel(model);
    // The time and speaker sit in the margin, so wrapped lines stay under the message.
    editor.updateOptions({ lineNumbers: (number) => margin[number - 1] ?? "" });
    if (following) editor.revealLine(model.getLineCount());
  } else if (open !== null) {
    show(open);
  }
  showState();
}

// Adds one log line to the end of a stream.
function append(stream, line) {
  const { model, margin } = stream;
  const first = margin.length === 0;
  const last = model.getLineCount();
  const column = model.getLineMaxColumn(last);
  const parts = line.text.split(/\r\n|\r|\n|\u2028|\u2029/);
  const from = first ? 1 : last + 1;
  // What a command printed has no time. Its speaker stays under the others.
  const label = `${line.time.slice(0, 8).padEnd(8)}  ${line.who}`.padEnd(25).replaceAll(" ", BLANK);
  parts.forEach((_, at) => margin.push(at ? "" : label));
  model.applyEdits([{ range: new monaco.Range(last, column, last, column),
    text: (first ? "" : "\n") + parts.join("\n") }]);
  const bar = /^ {2}\+ /.test(line.text) ? "bar-added" : /^ {2}- /.test(line.text) ? "bar-removed"
    : line.level === 2 ? "bar-warning" : line.level === 3 ? "bar-error" : null;
  const colour = `speaker-${speakers.indexOf(line.who) % 6}`;
  model.deltaDecorations([], parts.map((_, at) => ({
    range: new monaco.Range(from + at, 1, from + at, 1),
    options: { isWholeLine: true, linesDecorationsClassName: bar, lineNumberClassName: colour },
  })));
}

// Gathers the lines under an EDIT, WRITE or DELETE, for the Diffs stream.
function collect(line) {
  const head = /^(EDIT|WRITE|DELETE): (.+)$/.exec(line.text);
  if (head) {
    const change = { what: head[1], file: head[2], who: line.who, time: line.time.slice(0, 8),
      before: [], after: [] };
    writing.set(line.who, change);
    changes.push(change);
    listChange(changes.length - 1);
    return change;
  }
  const part = /^ {2}([-+]) (.*)$/.exec(line.text);
  const change = writing.get(line.who);
  if (part && change) {
    (part[1] === "-" ? change.before : change.after).push(part[2]);
    return change;
  }
  writing.delete(line.who);
  return null;
}

function listChange(at) {
  const { time, who, what, file } = changes[at];
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = `${time}  ${who}: ${what} ${file}`;
  button.addEventListener("click", () => show(at));
  $("files").append(button);
  tally(streams.get(DIFFS));
  open ??= at;
}

function show(at) {
  open = at;
  const { file, before, after } = changes[at];
  const language = LANGUAGES[file.split(".").pop()] ?? "plaintext";
  const old = differ.getModel();
  const original = monaco.editor.createModel(before.join("\n"), language);
  const modified = monaco.editor.createModel(after.join("\n"), language);
  for (const [model, lines, bar] of [[original, before, "bar-removed"], [modified, after, "bar-added"]]) {
    model.deltaDecorations([], lines.map((_, number) => ({
      range: new monaco.Range(number + 1, 1, number + 1, 1),
      options: { linesDecorationsClassName: bar },
    })));
  }
  differ.setModel({ original, modified });
  old?.original.dispose();
  old?.modified.dispose();
  $("about").textContent = `${file}: how the lines were (left) and are now (right). `
    + "The log keeps only changed lines.";
  [...$("files").children].forEach((button, number) => button.setAttribute("aria-pressed", String(number === at)));
}

function addLine(line, cli) {
  if (!speakers.includes(line.who)) speakers.push(line.who);
  // "All" and "Diffs" are this page's own streams, so a speaker can't share their names.
  const who = line.who === ALL || line.who === DIFFS ? "Unknown" : line.who;
  for (const name of cli ? [cli] : [ALL, who]) {
    const stream = streamFor(name);
    tally(stream);
    append(stream, line);
  }
  return cli ? null : collect(line);
}

function showState() {
  $("state").textContent = !connected ? "Not connected" : following ? "Live" : "Paused";
  $("live").hidden = following || chosen === DIFFS;
  $("empty").hidden = chosen === DIFFS || streams.get(chosen).total > 0;
}

function addLines(lines, cli) {
  if (!lines.length) return;
  const touched = new Set(lines.map((line) => addLine(line, cli)));
  if (open !== null && chosen === DIFFS && touched.has(changes[open])) show(open);
  if (following && chosen !== DIFFS) editor.revealLine(editor.getModel().getLineCount());
}

function startAgain() {
  for (const { model } of streams.values()) model?.dispose();
  streams = new Map();
  speakers = [];
  changes = [];
  writing = new Map();
  cliPositions = {};
  open = null;
  chosen = ALL;
  following = true;
  $("streams").replaceChildren();
  $("files").replaceChildren();
  streamFor(DIFFS);
  streamFor(ALL);
  choose(ALL);
}

async function ask(address) {
  const answer = await fetch(address);
  if (!answer.ok) throw new Error(await answer.text());
  return answer.json();
}

async function look() {
  try {
    const news = await ask(`lines?from=${position}`);
    connected = true;
    if (logName !== null && logName !== news.log) {
      location.reload();  // Scomp Trace was started again on another log
      return;
    }
    if (logName === null) {
      logName = news.log;
      $("log-name").textContent = logName;
      document.title = `${logName.split(/[\\/]/).pop()} - Scomp Trace`;
    }
    if (news.restarted) startAgain();
    position = news.position;
    addLines(news.lines);
    for (const [slug, name] of CLIS) {
      const cli = await ask(`cli/${slug}?from=${cliPositions[slug] ?? 0}`);
      cliPositions[slug] = cli.position;
      addLines(cli.lines, name);
    }
    showState();
  } catch (error) {
    connected = false;
    showState();
  }
  setTimeout(look, EVERY_MS);
}

// Under an EDIT or WRITE, the changed lines fold away.
function folds(model) {
  const ranges = [];
  let head = 0;
  for (let at = 1; at <= model.getLineCount() + 1; at++) {
    const line = at <= model.getLineCount() ? model.getLineContent(at) : "";
    if (/^ {2}[-+] /.test(line)) continue;
    if (head && at - 1 > head) ranges.push({ start: head, end: at - 1 });
    head = /^(EDIT|WRITE|DELETE): /.test(line) ? at : 0;
  }
  return ranges;
}

function begin() {
  monaco.languages.register({ id: "scomp" });
  monaco.languages.registerFoldingRangeProvider("scomp", { provideFoldingRanges: folds });
  monaco.editor.defineTheme("scomp", { base: "vs-dark", inherit: true, rules: [], colors: {
    // The bars show what changed, so nothing is filled in.
    "diffEditor.insertedLineBackground": "#00000000", "diffEditor.insertedTextBackground": "#00000000",
    "diffEditor.removedLineBackground": "#00000000", "diffEditor.removedTextBackground": "#00000000",
  } });
  const look_ = { theme: "scomp", readOnly: true, automaticLayout: true, scrollBeyondLastLine: false,
    fontSize: 13, unicodeHighlight: { ambiguousCharacters: false }, links: false };
  editor = monaco.editor.create($("river"), { ...look_, model: null, wordWrap: "on",
    wrappingIndent: "same", lineNumbersMinChars: 27, showFoldingControls: "always" });
  differ = monaco.editor.createDiffEditor($("diff"), { ...look_, renderSideBySide: true,
    useInlineViewWhenSpaceIsLimited: false, ignoreTrimWhitespace: false,
    hideUnchangedRegions: { enabled: false } });

  // Scrolling up pauses; scrolling back to the bottom goes live again.
  editor.onDidScrollChange(({ scrollTop, scrollHeight }) => {
    const atBottom = scrollHeight - scrollTop - editor.getLayoutInfo().height < 30;
    if (atBottom) following = true;
    else if (scrollTop < lastTop) following = false;
    lastTop = scrollTop;
    showState();
  });
  $("live").addEventListener("click", () => {
    following = true;
    editor.revealLine(editor.getModel().getLineCount());
    showState();
  });
  $("find").addEventListener("click", () => {
    if (chosen !== DIFFS) editor.getAction("actions.find").run();
  });

  startAgain();
  look();
}

require.config({ paths: { vs: "monaco/vs" } });
require(["vs/editor/editor.main"], begin);
