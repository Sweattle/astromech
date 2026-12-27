// The Droid hold: two keys and the picked droid's medallion on a plate, and behind it the
// Droid Bay, a plate with a key for every droid. page.js says which AIs there are, and is
// told what is picked. The HTML here does the work. droidmachine.js draws it in 3D, and
// where it can't, this is drawn with CSS.
"use strict";

const DroidHold = (() => {
  // Each one's name on its key, the key's colours unlit and lit, and its emblem: its colours
  // unlit and lit, the picture's size, and the picture. The medallion is parts/droid-<value>.webp.
  const DROIDS = {
    ClaudeCode: { label: "Claude", paint: "#ee825b", lit: "#df947e", ink: "#201912aa", glow: "#fff5e7", size: "0 0 22 14", line: "M4 0h14v2h1v4h3v2h-3v3h-1v3h-2v-3h-1v3h-2v-3H9v3H7v-3H6v3H4v-3H3V8H0V6h3V2h1zM6 3v3h2V3zm8 0v3h2V3z" },
    Codex: { label: "Codex", paint: "#fff", lit: "#edffff", ink: "#201912aa", glow: "#131416", size: "0 0 26 16", line: "M3 .4l9.6 7L3 14.4V10.300l4-2.900-4-2.900zM13 12h10v3H13z" },
    Grok: { label: "Grok", paint: "#949ba4", lit: "#ffbd59", ink: "#151719", glow: "#292d33", size: "0 0 22 14", line: "M6 0h10l6 10v4H0v-4zM8 4a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM14 5v3h3V5z" },
    Gemini: { label: "Gemini", paint: "#4686ec", lit: "#4686ec", ink: "#201912aa", glow: "#fffafa", size: "-4 0 28 20", line: "M10 0c1 6 4 9 10 10-6 1-9 4-10 10C9 14 6 11 0 10 6 9 9 6 10 0z" },
    Splice: { label: "Splice", paint: "#ab2928", lit: "#ab2928", ink: "#201912aa", glow: "#ffe4bc", size: "0 0 24 24", line: "M1 4H7V5H8L17 16H23V21H17V19H16L7 8H1ZM1 16H7L9 13L11 16L8 20H1ZM13 9L17 4H23V9H18L15 12Z" },
  };
  // Splice isn't an AI, and the server doesn't know it. It will be how you set the vendor,
  // model and effort of each step, and those settings will open from here. Until then it is
  // only to look at: while it shows, the hold has no value and a run can't start.
  const SPLICE = { value: "Splice", name: "5P-LC", description: "Splice isn't available yet. Pick another droid to run.",
    details: { title: "Splice", maker: "Not available yet", rows: [], note: "It will set the vendor, model and effort of each step." } };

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
  const layoutFor = (count) => count > 4 ? THREES : PAIRS;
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

    let known = new Map();  // value -> its choice, with Splice last
    let layout = PAIRS, baySpots = [];  // how the bay's keys are laid out, and where each one is
    let problems = {};      // value -> what stops that one from being used, and what to do
    let picked = null;      // the AI that does the work
    let shown = null;       // whose medallion is out: the same, unless it is Splice's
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

    // Splice only gets a key here once you have looked at it.
    function pair(wanted) {
      const others = [...known.keys()].filter((value) => value !== SPLICE.value);
      return [...new Set([...wanted, ...others])].filter((value) => known.has(value)).slice(0, 2);
    }

    // Not while it is locked: a run that has its droid doesn't wait for this.
    const problemOf = (value) => locked ? "" : problems[value] ?? "";
    const held = () => shown === SPLICE.value ? SPLICE.description : problemOf(shown);
    const told = () => [...known.values()].map((choice) => (
      { ...choice, details: details(choice, locked), problem: problemOf(choice.value) }));

    function show(next) {
      if (known.has(next) && !near.includes(next)) near = pair([next, shown, ...near]);
      shown = next;
      if (next !== SPLICE.value) picked = next;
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
      button.setAttribute("aria-label", `${droid.label}, ${name}${value === SPLICE.value ? ", not available yet" : ""}`);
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
        side.classList.toggle("splice", value === SPLICE.value);
      });
    }

    // With nothing picked the medallion is blank.
    function seat() {
      faces = known.has(shown) ? [...near] : [null, null];
      showFaces();
      coin.style.transform = near.indexOf(shown) === 1 ? "rotateX(180deg)" : "rotateX(0deg)";
    }

    function tell() {
      said.textContent = shown === SPLICE.value ? SPLICE.description : [`${DROIDS[shown].label} picked`, held()].filter(Boolean).join(". ");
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
      face.hidden = open || !pressable;
      if (face.hidden || locked) push(0);
      face.dataset.value = shown ?? "";  // whose hologram shows when it's pointed at
      face.setAttribute("aria-label", `${known.get(shown)?.name ?? ""} models`);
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
      const enabled = lit && shown === SPLICE.value;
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
      play("coin");
      well.append(socket);  // out of the plate's opening, which would cut it off
      const ease = "cubic-bezier(.35,0,.35,1)";
      const lift = animate(yoke, [[0, 0], [0.26, 25], [0.72, 25], [0.91, 0], [0.95, -0.6], [1, 0]].map(([offset, out]) => (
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
      if (await ends(mine, lift)) arrive();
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
      arrive();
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
      if (busy || locked) return;
      play("click");
      push(0);
      pressed();
    });
    for (const [heard, to] of [["pointerenter", RAISED], ["pointerleave", 0], ["pointerdown", 0], ["blur", 0]]) {
      face.addEventListener(heard, () => { if (!locked) push(to); });
    }
    face.addEventListener("focus", () => { if (!locked && face.matches(":focus-visible")) push(RAISED); });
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
      if (locked && (open || shown !== picked)) {  // back to what the run has
        quiet();
        open = false;
        if (shown !== picked) show(picked);
        arrive();
      }
      hologram.say(told());
      showLatch();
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
        known = new Map([...choices, SPLICE].map((choice) => [choice.value, choice]));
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
      get value() { return shown === SPLICE.value ? null : picked; },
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
