// The bay on the left of the console. A runbook with droids has the token graph and the Droid
// hold in it. Any other has a schematic: a bulb for each stage, drawn from its own list. When
// one takes the other's place, the panel in front goes back and off to the right, and the next
// comes in behind it. It is only drawn in 3D while something moves.
"use strict";

const PanelBay = (() => {
  // A narrow or tall window has no bay. bay.css asks the same question.
  const CRAMPED = matchMedia("(max-width: 870px), (max-width: 1200px) and (max-aspect-ratio: 1/1)");
  const STILL = matchMedia("(prefers-reduced-motion: reduce)");
  const SVG = "http://www.w3.org/2000/svg";
  const $ = (id) => document.getElementById(id);

  // The opening is an L, which goes round the Run port. Lengths are in pixels.
  const LEG = 286, PORT = 349, CUT = 16;  // how wide the L's leg is, how tall the port is, its corners
  const CLEAR = 34;  // how far the lines keep from the seam round the port
  const TIME = 1500, NEAR = -95, FAR = -205, AWAY = 680;
  const EYE = 950, SHEET = -268, EDGE = 130;  // where the eye is, and the sheet the cables are on
  const LONGEST = 45000;  // how long the repair droid can be out before the bulb is mended without it
  const CUES = [[0, "clamp"], [390, "servo"], [1370, "clamp"]];
  // Socket x, y; panel x, y; thickness; colour; slack
  const CABLES = [
    [70, 120, 210, 170, 13, "#24272a", 120], [92, 128, 225, 185, 5, "#b3261b", 150], [104, 134, 236, 190, 5, "#d28a18", 135],
    [430, 90, 330, 130, 5, "#2c62b8", 110], [446, 98, 338, 142, 5, "#b9b2a0", 128], [470, 250, 380, 240, 11, "#3a2a20", 95],
    [60, 470, 150, 420, 12, "#24272a", 130], [80, 486, 160, 436, 5, "#d28a18", 110], [92, 492, 170, 440, 5, "#3d8a45", 145], [210, 650, 190, 560, 5, "#b3261b", 60],
  ];
  const KEY = [["", "Not started"], ["working", "Running"], ["done", "Done"], ["needs", "Needs you"], ["failed", "Failed"], ["skipped", "Skipped"]];

  function make(tag, name = "", text = "") {
    const node = document.createElement(tag);
    node.className = name;
    node.textContent = text;
    return node;
  }

  function shape(tag, given) {
    const node = document.createElementNS(SVG, tag);
    for (const [name, value] of Object.entries(given)) node.setAttribute(name, value);
    return node;
  }

  const ease = (x) => x < 0 ? 0 : x > 1 ? 1 : x * x * (3 - 2 * x);
  const part = (time, from, to) => ease((time - from) / (to - from));

  const ruler = document.createElement("canvas").getContext("2d");
  function wide(text, size) {
    ruler.font = `${size}px Bahnschrift, "Segoe UI", sans-serif`;
    return ruler.measureText(text).width;
  }

  function linesOf(text, size, room) {
    let count = 1, line = "";
    for (const word of text.split(" ")) {
      const longer = line ? `${line} ${word}` : word;
      if (line && wide(longer, size) > room) {
        count++;
        line = word;
      } else line = longer;
    }
    return count;
  }

  // Tries one size. Gives the rows and where they go, or null if they don't fit. The rows go
  // there and back, first across the L's arm and then down its leg.
  function layout(sections, size, { width, height, arm }) {
    const bulb = 46 * size, text = Math.max(0.82, Math.min(1.15, size)), font = 14 * text;
    const areas = [{ left: 72, right: width - 80, top: 44, bottom: arm - 24, rows: [] },
                   { left: 70, right: LEG - 88, top: arm + 6, bottom: height - 16, rows: [] }];
    const alone = sections.length === 1;  // so it is shared between the arm and the leg
    let at = 0, y = areas[0].top;
    for (const section of sections) {
      const { stages } = section;
      const place = (next) => {
        const { left, right } = areas[at], rest = stages.slice(next);
        const word = Math.min(96, Math.max(...rest.flatMap((says) => says.split(" ").map((one) => wide(one, font)))));
        const most = Math.floor((right - left) / Math.max(bulb * 1.5, word + 9)) + 1;
        let many = Math.ceil(rest.length / Math.ceil(rest.length / most));
        if (alone && !at) many = Math.min(many, Math.ceil(stages.length * 0.6));
        const pitch = (right - left) / Math.max(1, many - 1), room = Math.min(pitch - 4, 102);
        const lines = Math.max(...rest.slice(0, many).map((says) => linesOf(says, font, room - 2)));
        const head = next ? 0 : 26 * text + 8;
        return { section, next, many, pitch, room, head, y, tall: head + bulb + 4 + lines * font * 1.08 + 15 };
      };
      for (let next = 0; next < stages.length;) {
        let row = place(next);
        if (!at && (y + row.tall > areas[0].bottom || (alone && next))) {
          at = 1;
          y = areas[1].top;
          row = place(next);
        }
        if (y + row.tall > areas[at].bottom) return null;
        areas[at].rows.push(row);
        next += row.many;
        y += row.tall + 7;
      }
    }
    // An odd number of rows ends on the right, so its line runs along above the seam.
    if (areas[1].rows.length && areas[0].rows.length % 2) {
      areas[0].bottom = arm - CLEAR - 14;
      const last = areas[0].rows.at(-1);
      if (last.y + last.tall > areas[0].bottom) return null;
    }
    // What is left is shared out, so the rows aren't all at the top.
    areas.forEach((area, number) => {
      const last = area.rows.at(-1);
      let spare = area.bottom - (last ? last.y + last.tall : area.top);
      if (number && spare > 96) {
        area.key = true;
        spare -= 84;
      }
      const each = Math.min(46, spare / (area.rows.length + 1));
      area.rows.forEach((row, count) => { row.y += each * (count + (area.rows.length > 1 || number ? 0.6 : 1)); });
    });
    return { areas, bulb, text };
  }

  // `sections` can be too much to draw, and then only the runbook that is showing is.
  function plan(sections, at, sizes) {
    for (const some of sections.length > 1 ? [sections, [sections[at]]] : [sections]) {
      for (let size = 1.5; size > 0.4; size -= 0.05) {
        const found = layout(some, size, sizes);
        if (found) return found;
      }
    }
    return null;
  }

  // A line with its corners rounded off, and an arrow at its end.
  function pipe(points, turn) {
    let line = `M${points[0].join(" ")}`;
    points.slice(1).forEach(([x, y], number) => {
      const before = points[number], next = points[number + 2];
      if (!next) {
        line += `L${x} ${y}`;
        return;
      }
      const toward = ([toX, toY]) => {
        const far = Math.hypot(toX - x, toY - y) || 1, much = Math.min(12, far / 2) / far;
        return `${x + (toX - x) * much} ${y + (toY - y) * much}`;
      };
      line += `L${toward(before)}Q${x} ${y} ${toward(next)}`;
    });
    const group = shape("g", {});
    group.append(shape("path", { class: "bed", d: line }), shape("path", { class: "line", d: line }),
      shape("path", { class: "tip", d: "M0 0L-13 -7.5L-9.5 0L-13 7.5Z", transform: `translate(${points.at(-1).join(" ")}) rotate(${turn})` }));
    return group;
  }

  function on({ play, spider }) {
    const bay = $("bay"), pen = $("cables").getContext("2d");
    let sizes = null;      // of the opening, once it has been laid out
    let front = null;      // "widgets" or "schematic", or null before the first
    let shown = null;      // what the schematic was asked to draw
    let bulbs = [];        // for each runbook, its bulbs that are drawn, by stage
    let states = [];       // what they were last told
    let worn = 0;          // which bulb has burnt, as how far along the drawn ones it is
    let burnt = null;      // that bulb, until it is mended
    let mended = false;
    let errand = 0;        // while the repair droid is out, the timer that calls it back
    let frame = 0, finish = null, testing = 0, relit = 0;

    function put(carriage, x, z) {
      carriage.style.visibility = x >= AWAY ? "hidden" : "visible";
      carriage.style.transform = `translate3d(${x}px, 0, ${z}px)`;
      carriage.querySelector(".dusk").style.opacity = -z / 420;
    }

    function rest() {
      for (const name of ["widgets", "schematic"]) {
        $(name).style.transform = "";
        $(name).style.visibility = name === front ? "visible" : "hidden";
        $(name).querySelector(".dusk").style.opacity = 0;
      }
      bay.classList.remove("open");
      offer();
    }

    // A panel is a slab of steel with a shadow. The slab is layers, which are only on show as it moves.
    function dress(carriage) {
      const layers = [make("div", "slab-shadow")];
      for (let z = -22; z < 0; z += 4) {
        const layer = make("div", "slab");
        layer.style.transform = `translateZ(${z}px)`;
        layers.push(layer);
      }
      carriage.prepend(...layers);
    }

    function corners(inset) {
      const { width, height, arm } = sizes, cut = CUT;
      const right = width - inset, seam = arm - inset, leg = LEG - inset, bottom = height - inset;
      return [[inset + cut, inset], [right - cut, inset], [right, inset + cut], [right, seam - cut], [right - cut, seam],
              [leg + cut, seam], [leg, seam + cut], [leg, bottom - cut], [leg - cut, bottom], [inset + cut, bottom],
              [inset, bottom - cut], [inset, inset + cut]];
    }

    function measure() {
      const width = bay.offsetWidth, height = bay.offsetHeight;
      if (CRAMPED.matches || !width || !height) return;
      if (sizes?.width === width && sizes.height === height) return;
      const arm = height - PORT - 12;
      sizes = { width, height, arm };
      const polygon = (inset) => `polygon(${corners(inset).map(([x, y]) => `${x}px ${y}px`).join(",")})`;
      bay.style.setProperty("--opening", polygon(0));
      bay.style.setProperty("--slab", polygon(3));
      bay.style.setProperty("--arm", `${arm}px`);
      const outline = (inset) => `M${corners(inset).map((one) => one.join(" ")).join("L")}Z`;
      $("rim").replaceChildren(shape("path", { class: "gap", d: outline(-3) }), shape("path", { class: "edge", d: outline(-6) }));
      const latches = [[470, 0, 90], [0, arm * 0.42, 0], [width, arm * 0.42, 0],
                       [0, height - 84, 0], [LEG, height - 84, 0]];
      $("latches").replaceChildren(...latches.map(([x, y, turn]) => {
        const latch = make("i");
        latch.style.left = `${x}px`;
        latch.style.top = `${y}px`;
        latch.style.setProperty("--shut", `${turn}deg`);
        return latch;
      }));
      if (shown) draw();
    }

    // -- the cables ------------------------------------------------------- //
    // Each runs from a socket on the wall to the back of a panel, and hangs slack between.

    function drawCables(panels) {
      const middle = { x: sizes.width * 0.46, y: sizes.height * 0.42 };
      const onSheet = (x, y, z) => {
        const scale = (EYE - SHEET) / (EYE - z);
        return [middle.x + (x - middle.x) * scale + EDGE, middle.y + (y - middle.y) * scale + EDGE];
      };
      pen.setTransform(1.5, 0, 0, 1.5, 0, 0);
      pen.clearRect(0, 0, 900, 1200);
      for (const [along, z, shift] of panels) {
        for (const [fromX, fromY, toX, toY, thick, colour, slack] of CABLES) {
          const [ax, ay] = onSheet(fromX + shift, fromY + shift, -290), [bx, by] = onSheet(toX + along, toY + shift, z - 24);
          const sag = slack * (1 - Math.min(0.8, Math.hypot(bx - ax, by - ay) / 900));
          const cable = new Path2D(`M${ax} ${ay}C${ax + 14} ${ay + sag * 1.25} ${bx - 34} ${by + sag * 1.3} ${bx} ${by}`);
          const stroke = (width, style, dx = 0, dy = 0, dash = []) => {
            pen.save();
            pen.translate(dx, dy);
            pen.setLineDash(dash);
            pen.lineCap = dash.length ? "butt" : "round";
            pen.lineWidth = width;
            pen.strokeStyle = style;
            pen.stroke(cable);
            pen.restore();
          };
          stroke(thick + 3, "#0007", 7, 11);
          stroke(thick + 1.5, "#070707");
          stroke(thick, colour);
          if (thick > 9) stroke(thick, "#0009", 0, 0, [2.5, 4]);  // a ribbed hose
          stroke(thick * 0.22, "#ffffff59", -thick * 0.16, -thick * 0.22);
          for (const [x, y] of [[ax, ay], [bx, by]]) {
            const r = thick * 0.5 + 4, metal = pen.createRadialGradient(x - r / 3, y - r / 3, 0, x, y, r);
            for (const [where, shade] of [[0, "#d8cdb8"], [0.5, "#6b6355"], [1, "#1d1a17"]]) metal.addColorStop(where, shade);
            for (const [dx, dy, size, fill] of [[2, 4, r + 1, "#0009"], [0, 0, r, metal], [0, 0, thick * 0.5, colour]]) {
              pen.beginPath();
              pen.arc(x + dx, y + dy, size, 0, 7);
              pen.fillStyle = fill;
              pen.fill();
            }
          }
        }
      }
    }

    // -- the move --------------------------------------------------------- //

    function move(from, to, done) {
      const cues = [...CUES];
      let last = null, time = 0;
      const step = (stamp) => {
        time = Math.min(TIME, time + (last === null ? 0 : Math.min(100, stamp - last)));  // a slow frame doesn't skip ahead
        last = stamp;
        while (cues.length && time >= cues[0][0]) play(cues.shift()[1]);
        const outX = AWAY * part(time, 400, 930), outZ = NEAR * part(time, 110, 420);
        const inX = AWAY * (1 - part(time, 470, 1010)), inZ = FAR * (1 - part(time, 990, 1380));
        put(from, outX, outZ);
        put(to, inX, inZ);
        $("latches").style.setProperty("--open", part(time, 0, 120) - part(time, 1380, TIME));
        drawCables([[inX, inZ, 14], [outX, outZ, 0]]);
        if (time < TIME) frame = requestAnimationFrame(step);
        else finish();
      };
      finish = () => {
        cancelAnimationFrame(frame);
        finish = null;
        $("latches").style.setProperty("--open", 0);
        rest();
        done();
      };
      bay.classList.add("open");
      offer();
      step(performance.now());
    }

    // -- the schematic ---------------------------------------------------- //

    function draw() {
      const { sections, at } = shown, lamps = $("bulbs"), pipes = $("pipes");
      recall();
      burnt = null;
      offer();
      lamps.replaceChildren();
      pipes.replaceChildren();
      bulbs = sections.map(() => []);
      if (!sizes) return;
      const plate = (says, y, size) => {
        const node = make("div", "name", says);
        node.style.setProperty("--s", size);
        node.style.top = `${y}px`;
        lamps.append(node);
        return node;
      };
      plate("Runbook sequence", 9, 1.05).classList.add("title");
      const drawn = plan(sections, at, sizes);
      if (!sections.length || !drawn) {
        lamps.append(make("p", "none", sections.length ? "There are too many stages to draw here. The lights along the top show them all."
          : "Pick a runbook set, and its stages are drawn here."));
        return;
      }
      const { areas, bulb, text } = drawn, half = bulb / 2;
      lamps.style.setProperty("--b", `${bulb}px`);
      lamps.style.setProperty("--t", text);
      let east = true, before = null;
      for (const area of areas) {
        for (const row of area.rows) {
          const { left, right } = area, { section, many } = row, y = row.y + row.head + half, way = east ? 1 : -1;
          const xOf = (count) => many === 1 ? (left + right) / 2 : east ? left + count * row.pitch : right - count * row.pitch;
          if (!row.next) {
            const name = plate(`${String(section.number + 1).padStart(2, "0")}\u2002${section.name}`, row.y, text);
            if (east) name.style.left = `${xOf(0) - half - 8}px`;
            else name.style.right = `${sizes.width - 6 - xOf(0) - half - 8}px`;
          }
          for (let count = 0; count < many; count++) {
            const x = xOf(count), end = [x - way * (half + 4), y];
            let link = null;
            if (count) link = pipe([[xOf(count - 1) + way * (half + 1), y], end], east ? 0 : 180);
            else if (before) {  // out to the side from the row above, down, and back in
              const outside = (one) => east ? 17 : one === areas[0] ? one.right + 56 : LEG - CLEAR;
              const from = outside(before.area), to = outside(area), seam = sizes.arm - CLEAR;
              link = pipe([[before.x - way * (half + 1), before.y], [from, before.y],
                ...(from === to ? [] : [[from, seam], [to, seam]]), [to, y], end], east ? 0 : 180);
            }
            if (link) pipes.append(link);
            const node = make("div", "stage"), lamp = make("div", "stage-lamp");
            const says = make("p", "", section.stages[row.next + count]), state = make("small");
            node.style.left = `${x - half}px`;
            node.style.top = `${y - half}px`;
            node.style.setProperty("--w", `${row.room}px`);
            lamp.append(make("i"));
            says.append(state);
            node.append(make("div", "halo"), lamp, says);
            lamps.append(node);
            bulbs[section.number][row.next + count] = { node, lamp, state, link, x, y, bulb };
          }
          before = { area, y, x: xOf(many - 1) };
          east = !east;
        }
      }
      if (areas[1].key) {
        const key = make("div", "bulb-key");
        key.append(...KEY.map(([state, says]) => make("span", state, says)));
        lamps.append(key);
      }
      // Years of use have got to one of them. It still lights, and the repair droid can mend it.
      const all = bulbs.flat();
      if (!mended) burnt = all[Math.floor(worn * all.length)] ?? null;
      burnt?.lamp.classList.add("burnt");
      light(states);
      offer();
    }

    // `told` has, for each runbook, what each of its bulbs shows: { state, says }.
    function light(told) {
      states = told;
      bulbs.forEach((some, number) => some.forEach(({ node, state, link }, count) => {
        const { state: is, says } = told[number]?.[count] ?? { state: "", says: "" };
        node.className = `stage ${is}`;
        state.textContent = says;
        link?.setAttribute("class", is ? "live" : "");
      }));
    }

    // Every dark one of these comes on for a moment, to show that they all light.
    function test(some = bulbs.flat(), time = 260) {
      const dark = some.map(({ node }) => node).filter((node) => node.className === "stage ");
      for (const node of dark) node.classList.add("test");
      clearTimeout(testing);
      testing = setTimeout(() => { for (const node of dark) node.classList.remove("test"); }, time);
    }

    // -- the repair droid -------------------------------------------------- //
    // Only for fun. It drives over the panel, but takes no presses, and the bulb goes on saying
    // how its stage is.

    // The burnt bulb can be pressed while the schematic is still and no droid is out. The button
    // is over the bulb, not in it, as a screen reader is told nothing of the schematic.
    function offer() {
      const button = $("repair");
      button.hidden = !burnt || front !== "schematic" || Boolean(finish) || Boolean(errand);
      if (button.hidden) return;
      const { x, y, bulb } = burnt, room = 86;  // half of the label, and a little more
      const right = y > sizes.arm ? LEG : sizes.width;
      button.style.left = `${x}px`;
      button.style.top = `${y}px`;
      button.style.setProperty("--b", `${bulb}px`);
      button.style.setProperty("--shift", `${Math.max(room, Math.min(right - room, x)) - x}px`);
    }

    function mend() {
      if (!burnt) return;
      burnt.lamp.classList.remove("burnt");
      flicker(burnt);
      burnt = null;
      mended = true;
    }

    // A bulb with a new lens catches on the third go. A dark one lights only to show that it can.
    function flicker(bulb) {
      const { lamp } = bulb;
      clearTimeout(relit);
      lamp.classList.add("relit");
      test([bulb], 900);
      relit = setTimeout(() => lamp.classList.remove("relit"), 900);
    }

    // Whatever it was doing, it is home and the bulb is mended.
    function recall() {
      if (!errand) return;
      clearTimeout(errand);
      errand = 0;
      spider.gone();
      mend();
    }

    function repair() {
      if (!burnt || errand) return;
      play("toggle");
      if (STILL.matches) mend();
      else {
        errand = setTimeout(recall, LONGEST);
        spider.send({ x: burnt.x, y: burnt.y, wide: burnt.bulb }, mend, () => { recall(); offer(); });
      }
      offer();
    }
    $("repair").addEventListener("click", repair);

    // -- what the page can ask for ---------------------------------------- //

    // Shows the token graph and the Droid hold, which are the page's own.
    function widgets() {
      if (front === "widgets") return;
      recall();
      swap("widgets", $("schematic"));
    }

    // Shows a schematic of these runbooks: { number, name, stages }, where a stage is its name.
    // `gone` is told once the token graph and the Droid hold are out of sight.
    function schematic(sections, at, gone) {
      const was = shown && JSON.stringify(shown.sections), same = was === JSON.stringify(sections);
      const first = front === null;
      if (front === "schematic" && same) {
        if (shown.at !== at) {
          shown.at = at;
          draw();
        }
        return;
      }
      finish?.();
      recall();
      let from = $("widgets");
      if (front === "schematic") {  // the drawing goes with the panel that leaves
        from = make("div", "carriage leaving");
        const drawing = make("div", "face"), old = shape("svg", { class: "pipes" }), lamps = make("div", "bulbs");
        old.append(...$("pipes").children);
        lamps.append(...$("bulbs").children);
        for (const name of ["--b", "--t"]) lamps.style.setProperty(name, $("bulbs").style.getPropertyValue?.(name) ?? "");
        drawing.append(make("div", "steel"), old, lamps, make("i", "dusk"));
        from.append(drawing);
        dress(from);
        $("deep").append(from);
      }
      shown = { sections, at };
      states = [];
      worn = Math.random();
      mended = false;
      draw();
      swap("schematic", from, () => {
        if (from !== $("widgets")) from.remove();
        gone();
        if (!first && !STILL.matches) test();
      });
    }

    function swap(to, from, done = () => {}) {
      finish?.();
      const first = front === null;
      front = to;
      if (first || STILL.matches || CRAMPED.matches || !sizes) {
        rest();
        done();
      } else move(from, $(to), done);
    }

    $("cables").width = 1350;
    $("cables").height = 1800;
    dress($("widgets"));
    dress($("schematic"));
    new ResizeObserver(measure).observe(bay);
    return { widgets, schematic, light, measure };
  }

  return { on };
})();
