// The Droid hold's hologram: point at a droid's key, and a small projector in the plate
// shows who that droid has for each role. droidhold.js gives it what to say: the server's
// words, with the models each role has now. The light is made the way hologram.js makes
// the library's.
"use strict";

const DroidHologram = (() => {
  const { sheet, asLight, noise, speckle, scanLines } = Hologram;
  const calm = matchMedia("(prefers-reduced-motion: reduce)");
  const some = (most) => Math.random() * most;

  const WIDE = 760, TALL = 580, FINE = 2;  // drawn at twice the size, so it stays smooth
  const FONT = 'Bahnschrift, "DIN Alternate", "Roboto Condensed", "Segoe UI", sans-serif';
  // Its outline, all the way round: a soft, rounded shape. The light goes to the same one.
  const ROUND = Array.from({ length: 72 }, (_, n) => {
    const angle = n / 72 * 2 * Math.PI, bend = (much) => Math.sign(much) * Math.abs(much) ** 0.5;
    return [0.5 + 0.455 * bend(Math.cos(angle)), 0.5 + 0.445 * bend(Math.sin(angle))];
  });
  // In the plate's own pixels, of which it is 274 across: the lens, how big the hologram is,
  // and how far it stands from the lens. It is clear of the keys, the medallion and the bay.
  const PLATE = 274, LENS = { x: 213.5, y: 20.5 }, SIZE = { wide: 440, tall: 336 };
  const AWAY = { x: 47, y: 4 }, UNDER_THE_KEYS = 196;
  const READABLE = 0.9, BIGGEST = 1.8;  // the words get no smaller than this, if there is room
  const SMALLEST = 0.65;                // and than this, sooner than cover the medallion
  const BEAM = 48;                      // how much of the beam shows before a dialog beside the lens
  const EDGE = 8;                       // what it leaves free at the window's edge

  // The lens. It turns in its socket to face the hologram, and --on (0 to 1) lights it.
  const PROJECTOR = `<svg viewBox="0 0 50 50">
    <defs>
      <linearGradient id="lens-metal" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#dfe3e7"/><stop offset=".45" stop-color="#8b9198"/><stop offset="1" stop-color="#3a3f45"/></linearGradient>
      <radialGradient id="lens-silver" cx=".36" cy=".28" r=".85"><stop stop-color="#f4f6f8"/><stop offset=".4" stop-color="#a9afb6"/><stop offset="1" stop-color="#3b4047"/></radialGradient>
      <linearGradient id="lens-inner" x1="1" y1="1" x2="0" y2="0"><stop stop-color="#8b8379"/><stop offset="1" stop-color="#26231f"/></linearGradient>
      <radialGradient id="lens-glass" cx=".38" cy=".32" r=".8"><stop stop-color="#3a5878"/><stop offset=".4" stop-color="#111d2b"/><stop offset="1" stop-color="#04070b"/></radialGradient>
      <radialGradient id="lens-hot"><stop stop-color="#fff"/><stop offset=".35" stop-color="#cfe5ff"/><stop offset=".7" stop-color="#4d94ff"/><stop offset="1" stop-color="#1c56c8"/></radialGradient>
    </defs>
    <circle cx="25" cy="27" r="24" fill="#0008"/>
    <circle cx="25" cy="25" r="23.5" fill="url(#lens-metal)"/>
    <circle cx="25" cy="25" r="20.5" fill="none" stroke="#2c5fae" stroke-width="3.4"/>
    <circle cx="25" cy="25" r="18" fill="#08090b"/>
    <g class="ball">
      <circle cx="25" cy="25" r="15.8" fill="url(#lens-silver)"/>
      <g class="eye">
        <circle cx="25" cy="25" r="11.8" fill="url(#lens-inner)"/>
        <circle cx="25" cy="25" r="10.4" fill="none" stroke="#15171a" stroke-width="1"/>
        <circle cx="25" cy="25" r="8.8" fill="url(#lens-glass)" stroke="#0b0d10"/>
        <circle class="lit" cx="25" cy="25" r="8.8" fill="url(#lens-hot)"/>
        <ellipse cx="22" cy="21.2" rx="3" ry="1.8" fill="#fff" opacity=".55" transform="rotate(-35 22 21.2)"/>
      </g>
    </g>
  </svg>`;

  function element(kind, className) {
    const made = document.createElement(kind);
    made.className = className;
    return made;
  }

  // The same facts in words, for a screen reader.
  function inWords({ name, description, details, problem }) {
    const first = problem ? `${problem}. ` : "";
    if (!details?.rows.length) return first + [description, details?.note].filter(Boolean).join(" ");
    const rows = details.rows.map(([who, ...what]) => `${who}: ${what.join(", ")}`);
    return `${first}${[name, details.title].filter(Boolean).join(", ")}. ${details.maker}. ${rows.join(". ")}. ${details.note}`;
  }

  // -- the picture, drawn once as light ----------------------------------- //

  function wrapped(pen, text, wide) {
    const lines = [""];
    for (const word of text.split(" ")) {
      const longer = `${lines.at(-1)} ${word}`.trim();
      if (lines.at(-1) && pen.measureText(longer).width > wide) lines.push(word);
      else lines[lines.length - 1] = longer;
    }
    return lines;
  }

  // Gives all of it; the words and the droid alone; and those, blurred.
  async function drawn({ value, name, description, details, problem }) {
    const image = new Image();
    image.src = `parts/droid-${value}.webp`;
    const pictured = await image.decode().then(() => true, () => false);
    const light = sheet(WIDE * FINE, TALL * FINE), under = light.getContext("2d");
    under.scale(FINE, FINE);
    const outline = () => {
      under.beginPath();
      for (const [u, v] of ROUND) under.lineTo(u * WIDE, v * TALL);
      under.closePath();
    };
    const back = under.createRadialGradient(WIDE / 2, TALL / 2, 60, WIDE / 2, TALL / 2, 440);
    back.addColorStop(0, "#1f66c6ec"); back.addColorStop(0.6, "#1e62c0ec"); back.addColorStop(1, "#46a0f6d8");
    under.filter = `blur(${11 * FINE}px)`;  // no edge: it fades into the air
    under.fillStyle = back; outline(); under.fill();
    under.globalAlpha = 0.5; under.strokeStyle = "#8cc4ff"; under.lineWidth = 9; outline(); under.stroke();
    under.globalAlpha = 1; under.filter = "none";

    const shapes = sheet(WIDE * FINE, TALL * FINE), pen = shapes.getContext("2d");
    pen.scale(FINE, FINE);
    if (pictured) {
      const droid = asLight(image, 176 * FINE, 176 * FINE);
      pen.filter = `blur(${12 * FINE}px)`; pen.globalAlpha = 0.6; pen.drawImage(droid, 72, 46, 176, 176);
      pen.filter = "none"; pen.globalAlpha = 1; pen.drawImage(droid, 72, 46, 176, 176);
    }
    // Words with too little room are squeezed.
    const write = (text, x, y, size, colour, room, weight = 400, align = "left") => {
      pen.font = `${weight} ${size}px ${FONT}`; pen.fillStyle = colour; pen.textAlign = align;
      pen.shadowColor = "#0c3a86"; pen.shadowBlur = 9 * FINE; pen.fillText(text, x, y, room); pen.shadowBlur = 0;
    };
    write(name || value, 276, 118, 66, "#f1f8ff", 400, 700);
    write(details?.title ?? "", 278, 158, 30, "#dcecff", 400, 600);
    write(details?.maker ?? "", 278, 192, 24, "#c9e2ff", 400);
    const line = pen.createLinearGradient(70, 0, WIDE - 70, 0);
    line.addColorStop(0, "#8cc2ff00"); line.addColorStop(0.5, "#8cc2ffb0"); line.addColorStop(1, "#8cc2ff00");
    pen.fillStyle = line; pen.fillRect(70, 239, WIDE - 140, 1.5);
    const rows = (details?.rows ?? []).slice(0, 6);
    const wide = (text, size, weight = 400) => {
      pen.font = `${weight} ${size}px ${FONT}`;
      return pen.measureText(text).width;
    };
    // The model gets what the longest role and effort leave it. A long name is written smaller,
    // so it is squeezed less.
    const from = 84 + Math.min(246, Math.max(0, ...rows.map(([who]) => wide(who, 27)))) + 16;
    rows.forEach(([who, what = "", how = ""], row) => {
      const y = 279 + row * 37;
      const room = WIDE - 84 - from - (how ? Math.min(140, wide(how, 24)) + 14 : 0);
      const size = Math.max(20, Math.min(27, Math.floor(27 * room / wide(what, 27, 600))));
      write(who, 84, y, 27, "#d6e9ff", 246);
      write(what, from, y, size, "#f1f8ff", room, 600);
      write(how, WIDE - 84, y, 24, "#c9e2ff", 140, 400, "right");
    });
    if (!rows.length) {
      pen.font = `400 27px ${FONT}`;
      wrapped(pen, description, 560).slice(0, 5).forEach((text, row) => {
        write(text, WIDE / 2, 300 + row * 37, 27, "#f1f8ff", 580, 400, "center");
      });
    }
    if (problem) {  // in place of the note: it matters more, and there is room for one
      pen.font = `600 23px ${FONT}`;
      const [top, ...rest] = wrapped(pen, problem, 560);
      write(top, WIDE / 2, rest.length ? 500 : 514, 23, "#ffd27a", 580, 600, "center");
      write(rest.join(" "), WIDE / 2, 527, 23, "#ffd27a", 510, 600, "center");
    } else {
      write(details?.note ?? "", WIDE / 2, 514, 23, "#c9e2ff", 590, 400, "center");
    }
    under.setTransform(1, 0, 0, 1, 0, 0);
    under.drawImage(shapes, 0, 0);
    const glow = sheet(WIDE * FINE, TALL * FINE), soft = glow.getContext("2d");
    soft.filter = "blur(13px)";
    soft.drawImage(shapes, 0, 0);
    return { light, shapes, glow };
  }

  // `plate` is the Droid hold, and `keys` the part of it with the droids' keys.
  function on(plate, keys) {
    const projector = element("div", "projector"), cast = element("div", "cast");
    projector.innerHTML = PROJECTOR;
    const words = element("div", "");
    words.hidden = true;  // a key's description may be hidden, and is still read out
    for (const part of [projector, cast]) part.setAttribute("aria-hidden", "true");
    plate.append(projector, cast, words);
    // These two are on the page itself: the panel is zoomed, and would cut them off.
    const beam = element("canvas", "droid-beam"), float = element("div", "droid-float");
    const holo = sheet(WIDE * FINE, TALL * FINE), corners = Array.from({ length: 4 }, () => element("b", ""));
    for (const part of [beam, float]) part.setAttribute("aria-hidden", "true");
    float.append(holo, ...corners);
    document.body.append(beam, float);
    const dashes = noise();
    const motes = Array.from({ length: 34 }, () => ({ along: Math.random(), u: Math.random(), v: Math.random(), fast: 0.05 + some(0.14) }));

    let choices = new Map();   // value -> what to say of it
    const pictures = new Map();  // value -> its picture as light, once that is made
    const asked = new Map();     // value -> the choice its picture is of, or will be
    let over = null;           // the key the pointer is on. The medallion's stands for whoever is picked
    let focused = null;        // whose key the keyboard is on
    let dismissed = false, moving = false;
    let showing = null;        // whose picture is up, or was last
    let open = 0, since = 0, last = 0, frame = 0;
    let scale = 1, size = 1, lens = { x: 0, y: 0 };
    let side = 1;              // 1 when it is to the right of the lens, and -1 to the left
    let drawnAt = -1, dip = 0;
    let aim = null, lit = 0;   // the dialog the lens lights instead, and how much of the way there
    let dialog = null;         // the same, until its light is out
    let box = null;            // where it is, or was: once it's closed it is nowhere
    const scan = scanLines();

    // -- on and off ------------------------------------------------------- //

    function wanted() {
      if (dismissed || moving || document.hidden || !plate.clientWidth) return null;
      return over?.dataset.value ?? focused;
    }

    function prepare(value) {
      const choice = choices.get(value);
      if (!choice || asked.get(value) === choice) return;
      asked.set(value, choice);
      drawn(choice).then((picture) => {
        if (choices.get(value) !== choice) return;  // it says something else by now
        pictures.set(value, picture);
        wake();
      });
    }

    function wake() {
      const next = wanted();
      if (next !== null) prepare(next);
      if (frame || (open === 0 && !dialog && !pictures.get(next))) return;
      last = performance.now();
      frame = requestAnimationFrame(draw);
    }

    function clear() {
      cancelAnimationFrame(frame);
      frame = open = lit = 0;
      dialog?.style.setProperty("--lit", 0);
      dialog = aim;
      plate.style.setProperty("--on", 0);
      float.style.visibility = beam.style.visibility = "hidden";
    }

    // A dialog that closes may leave the pointer on a key it hasn't moved to. That isn't
    // pointing at it, until the pointer has gone and come back.
    let uncovered = false;
    addEventListener("pointermove", () => { uncovered = false; }, { passive: true });
    keys.addEventListener("pointerover", (event) => {
      if (event.pointerType === "touch") return;  // a finger doesn't point, and would leave it on
      const next = event.target.closest?.(".switch, .press") ?? null;
      if (next === over) return;
      over = next;
      if (next !== null && !aim && !uncovered) dismissed = false;
      wake();
    });
    keys.addEventListener("pointerleave", () => { over = null; wake(); });
    keys.addEventListener("focusin", ({ target }) => {
      // A dialog that closes gives the focus back, which isn't asking for this.
      focused = !aim && target.matches(".switch:focus-visible, .press:focus-visible") ? target.dataset.value : null;
      if (focused !== null) dismissed = false;
      wake();
    });
    keys.addEventListener("focusout", () => { focused = null; wake(); });
    function dismiss() { dismissed = true; wake(); }
    keys.addEventListener("click", dismiss);  // you have chosen, and want to see the droid
    addEventListener("keydown", (event) => { if (event.key === "Escape") dismiss(); });
    document.addEventListener("visibilitychange", () => { if (document.hidden) clear(); else again(); });
    function again() { if (open > 0 || dialog) wake(); }
    for (const moved of ["resize", "scroll"]) addEventListener(moved, again, { capture: true, passive: true });
    calm.addEventListener("change", again);
    const sized = new ResizeObserver(again);
    sized.observe(plate);  // it may be hidden

    // -- where everything is ---------------------------------------------- //

    // In the window's pixels. The plate is measured, so the panel's zoom is in it.
    function put() {
      const at = plate.getBoundingClientRect();
      scale = at.width / PLATE;
      lens = { x: at.left + LENS.x * scale, y: at.top + LENS.y * scale };
      size = Math.min(BIGGEST, Math.max(READABLE, scale), (innerWidth - 2 * EDGE) / SIZE.wide, (innerHeight - 2 * EDGE) / SIZE.tall);
      let wide = SIZE.wide * size, tall = SIZE.tall * size;
      let left = lens.x + AWAY.x * scale, top = lens.y + AWAY.y * scale;
      side = 1;
      if (left + wide > innerWidth - EDGE) {  // no room beside the keys: under them, or over
        const under = at.top + UNDER_THE_KEYS * scale, room = at.left - 2 * EDGE;
        const fits = under + tall <= innerHeight - EDGE;
        if (!fits && at.top < tall && room >= SIZE.wide * SMALLEST) {  // nor there: the other side
          size = Math.min(size, room / SIZE.wide);
          wide = SIZE.wide * size;
          tall = SIZE.tall * size;
          left = at.left - EDGE - wide;
          side = -1;
        } else {
          top = fits || at.top < tall ? under : at.top - tall;
          left = innerWidth - EDGE - wide;
        }
      }
      left = Math.max(EDGE, left);
      top = Math.max(EDGE, Math.min(top, innerHeight - EDGE - tall));
      Object.assign(float.style, { width: `${wide}px`, height: `${tall}px`, left: `${left}px`, top: `${top}px`,
        transformOrigin: `${lens.x - left}px ${lens.y - top}px` });
      const dots = devicePixelRatio, w = Math.round(innerWidth * dots), h = Math.round(innerHeight * dots);
      if (beam.width !== w || beam.height !== h) { beam.width = w; beam.height = h; }
    }

    // -- drawing ---------------------------------------------------------- //

    // Its lines slip and tear as the library's do, in hologram.js, but there is a plate behind
    // this one. So its gaps, its bar and a line that drops out are dark, not see-through.
    function drawHolo(seconds) {
      const lively = !calm.matches;
      if (lively && seconds - drawnAt < 0.055 && seconds >= drawnAt) return;
      drawnAt = seconds;
      const { light, shapes, glow } = pictures.get(showing);
      const pen = holo.getContext("2d"), wide = holo.width, tall = holo.height;
      const dot = wide / holo.clientWidth, size = dot * 279 / 900;  // the library's is 900 across, shown at 279
      dip = lively ? Math.random() < 0.035 ? 0.35 : dip * 0.5 : 0;
      const { lit, gap, lines } = scan({ tall, seconds, dot, size, spread: 1.6 }), dark = [];
      pen.globalCompositeOperation = "source-over"; pen.globalAlpha = 1;
      pen.clearRect(0, 0, wide, tall);
      for (const { y, aside, bright, dropped } of lines) {
        const much = dropped ? 0.25 : bright;
        pen.drawImage(light, 0, y, wide, lit + gap, aside, y, wide, lit + gap);
        dark.push([y, lit, 1 - much], [y + lit, gap, 1 - much * 0.45]);
      }
      pen.globalCompositeOperation = "source-atop";
      pen.fillStyle = "#041536";
      for (const [y, high, much] of dark) { pen.globalAlpha = much * 0.8; pen.fillRect(0, y, wide, high); }
      pen.globalAlpha = 0.3;
      speckle(pen, dashes, wide, tall);
      pen.globalCompositeOperation = "lighter";
      pen.globalAlpha = 0.55; pen.drawImage(glow, 0, 0);               // light round everything bright
      pen.globalAlpha = 0.13; pen.drawImage(shapes, -9 * size * 1.4, 0);  // a ghost of it
      pen.globalCompositeOperation = "source-over"; pen.globalAlpha = 1;
    }

    function drawBeam(shine, seconds) {
      const pen = beam.getContext("2d"), dots = devicePixelRatio;
      pen.setTransform(dots, 0, 0, dots, 0, 0);
      pen.clearRect(0, 0, innerWidth, innerHeight);
      if (shine <= 0) return;
      // It swings from the hologram's corners to the dialog's.
      const over = lit * lit * (3 - 2 * lit);
      const at = corners.map((corner, n) => {
        const { x, y } = corner.getBoundingClientRect();
        if (!dialog) return { x, y };
        const to = { x: n === 1 || n === 2 ? box.right : box.left, y: n > 1 ? box.bottom : box.top };
        return { x: x + (to.x - x) * over, y: y + (to.y - y) * over };
      });
      const point = (u, v) => {
        const top = { x: at[0].x + (at[1].x - at[0].x) * u, y: at[0].y + (at[1].y - at[0].y) * u };
        const low = { x: at[3].x + (at[2].x - at[3].x) * u, y: at[3].y + (at[2].y - at[3].y) * u };
        return { x: top.x + (low.x - top.x) * v, y: top.y + (low.y - top.y) * v };
      };
      const away = (one) => Math.max(1, Math.hypot(one.x - lens.x, one.y - lens.y));
      pen.globalCompositeOperation = "lighter";
      // A cone to every part of the outline, brighter in some directions than others
      const edge = ROUND.map(([u, v]) => point(u, v)), far = Math.max(...edge.map(away));
      const drift = calm.matches ? 0 : seconds;
      edge.forEach((a, n) => {
        const b = edge[(n + 1) % edge.length], turn = n / edge.length * 2 * Math.PI;
        const much = 0.62 + 0.2 * Math.sin(turn * 5 + drift * 0.5) + 0.18 * Math.sin(turn * 11 - drift * 0.8);
        const fade = pen.createRadialGradient(lens.x, lens.y, 0, lens.x, lens.y, far);
        fade.addColorStop(0, `rgba(200, 226, 255, ${0.5 * much * shine})`);
        fade.addColorStop(0.12, `rgba(120, 178, 255, ${0.3 * much * shine})`);
        fade.addColorStop(0.5, `rgba(80, 146, 255, ${0.19 * much * shine})`);
        fade.addColorStop(1, `rgba(60, 130, 255, ${0.12 * much * shine})`);
        pen.fillStyle = fade; pen.beginPath(); pen.moveTo(lens.x, lens.y); pen.lineTo(a.x, a.y); pen.lineTo(b.x, b.y); pen.fill();
      });
      pen.fillStyle = "#cfe6ff";
      for (const mote of calm.matches || dialog ? [] : motes) {
        const along = (mote.along + seconds * mote.fast) % 1, to = point(mote.u * 0.4, mote.v);
        pen.globalAlpha = shine * 0.6 * Math.sin(along * Math.PI);
        pen.fillRect(lens.x + (to.x - lens.x) * along, lens.y + (to.y - lens.y) * along, 1.6, 1.6);
      }
      // None of it shows behind the hologram, where it would draw the eye from the words
      pen.globalAlpha = 1; pen.globalCompositeOperation = "destination-out"; pen.fillStyle = "#000";
      pen.beginPath();
      for (const [u, v] of ROUND) {
        const to = point(0.5 + (u - 0.5) * 0.95, 0.5 + (v - 0.5) * 0.95);
        pen.lineTo(to.x, to.y);
      }
      pen.fill();
      pen.globalCompositeOperation = "lighter";
      pen.globalAlpha = shine;
      const flare = pen.createRadialGradient(lens.x, lens.y, 0, lens.x, lens.y, 34 * scale);
      flare.addColorStop(0, "#fff"); flare.addColorStop(0.16, "#a9d0ffc0"); flare.addColorStop(0.5, "#3f86ff40"); flare.addColorStop(1, "#3f86ff00");
      pen.fillStyle = flare; pen.fillRect(lens.x - 40 * scale, lens.y - 40 * scale, 80 * scale, 80 * scale);
      pen.globalAlpha = 1;
    }

    function draw(now) {
      frame = 0;
      const next = wanted(), target = next !== null && pictures.get(next) ? 1 : 0;
      const passed = Math.max(0, Math.min(50, now - last)) / 1000;  // a frame's time can be from before it was asked for
      last = now;
      if (target && (open === 0 || next !== showing)) { since = now; drawnAt = -1; showing = next; }
      // Leaving halfway turns it round from where it is.
      if (calm.matches) open = target;
      else open = target ? Math.min(1, open + passed / 0.42) : Math.max(0, open - passed / 0.2);
      if (calm.matches) lit = aim ? 1 : 0;
      else lit = aim ? Math.min(1, lit + passed / 0.4) : Math.max(0, lit - passed / 0.25);
      if (!pictures.get(showing)) open = 0;
      // No time has gone by on the first frame, so what is only starting is still at nothing.
      if ((open === 0 && lit === 0 && !target && !aim) || !plate.clientWidth) {
        clear();
        return;
      }
      put();
      if (aim) clearOfLens(aim);
      if (dialog) shineOn(dialog);
      const seconds = calm.matches ? 1.7 : now / 1000;
      const lensOn = Math.min(1, open / 0.25), out = Math.max(0, (open - 0.15) / 0.85), eased = 1 - (1 - out) ** 3;
      const flicker = calm.matches || now - since > 520 ? 1 : [0.5, 1, 0.35, 0.9, 0.6, 1][Math.floor((now - since) / 87)] ?? 1;
      const steady = calm.matches ? 1 : 1 - dip - some(0.05);
      plate.style.setProperty("--on", Math.max(lensOn, lit));
      beam.style.visibility = "visible";
      float.style.visibility = eased > 0 ? "visible" : "hidden";
      float.style.opacity = Math.min(1, eased * 1.4) * flicker * steady;
      const sway = (much, speed) => calm.matches ? 0 : Math.sin(seconds * speed) * much;
      // It leans back into the distance: the side by the lens is nearest
      float.style.transform = `perspective(${1000 * size}px) translateY(${sway(3, 1.3)}px) scale(${0.04 + 0.96 * eased}) rotateY(${side * (13 + 40 * (1 - eased)) + sway(2.5, 0.8)}deg) rotateX(${4 + sway(1.2, 0.6)}deg)`;
      if (eased > 0) drawHolo(seconds);
      drawBeam(Math.max(lensOn * flicker * steady, lit), seconds);
      // On a dialog the light keeps still: there is something to read there.
      const still = open === 0 && aim && lit === 1;
      if (!calm.matches && !still) frame = requestAnimationFrame(draw);
    }

    // A dialog in the middle may cover the lens. It goes to the right of it, if it fits there.
    function clearOfLens(one) {
      const wide = one.offsetWidth, middle = (innerWidth - wide) / 2, beside = lens.x + BEAM * scale;
      const covered = Math.abs(lens.y - innerHeight / 2) < one.offsetHeight / 2 + LENS.y * scale;
      const moves = covered && beside > middle && beside + wide <= innerWidth - 2 * EDGE;
      one.style.setProperty("--aside", `${moves ? beside - middle : 0}px`);
    }

    // Lights the dialog's rim, most on the side the lens is on. The dialog's own styles draw it.
    function shineOn(one) {
      if (aim) box = one.getBoundingClientRect();
      const x = lens.x - (box.left + box.width / 2), y = lens.y - (box.top + box.height / 2);
      const long = Math.max(1, Math.hypot(x, y));
      one.style.setProperty("--lit", lit);
      one.style.setProperty("--lit-x", `${x / long * 14}px`);
      one.style.setProperty("--lit-y", `${y / long * 14}px`);
    }

    function know(all) {
      choices = new Map(all.map((choice) => {
        const before = choices.get(choice.value);
        return [choice.value, JSON.stringify(before) === JSON.stringify(choice) ? before : choice];
      }));
      words.replaceChildren(...all.map((choice) => {
        const said = element("p", "");
        said.id = `droid-details-${choice.value}`;
        said.textContent = inWords(choice);
        return said;
      }));
    }

    return {
      // What it can show. It goes out, as the keys are new.
      load(all) {
        clear();
        over = focused = null;
        know(all);
        for (const [value, choice] of asked) {
          if (choices.get(value) === choice) continue;
          asked.delete(value);
          pictures.delete(value);
        }
      },
      // The same droids, with something else to say. What is up stays up until it is redrawn.
      say(all) { know(all); wake(); },
      // While the medallion or a plate moves, that is what to look at.
      set moving(state) { moving = state; wake(); },
      // Turns the light to an open dialog, or with null, off again.
      light(one) {
        if (dialog) sized.unobserve(dialog);
        aim = one;
        uncovered = !one;
        if (one) {
          dialog = one;
          sized.observe(one);
          put();
          clearOfLens(one);  // before it is first seen
        }
        wake();
      },
    };
  }

  return { on };
})();
