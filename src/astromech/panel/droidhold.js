// The Droid hold: two keys and the picked droid's medallion on a plate, and behind it the
// Droid Bay, a plate with a key for every droid. page.js says which AIs there are, and is
// told what is picked. The HTML here does the work. droidmachine.js draws it in 3D, and
// where it can't, this is drawn with CSS.
"use strict";

const DroidHold = (() => {
  // Each one's name on its key, the key's colours unlit and lit, and its emblem: its colours
  // unlit and lit, the picture's size, and the picture. The medallion is parts/droid-<value>.webp.
  // The Grok, Qwen, DeepSeek and Copilot emblems are from @lobehub/icons-static-svg 1.107.0 (MIT).
  const DROIDS = {
    ClaudeCode: { label: "Claude", paint: "#ee825b", lit: "#df947e", ink: "#201912aa", glow: "#fff5e7", size: "0 0 22 14", line: "M4 0h14v2h1v4h3v2h-3v3h-1v3h-2v-3h-1v3h-2v-3H9v3H7v-3H6v3H4v-3H3V8H0V6h3V2h1zM6 3v3h2V3zm8 0v3h2V3z" },
    Codex: { label: "Codex", paint: "#fff", lit: "#edffff", ink: "#201912aa", glow: "#131416", size: "0 0 26 16", line: "M3 .4l9.6 7L3 14.4V10.300l4-2.900-4-2.900zM13 12h10v3H13z" },
    Grok: { label: "Grok", paint: "#949ba4", lit: "#ffbd59", ink: "#151719", glow: "#292d33", size: "0 0 24 24", line: "M9.27 15.29l7.978-5.897c.391-.29.95-.177 1.137.272.98 2.369.542 5.215-1.41 7.169-1.951 1.954-4.667 2.382-7.149 1.406l-2.711 1.257c3.889 2.661 8.611 2.003 11.562-.953 2.341-2.344 3.066-5.539 2.388-8.42l.006.007c-.983-4.232.242-5.924 2.75-9.383.06-.082.12-.164.179-.248l-3.301 3.305v-.01L9.267 15.292M7.623 16.723c-2.792-2.67-2.31-6.801.071-9.184 1.761-1.763 4.647-2.483 7.166-1.425l2.705-1.25a7.808 7.808 0 00-1.829-1A8.975 8.975 0 005.984 5.83c-2.533 2.536-3.33 6.436-1.962 9.764 1.022 2.487-.653 4.246-2.34 6.022-.599.63-1.199 1.259-1.682 1.925l7.62-6.815" },
    Gemini: { label: "Gemini", paint: "#4686ec", lit: "#4686ec", ink: "#201912aa", glow: "#fffafa", size: "-4 0 28 20", line: "M10 0c1 6 4 9 10 10-6 1-9 4-10 10C9 14 6 11 0 10 6 9 9 6 10 0z" },
    Splice: { label: "Splice", paint: "#ab2928", lit: "#ab2928", ink: "#201912aa", glow: "#ffe4bc", size: "0 0 24 24", line: "M1 4H7V5H8L17 16H23V21H17V19H16L7 8H1ZM1 16H7L9 13L11 16L8 20H1ZM13 9L17 4H23V9H18L15 12Z" },
    Qwen: { label: "Qwen", paint: "#7b4fd0", lit: "#a47bff", ink: "#201912aa", glow: "#f4ecff", size: "0 0 24 24", line: "M19.713 2.825h-5.907c0-.251-.066-.503-.196-.728L12.819.728A1.46 1.46 0 0 0 11.559 0h-1.58c-.52 0-1 .275-1.26.728l-2.42 4.19a1.45 1.45 0 0 0 0 1.453l.791 1.37c.26.448.74.727 1.26.727h11.36c.52 0 1-.275 1.26-.728l.79-1.37a1.45 1.45 0 0 0 0-1.451l-.79-1.37a1.46 1.46 0 0 0-1.26-.728zM.195 9.905l2.951 5.115a1.46 1.46 0 0 0-.531.531l-.791 1.37a1.45 1.45 0 0 0 0 1.452l.79 1.37c.26.448.74.727 1.26.727h4.84c.52 0 1-.275 1.26-.728l.79-1.37a1.45 1.45 0 0 0 0-1.451L5.086 7.083a1.46 1.46 0 0 0-1.26-.728h-1.58c-.52 0-1 .276-1.26.728l-.79 1.37a1.45 1.45 0 0 0 0 1.452m15.888 13.367 2.951-5.115c.217.125.469.196.728.196h1.582c.52 0 1-.275 1.26-.728l.79-1.37a1.45 1.45 0 0 0 0-1.451l-2.42-4.191a1.46 1.46 0 0 0-1.259-.728h-1.582c-.52 0-1 .276-1.259.728l-5.678 9.838a1.45 1.45 0 0 0 0 1.452l.79 1.37c.26.448.74.727 1.26.727h1.582c.52 0 1-.275 1.26-.728z" },
    DeepSeek: { label: "DeepSeek", paint: "#3457d5", lit: "#5f82ff", ink: "#201912aa", glow: "#eef4ff", size: "0 0 24 24", line: "M23.748 4.482c-.254-.124-.364.113-.512.234-.051.039-.094.09-.137.136-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.156-.708-.311-.955-.65-.172-.241-.219-.51-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.093.172.187.129.323-.082.28-.18.552-.266.833-.055.179-.137.217-.329.14a5.526 5.526 0 01-1.736-1.18c-.857-.828-1.631-1.742-2.597-2.458a11.365 11.365 0 00-.689-.471c-.985-.957.13-1.743.388-1.836.27-.098.093-.432-.779-.428-.872.004-1.67.295-2.687.684a3.055 3.055 0 01-.465.137 9.597 9.597 0 00-2.883-.102c-1.885.21-3.39 1.102-4.497 2.623C.082 8.606-.231 10.684.152 12.85c.403 2.284 1.569 4.175 3.36 5.653 1.858 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.133-.284 4.994-1.86.47.234.962.327 1.78.397.63.059 1.236-.03 1.705-.128.735-.156.684-.837.419-.961-2.155-1.004-1.682-.595-2.113-.926 1.096-1.296 2.746-2.642 3.392-7.003.05-.347.007-.565 0-.845-.004-.17.035-.237.23-.256a4.173 4.173 0 001.545-.475c1.396-.763 1.96-2.015 2.093-3.517.02-.23-.004-.467-.247-.588zM11.581 18c-2.089-1.642-3.102-2.183-3.52-2.16-.392.024-.321.471-.235.763.09.288.207.486.371.739.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.167-1.361-.802-2.5-1.86-3.301-3.307-.774-1.393-1.224-2.887-1.298-4.482-.02-.386.093-.522.477-.592a4.696 4.696 0 011.529-.039c2.132.312 3.946 1.265 5.468 2.774.868.86 1.525 1.887 2.202 2.891.72 1.066 1.494 2.082 2.48 2.914.348.292.625.514.891.677-.802.09-2.14.11-3.054-.614zm1-6.44a.306.306 0 01.415-.287.302.302 0 01.2.288.306.306 0 01-.31.307.303.303 0 01-.304-.308zm3.11 1.596c-.2.081-.399.151-.59.16a1.245 1.245 0 01-.798-.254c-.274-.23-.47-.358-.552-.758a1.73 1.73 0 01.016-.588c.07-.327-.008-.537-.239-.727-.187-.156-.426-.199-.688-.199a.559.559 0 01-.254-.078c-.11-.054-.2-.19-.114-.358.028-.054.16-.186.192-.21.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.391.451.462.576.685.914.176.265.336.537.445.848.067.195-.019.354-.25.452z" },
    Copilot: { label: "Copilot", paint: "#17181b", lit: "#30343c", ink: "#fff", glow: "#fff", size: "0 0 24 24", line: "M19.245 5.364c1.322 1.36 1.877 3.216 2.11 5.817.622 0 1.2.135 1.592.654l.73.964c.21.278.323.61.323.955v2.62c0 .339-.173.669-.453.868C20.239 19.602 16.157 21.5 12 21.5c-4.6 0-9.205-2.583-11.547-4.258-.28-.2-.452-.53-.453-.868v-2.62c0-.345.113-.679.321-.956l.73-.963c.392-.517.974-.654 1.593-.654l.029-.297c.25-2.446.81-4.213 2.082-5.52 2.461-2.54 5.71-2.851 7.146-2.864h.198c1.436.013 4.685.323 7.146 2.864zm-7.244 4.328c-.284 0-.613.016-.962.05-.123.447-.305.85-.57 1.108-1.05 1.023-2.316 1.18-2.994 1.18-.638 0-1.306-.13-1.851-.464-.516.165-1.012.403-1.044.996a65.882 65.882 0 00-.063 2.884l-.002.48c-.002.563-.005 1.126-.013 1.69.002.326.204.63.51.765 2.482 1.102 4.83 1.657 6.99 1.657 2.156 0 4.504-.555 6.985-1.657a.854.854 0 00.51-.766c.03-1.682.006-3.372-.076-5.053-.031-.596-.528-.83-1.046-.996-.546.333-1.212.464-1.85.464-.677 0-1.942-.157-2.993-1.18-.266-.258-.447-.661-.57-1.108-.32-.032-.64-.049-.96-.05zm-2.525 4.013c.539 0 .976.426.976.95v1.753c0 .525-.437.95-.976.95a.964.964 0 01-.976-.95v-1.752c0-.525.437-.951.976-.951zm5 0c.539 0 .976.426.976.95v1.753c0 .525-.437.95-.976.95a.964.964 0 01-.976-.95v-1.752c0-.525.437-.951.976-.951zM7.635 5.087c-1.05.102-1.935.438-2.385.906-.975 1.037-.765 3.668-.21 4.224.405.394 1.17.657 1.995.657h.09c.649-.013 1.785-.176 2.73-1.11.435-.41.705-1.433.675-2.47-.03-.834-.27-1.52-.63-1.813-.39-.336-1.275-.482-2.265-.394zm6.465.394c-.36.292-.6.98-.63 1.813-.03 1.037.24 2.06.675 2.47.968.957 2.136 1.104 2.776 1.11h.044c.825 0 1.59-.263 1.995-.657.555-.556.765-3.187-.21-4.224-.45-.468-1.335-.804-2.385-.906-.99-.088-1.875.058-2.265.394zM12 7.615c-.24 0-.525.015-.84.044.03.16.045.336.06.526l-.001.159a2.94 2.94 0 01-.014.25c.225-.022.425-.027.612-.028h.366c.187 0 .387.006.612.028-.015-.146-.015-.277-.015-.409.015-.19.03-.365.06-.526a9.29 9.29 0 00-.84-.044z" },
  };
  const SPLICE = "Splice";  // a mix of the others, with an eye that lights

  const INSIDE = `<div class="well">
    <div class="shaft">
      <div class="rail left"></div><div class="rail right"></div>
      <div class="carrier">
        <div class="runner left"></div><div class="runner right"></div>
        <div class="crossbar"><i></i><i></i></div>
        <div class="deck home">
          <div class="receivers"></div><canvas class="shade" aria-hidden="true"></canvas>
          <div class="quick" role="radiogroup" aria-label="Droids at hand"></div>
          <div class="socket">
            <div class="bearing"></div><canvas class="disc-shadow" aria-hidden="true"></canvas>
            <div class="piston left"></div><div class="piston right"></div>
            <div class="yoke">
              <div class="axle"></div>
              <div class="coin"><div class="side front"><img alt=""></div><div class="side back"><img alt=""></div></div>
            </div>
          </div>
        </div>
        <div class="deck all" hidden>
          <div class="receivers"></div><canvas class="shade" aria-hidden="true"></canvas>
          <div class="rack" role="radiogroup" aria-label="Droid Bay"></div>
        </div>
      </div>
    </div>
    <div class="bezel"></div>
    <div class="bolts"><i><b></b></i><i><b></b></i></div>
    <button type="button" class="press" hidden></button>
    <div class="latch-place"><button type="button" class="latch"><span></span></button></div>
    <div class="ring" hidden></div>
  </div>
  <p class="unseen" role="status"></p>`;

  const PITCH = 52.4;    // how far apart the two plates are, as a percentage of the hold's height
  // How the bay's keys are laid out: how wide a key's place is, as a percentage of the rack, and
  // its cap, as a percentage of that. `apart` is the same place's width in droidmachine.js's units.
  const PAIRS = { columns: 2, cell: 34, cap: 55, apart: 140 }, THREES = { columns: 3, cell: 29, cap: 62, apart: 117 };
  const FOURS = { columns: 4, cell: 23, cap: 68, apart: 93 };
  const layoutFor = (count) => count > 6 ? FOURS : count > 4 ? THREES : PAIRS;
  const FLIP_MS = 960, SLIDE_MS = 1110, UNBOLT_MS = 155, BOLT_MS = 108;
  const EYE_REST = 0.43;
  // Splice's eye flickers as it comes on: [milliseconds, how bright].
  const EYE = [[0, 0], [55, 0], [112, 0.88], [172, 0.14], [223, 0.34], [266, 0.2], [350, 1], [465, 0.51], [558, 0.65], [810, EYE_REST]];
  const REEDS = 80;      // the ridges around the medallion's edge
  const calm = matchMedia("(prefers-reduced-motion: reduce)");
  const { poseOf } = DroidMachine;

  function emblem({ size, line }) {
    const SVG = "http://www.w3.org/2000/svg";
    const picture = document.createElementNS(SVG, "svg"), path = document.createElementNS(SVG, "path");
    picture.setAttribute("viewBox", size);
    picture.setAttribute("aria-hidden", "true");
    path.setAttribute("d", line);
    path.setAttribute("fill-rule", "evenodd");
    picture.append(path);
    return picture;
  }

  // Where each key goes: its row, how far that row is moved aside to be in the middle, and how
  // far the key is from the middle. Both are in places, so 1 is a whole key along.
  function spotsOf(count, columns) {
    return Array.from({ length: count }, (_, at) => {
      const row = Math.floor(at / columns), aside = Math.max(0, (row + 1) * columns - count) / 2;
      return { row, aside, across: at % columns + aside - (columns - 1) / 2 };
    });
  }

  // Which key an arrow goes to. Left and Right take them in turn. Up and Down go to the key
  // nearest below or above. All of them go round at the end.
  function arrowFrom(spots, from, arrow) {
    const along = { ArrowRight: 1, ArrowLeft: -1 }[arrow];
    if (along) return (from + along + spots.length) % spots.length;
    const rows = spots.at(-1).row + 1, row = (spots[from].row + (arrow === "ArrowDown" ? 1 : -1) + rows) % rows;
    if (row === spots[from].row) return from;
    const away = (at) => spots[at].row === row ? Math.abs(spots[at].across - spots[from].across) : Infinity;
    return spots.reduce((best, _, at) => away(at) < away(best) ? at : best, 0);
  }

  // Draws a hold in `place`. Make one and keep it: `load` gives it other droids, so a page
  // that is built again doesn't use up another 3D canvas. What comes back is used the way a
  // box is, and `held` says why a run can't start with what is showing.
  // `changed` is told what is showing. `play` makes a sound, and `quiet` stops them.
  // `hologram` is droidhologram.js's, which says more about the droid you point at.
  // `pressed` is called when the medallion is, while `pressable` is on. `details` gives what
  // the hologram says of a droid, and `retell` is for when that has changed.
  function on(place, { changed, play, quiet, hologram, pressed, details }) {
    place.innerHTML = INSIDE;
    const part = (name) => place.querySelector(name);
    const well = part(".well"), carrier = part(".carrier"), crossbar = part(".crossbar");
    const home = part(".home"), bay = part(".all"), quick = part(".quick"), rack = part(".rack");
    const socket = part(".socket"), yoke = part(".yoke"), coin = part(".coin");
    const sides = [...place.querySelectorAll(".side")], bolts = [...place.querySelectorAll(".bolts b")];
    const latch = part(".latch"), ring = part(".ring"), said = part("[role=status]"), face = part(".press");
    const reeds = Array.from({ length: REEDS }, (_, at) => {
      const reed = document.createElement("i");
      reed.className = "reed";
      reed.style.transform = `rotateZ(${at * 360 / REEDS}deg) translateY(-23.4cqw) rotateX(90deg)`;
      return reed;
    });
    coin.append(...reeds);
    bay.style.transform = `translateY(-${PITCH}%)`;

    let known = new Map();  // value -> its choice
    let layout = PAIRS, baySpots = [];  // how the bay's keys are laid out, and where each one is
    let problems = {};      // value -> what stops that one from being used, and what to do
    let shown = null;       // the picked one, whose medallion is out
    let near = [];          // the two with a key beside the medallion
    let faces = [null, null];  // whose picture is on each side of the medallion
    let open = false;       // the bay is out, or on its way
    let locked = false;
    let pressable = false;  // the medallion opens something
    let busy = false, turning = false;
    let move = 0;           // tells one movement from the next
    const motions = new Set();
    let optic = 0, eyeFrame = 0;
    let machine = null;

    // -- what is picked --------------------------------------------------- //

    const pair = (wanted) => [...new Set([...wanted, ...known.keys()])].filter((value) => known.has(value)).slice(0, 2);

    // Not while it is locked: a run that has its droid doesn't wait for this.
    const problemOf = (value) => locked ? "" : problems[value] ?? "";
    const held = () => problemOf(shown);
    const told = () => [...known.values()].map((choice) => (
      { ...choice, details: details(choice, locked || !pressable), problem: problemOf(choice.value) }));

    function show(next) {
      if (known.has(next) && !near.includes(next)) near = pair([next, shown, ...near]);
      shown = next;
      showKeys();
      if (!turning) seat();
      showFace();
      changed(known.get(next));
    }

    function key(value) {
      const { name } = known.get(value), droid = DROIDS[value];
      const button = document.createElement("button");
      button.type = "button";
      button.className = "switch";
      button.dataset.value = value;
      button.disabled = locked;
      button.setAttribute("aria-describedby", `droid-details-${value}`);  // the hologram's words
      button.setAttribute("role", "radio");
      button.setAttribute("aria-label", `${droid.label}, ${name}`);
      for (const colour of ["paint", "lit", "ink", "glow"]) button.style.setProperty(`--${colour}`, droid[colour]);
      const cap = document.createElement("span"), plastic = document.createElement("span"), legend = document.createElement("span");
      cap.className = "key";
      plastic.className = "plastic";
      legend.className = "legend";
      legend.textContent = droid.label;
      plastic.append(emblem(droid));
      cap.append(plastic);
      button.append(cap, legend);
      return button;
    }

    function showKeys() {
      if (near.join() !== [...quick.children].map((button) => button.dataset.value).join()) quick.replaceChildren(...near.map(key));
      for (const group of [quick, rack]) {
        const all = [...group.children], at = all.findIndex((button) => button.dataset.value === shown);
        all.forEach((button, number) => {
          button.setAttribute("aria-checked", String(number === at));
          button.tabIndex = number === Math.max(at, 0) ? 0 : -1;
        });
      }
    }

    function showFaces() {
      sides.forEach((side, at) => {
        const value = faces[at], image = side.firstElementChild;
        image.hidden = !value;
        if (value) image.src = `parts/droid-${value}.webp`;
        image.alt = known.get(value)?.name ?? "";
        side.setAttribute("aria-hidden", String(value !== shown));
        side.classList.toggle("splice", value === SPLICE);
      });
    }

    // With nothing picked the medallion is blank.
    function seat() {
      faces = known.has(shown) ? [...near] : [null, null];
      showFaces();
      coin.style.transform = near.indexOf(shown) === 1 ? "rotateX(180deg)" : "rotateX(0deg)";
    }

    function tell() {
      said.textContent = [`${DROIDS[shown].label} picked`, held()].filter(Boolean).join(". ");
    }

    function showLatch() {
      // Its picture says "Droid Bay", so only these two states need words on it.
      const [words, name] = locked ? ["Locked", "Locked: Droid Bay"] : open ? ["Back", "Back from the Droid Bay"] : ["", "Open the Droid Bay"];
      latch.setAttribute("aria-label", name);
      latch.firstElementChild.textContent = words;
      latch.classList.toggle("worded", words !== "");
    }

    // The button over the medallion. It stays while the medallion turns, so the keyboard's
    // place isn't lost, and `busy` holds its press back.
    function showFace() {
      // With nothing to press it for, as in a run, it still shows who the droid has for each role.
      face.hidden = open || !(pressable || problemOf(shown) || known.get(shown)?.details);
      if (face.hidden || locked || !pressable) push(0);
      face.dataset.value = shown ?? "";  // whose hologram shows when it's pointed at
      face.setAttribute("aria-label", `${known.get(shown)?.name ?? ""}${pressable ? " models" : ""}`);
      face.setAttribute("aria-disabled", String(!pressable));
      face.setAttribute("aria-describedby", `droid-details-${shown}`);
    }

    // Pointed at, the medallion comes out a little on its pistons, and pressing it pushes it
    // back in. Each movement is [milliseconds, how much of the way]. Coming out keeps time with
    // its sound: it takes up the slack, a catch lets go at 72, and it meets its stop at 180.
    const RAISED = 5;  // hundredths of the hold's width. Turning over takes it out 25
    const LIFT = [[0, 0], [62, 0.08], [72, 0.14], [125, 0.82], [180, 1.07], [235, 0.97], [300, 1]];
    const DROP = [[0, 0], [70, 0.6], [130, 1]];
    let out = 0, goal = 0, pushing = 0;
    function push(to) {
      if (to === goal) return;
      const from = out, rising = to > from, steps = rising ? LIFT : DROP;
      goal = to;
      cancelAnimationFrame(pushing);
      const late = rising ? play("lift") : 0;  // until it is heard
      const began = performance.now() + late;
      const put = (share) => {
        out = from + (to - from) * share;
        yoke.style.transform = `translateZ(${out}cqw)`;
        if (!busy) light();
      };
      if (calm.matches) {
        put(1);
        return;
      }
      pushing = requestAnimationFrame(function follow(now) {
        const gone = Math.max(0, now - began), next = steps.findIndex(([ms]) => ms > gone);
        if (next < 0) { put(1); return; }
        const [before, low] = steps[next - 1], [after, high] = steps[next];
        put(low + (high - low) * (gone - before) / (after - before));
        pushing = requestAnimationFrame(follow);
      });
    }

    function eye(lit) {
      cancelAnimationFrame(eyeFrame);
      const enabled = lit && shown === SPLICE;
      function set(level) {
        if (optic === level) return;
        optic = level;
        coin.style.setProperty("--optic", level);
        machine?.draw();
      }
      set(enabled && calm.matches ? EYE_REST : 0);
      if (!enabled || calm.matches) return;
      const began = performance.now();
      eyeFrame = requestAnimationFrame(function flicker(now) {
        const gone = Math.max(0, now - began), next = EYE.findIndex(([ms]) => ms > gone);
        if (next < 0) { set(EYE_REST); return; }
        const [before, low] = EYE[next - 1], [after, high] = EYE[next];
        set(low + (high - low) * (gone - before) / (after - before));
        eyeFrame = requestAnimationFrame(flicker);
      });
    }

    // -- movement --------------------------------------------------------- //

    function animate(node, frames, duration, easing = "linear") {
      const motion = node.animate(frames, { duration, easing, fill: "both" });
      motions.add(motion);
      return motion;
    }

    // Starts a movement and draws it until it ends. While one is going, presses do nothing.
    function begin() {
      busy = hologram.moving = true;
      eye(false);
      requestAnimationFrame(function follow() {
        if (!busy) return;
        light();
        requestAnimationFrame(follow);
      });
      return ++move;
    }

    // Waits for it, and says whether `mine` is still the movement going on.
    async function ends(mine, ...all) {
      try { await Promise.all(all.map((motion) => motion.finished)); } catch { return false; }
      return mine === move;
    }

    // Everything at rest where it was going.
    function arrive() {
      move++;
      busy = turning = hologram.moving = false;
      well.classList.remove("moving");
      carrier.style.transform = carried(open ? PITCH : 0);
      home.hidden = open;
      bay.hidden = !open;
      home.inert = bay.inert = false;
      if (socket.parentElement !== home) home.append(socket);
      seat();
      for (const motion of motions) motion.cancel();
      motions.clear();
      showLatch();
      showFace();
      eye(!open);
      light();
    }

    // It has arrived by itself, perhaps under the pointer, which it takes no notice of on the way.
    function arriveUnderPointer() {
      arrive();
      if (!locked && pressable && !face.hidden && face.matches(":hover, :focus-visible")) push(RAISED);
    }

    function cutShort() {
      if (!busy) return;
      quiet();
      arrive();
    }

    // The medallion comes out of the plate, turns over, and goes back in.
    async function flip(next) {
      if (calm.matches) {
        play("click");
        show(next);
        tell();
        eye(true);
        light();
        return;
      }
      const mine = begin();
      const back = near.indexOf(next) === 0;
      if (!known.has(shown)) {
        faces = near.map((value) => value === next ? value : null);
        coin.style.transform = back ? "rotateX(180deg)" : "rotateX(0deg)";
      }
      turning = true;
      const raised = out;  // it may be out a little already
      push(0);
      play("coin");
      well.append(socket);  // out of the plate's opening, which would cut it off
      const ease = "cubic-bezier(.35,0,.35,1)";
      const lift = animate(yoke, [[0, raised], [0.26, 25], [0.72, 25], [0.91, 0], [0.95, -0.6], [1, 0]].map(([offset, out]) => (
        { offset, transform: `translateZ(${out}cqw)`, easing: ease })), FLIP_MS);
      for (const piston of socket.querySelectorAll(".piston")) {
        const lean = piston.classList.contains("left") ? 32 : -32;
        animate(piston, [[0, 0.15], [0.26, 0.94], [0.72, 0.94], [0.91, 0.15], [1, 0.15]].map(([offset, long]) => (
          { offset, transform: `rotate(${lean}deg) scaleX(${long})`, easing: ease })), FLIP_MS);
      }
      animate(coin, [[0, 0], [0.24, 0], [0.76, 180], [1, 180]].map(([offset, angle]) => (
        { offset, transform: `rotateX(${back ? 180 - angle : angle}deg)`, easing: "cubic-bezier(.44,0,.56,1)" })), FLIP_MS);
      show(next);
      showFaces();
      tell();
      if (await ends(mine, lift)) arriveUnderPointer();
    }

    function carried(y, z = 0, tilt = 0) {
      return `translateZ(${z}cqw) rotateX(${tilt}deg) translateY(${y}%)`;
    }

    function slideBolts(release) {
      const far = well.clientWidth * 24.5 / 450;
      const steps = release ? [0, 0.06, 0.96, 1] : [1, 0.95, 0.43, 0];
      return bolts.map((bolt) => animate(bolt, steps.map((share) => ({ transform: `translateX(${-far * share}px)` })),
        release ? UNBOLT_MS : BOLT_MS, release ? "cubic-bezier(.42,.04,.33,1)" : "cubic-bezier(.6,0,.4,1)"));
    }

    // Brings out the bay, or puts it away. Both plates hang from one carrier.
    async function swap(toBay) {
      const mine = begin();
      const [leaving, coming] = toBay ? [home, bay] : [bay, home];
      open = toBay;
      showKeys();  // so Tab goes to the picked one again
      showFace();
      // The key you pressed is about to go, so the latch looks after the keyboard's place.
      if (leaving.contains(document.activeElement)) latch.focus({ preventScroll: true });
      leaving.inert = coming.inert = true;
      coming.hidden = false;
      if (!calm.matches) {
        well.classList.add("moving");
        if (!await ends(mine, ...slideBolts(true))) return;
        play("servo");
        const from = toBay ? 0 : PITCH, to = toBay ? PITCH : 0, way = toBay ? 1 : -1;
        // It starts under a load, runs a little past the end, and springs back.
        const travel = animate(carrier, [
          [0, from, 0, 0, "linear"],
          [0.045, from, 0, 0, "cubic-bezier(.38,0,.73,.5)"],
          [0.14, from, -11, -14, "cubic-bezier(.24,.31,.44,1)"],
          [0.265, from, -29, 1, "cubic-bezier(.42,0,.52,1)"],
          [0.64, to + way * 1.17, -29, -way * 3, "ease-out"],
          [0.705, to - way * 0.24, -29, way * 1.7, "ease-in"],
          [0.79, to, -18, -12, "cubic-bezier(.24,.22,.6,1)"],
          [0.875, to, 0.6, -2.65, "ease-out"],
          [0.927, to, -1.15, 1.33, "ease-in-out"],
          [0.967, to, 0.13, -0.42, "ease-in-out"],
          [1, to, 0, 0, "linear"],
        ].map(([offset, y, z, tilt, easing]) => ({ offset, transform: carried(y, z, tilt), easing })), SLIDE_MS);
        if (!await ends(mine, travel)) return;
        if (!await ends(mine, ...slideBolts(false))) return;
        play("clamp");
      }
      arriveUnderPointer();
      // Only if you haven't gone somewhere else meanwhile
      if (toBay && document.activeElement === latch) rack.querySelector('[tabindex="0"]').focus({ preventScroll: true });
    }

    // -- presses ---------------------------------------------------------- //

    quick.addEventListener("click", (event) => {
      const button = event.target.closest(".switch");
      if (!button || busy || locked) return;
      if (button.dataset.value === shown) play("click");
      else flip(button.dataset.value);
    });
    rack.addEventListener("click", (event) => {
      const button = event.target.closest(".switch");
      if (!button || busy || locked) return;
      play("click");
      show(button.dataset.value);
      tell();
      swap(false);
    });
    latch.addEventListener("click", () => {
      if (busy || locked) return;
      play("click");
      swap(!open);
    });
    face.addEventListener("click", () => {
      if (busy || locked || !pressable) return;
      play("click");
      push(0);
      pressed();
    });
    for (const [heard, to] of [["pointerenter", RAISED], ["pointerleave", 0], ["pointerdown", 0], ["blur", 0]]) {
      face.addEventListener(heard, () => { if (!busy && !locked && pressable) push(to); });
    }
    face.addEventListener("focus", () => { if (!busy && !locked && pressable && face.matches(":focus-visible")) push(RAISED); });
    // Beside the medallion the arrow keys pick, as they do for any radio button. In the bay
    // they only move, because picking puts the bay away.
    place.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && open && !busy && !locked) {
        swap(false);
        return;
      }
      const group = event.target.closest(".quick, .rack");
      if (!group || !/^Arrow(Left|Right|Up|Down)$/.test(event.key)) return;
      event.preventDefault();
      if (busy || locked) return;
      const all = [...group.children], spots = group === rack ? baySpots : spotsOf(all.length, 1);
      const next = all[arrowFrom(spots, all.indexOf(event.target), event.key)];
      if (group === quick && next.dataset.value !== shown) flip(next.dataset.value);
      for (const button of all) button.tabIndex = button === next ? 0 : -1;
      next.focus();
    });
    // A key goes down as you hold it.
    for (const pressed of ["pointerdown", "pointerup", "pointercancel", "keydown", "keyup"]) {
      well.addEventListener(pressed, () => { if (!busy) requestAnimationFrame(() => machine?.draw()); });
    }
    // The 3D covers the keys, so what the keyboard is on is outlined over it. In percentages,
    // because the page is zoomed.
    well.addEventListener("focusin", ({ target }) => {
      ring.hidden = !target.matches(".switch:focus-visible");
      if (ring.hidden) return;
      const at = target.getBoundingClientRect(), all = well.getBoundingClientRect();
      ring.style.left = `${(at.left - all.left) / all.width * 100}%`;
      ring.style.top = `${(at.top - all.top) / all.height * 100}%`;
      ring.style.width = `${at.width / all.width * 100}%`;
      ring.style.height = `${at.height / all.height * 100}%`;
    });
    well.addEventListener("focusout", () => { ring.hidden = true; });

    // -- light, where there is no 3D --------------------------------------- //

    // Everything here is in the hold's own CSS pixels, with z towards you. The lamp is put
    // in the carrier's place, and the edges it shines past are drawn where their shadows fall.
    function thrown(lamp, x, y, z) {
      const far = lamp.z / (lamp.z - z);
      return [lamp.x + (x - lamp.x) * far, lamp.y + (y - lamp.y) * far];
    }

    function penFor(canvas, wide, tall) {
      const scale = Math.min(1.5, devicePixelRatio), w = Math.round(wide * scale), h = Math.round(tall * scale);
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      const pen = canvas.getContext("2d");
      pen.setTransform(scale, 0, 0, scale, 0, 0);
      pen.clearRect(0, 0, wide, tall);
      return pen;
    }

    function outline(pen, [first, ...rest]) {
      pen.moveTo(...first);
      for (const point of rest) pen.lineTo(...point);
      pen.closePath();
    }

    function unit(x, y, z) {
      const length = Math.hypot(x, y, z);
      return [x / length, y / length, z / length];
    }

    function lightMedallion(lamp, wide, tall) {
      const turn = poseOf(coin), out = poseOf(yoke).m43;
      const radius = socket.offsetWidth * 0.488, deep = wide * 0.018;
      const x = socket.offsetLeft + socket.offsetWidth / 2, y = socket.offsetTop + socket.offsetHeight / 2;
      const local = turn.inverse().transformPoint(new DOMPoint(lamp.x - x, lamp.y - y, lamp.z - out));
      const [lx, ly, lz] = unit(local.x, local.y, local.z);
      const [hx, hy, hz] = unit(lx, ly + turn.m23, lz + turn.m33);
      const front = turn.m33 >= 0, facing = front ? 1 : -1;
      const shine = Math.max(0, facing * hz) ** 36;
      const side = sides[front ? 0 : 1];
      side.firstElementChild.style.filter = `contrast(1.1) brightness(${0.51 + 0.57 * Math.max(0, facing * lz) + 0.21 * shine})`;
      side.style.setProperty("--shine-x", `${50 + hx * 180}%`);
      side.style.setProperty("--shine-y", `${50 + hy * facing * 180}%`);
      side.style.setProperty("--shine", 0.34 * shine);
      const rims = [[], []];
      reeds.forEach((reed, at) => {
        const angle = at * 2 * Math.PI / REEDS, nx = Math.sin(angle), ny = -Math.cos(angle);
        const glint = Math.max(0, nx * hx + ny * hy) ** 40;
        reed.style.filter = `brightness(${0.53 + 0.78 * Math.max(0, nx * lx + ny * ly) + 1.7 * glint})`;
        rims.forEach((rim, end) => {
          const point = turn.transformPoint(new DOMPoint(nx * radius, ny * radius, end ? deep : -deep));
          rim.push(thrown(lamp, x + point.x, y + point.y, Math.max(0, out + point.z)));
        });
      });
      const shadow = part(".disc-shadow");
      shadow.style.left = `${-socket.offsetLeft}px`;
      shadow.style.top = `${-socket.offsetTop}px`;
      shadow.style.width = `${wide}px`;
      shadow.style.height = `${tall}px`;
      const pen = penFor(shadow, wide, tall);
      pen.beginPath();
      for (const rim of rims) outline(pen, rim);
      reeds.forEach((_, at) => {
        const next = (at + 1) % REEDS;
        outline(pen, [rims[0][at], rims[0][next], rims[1][next], rims[1][at]]);
      });
      pen.fillStyle = "rgba(3, 5, 8, .58)";
      pen.fill();
      shadow.style.filter = `blur(${wide * 0.003 + out * 0.046}px)`;
    }

    function light() {
      if (machine?.ready) {
        machine.draw();
        return;
      }
      const wide = well.clientWidth, tall = well.clientHeight;
      if (!wide) return;
      const middle = tall * 0.329;
      const pose = new DOMMatrix().translate(0, middle).multiply(poseOf(carrier)).translate(0, -middle).inverse();
      const lamp = pose.transformPoint(new DOMPoint(wide * 0.12, -wide * 0.23, wide * 1.48));
      const opening = [[0.045, 0.093], [0.955, 0.093], [0.955, 0.565], [0.045, 0.565]].map(([x, y]) => {
        const corner = pose.transformPoint(new DOMPoint(x * wide, y * tall, wide * 0.009));
        return thrown(lamp, corner.x, corner.y, corner.z);
      });
      for (const deck of [home, bay]) {
        if (deck.hidden) continue;
        const down = deck === bay ? -PITCH * tall / 100 : 0;
        const pen = penFor(deck.querySelector(".shade"), wide, tall);
        pen.translate(0, -down);
        pen.beginPath();
        pen.rect(0, down, wide, tall);
        outline(pen, opening);
        pen.fillStyle = "rgba(1, 4, 9, .61)";
        pen.fill("evenodd");
        for (const cap of deck.querySelectorAll(".key")) {
          let x = cap.offsetWidth / 2, y = cap.offsetHeight / 2 + down;
          for (let node = cap; node && node !== deck; node = node.offsetParent) {
            x += node.offsetLeft;
            y += node.offsetTop;
          }
          const [sx, sy] = thrown(lamp, x, y, wide * 0.034);
          cap.style.boxShadow = `0 0 0 .35cqw #151312, ${sx - x}px ${sy - y}px .85cqw #000b, inset 0 .25cqw .3cqw #fff9, inset 0 -.5cqw .45cqw #241b14`;
        }
        if (deck === home) lightMedallion(lamp, wide, tall);
      }
      const [, , straight] = unit(lamp.x - wide / 2, lamp.y - tall * 0.067, lamp.z);
      crossbar.style.filter = `brightness(${0.53 + straight * 0.65})`;
    }

    // -- from the page ---------------------------------------------------- //

    function lock(state) {
      if (locked === state) return;
      locked = state;
      place.classList.toggle("locked", locked);
      for (const button of place.querySelectorAll("button")) button.disabled = locked;
      if (locked && open) {
        quiet();
        open = false;
        arrive();
      }
      hologram.say(told());
      showLatch();
      showFace();
      if (!busy) light();
    }

    machine = DroidMachine.on(well, DROIDS, () => ({
      shown, faces, optic, carrier, coin, yoke, bolt: bolts[0], pitch: PITCH, spots: baySpots, apart: layout.apart,
      near: home.hidden ? null : [...quick.children], all: bay.hidden ? null : [...rack.children],
    }), () => {
      well.classList.toggle("machined", Boolean(machine?.ready));
      light();
    });
    const sized = new ResizeObserver(() => { if (!busy) light(); });
    try {
      sized.observe(well, { box: "device-pixel-content-box" });  // the page's zoom counts too
    } catch {
      sized.observe(well);
    }
    calm.addEventListener("change", () => { if (calm.matches) { cutShort(); eye(!open); } });

    return {
      // Other droids, or another one picked, from the server. Nothing moves or makes a sound.
      load({ choices, value }) {
        cutShort();
        open = false;
        known = new Map(choices.map((choice) => [choice.value, choice]));
        problems = {};  // they were another runbook's
        near = pair(near);
        hologram.load(told());
        const keys = [...known.keys()].map(key);
        layout = layoutFor(keys.length);
        baySpots = spotsOf(keys.length, layout.columns);
        rack.style.setProperty("--columns", layout.columns);
        rack.style.setProperty("--cell", `${layout.cell}%`);
        rack.style.setProperty("--cap", `${layout.cap}%`);
        keys.forEach((button, at) => button.style.setProperty("--aside", baySpots[at].aside));
        rack.replaceChildren(...keys);
        quick.replaceChildren();
        said.textContent = "";
        lock(false);
        show(value);
        arrive();
      },
      get value() { return shown; },
      set value(next) {
        if (next === shown) return;
        cutShort();
        said.textContent = "";
        show(next);
        arrive();
      },
      get held() { return held(); },
      // From the runbook's own checks. The keys still work, so you can read why.
      set problems(next) {
        if (JSON.stringify(next) === JSON.stringify(problems)) return;
        const before = held();
        problems = next;
        hologram.say(told());
        showFace();
        if (held() !== before) tell();
      },
      set disabled(state) { lock(Boolean(state)); },
      retell() { hologram.say(told()); },
      light(dialog) { hologram.light(dialog); },
      set pressable(state) {
        pressable = state;
        showFace();
      },
    };
  }

  return { on };
})();
