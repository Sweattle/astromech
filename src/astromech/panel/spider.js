// SP-1D3R, or Spider: the repair droid that lives behind the hazard plate, under the Run port.
// It is only for fun. bay.js sends it to the burnt bulb.
//
// It is a flat puppet. parts/spider.webp has its twenty pieces, and each turns about its own
// joint. A foot stays where it was put down while the body moves, and the leg bends to reach it.
"use strict";

const PanelSpider = (() => {
  const $ = (id) => document.getElementById(id);

  // Each piece: where it is in the file and its size there, then where it goes in the whole
  // picture. That is SHRUNK times as big, 1254 across, and has the nose at the top.
  const PIECES = {
    chassis: [0, 0, 182, 234, 401, 332], eye: [0, 418, 69, 78, 542, 305],
    frontUpperL: [106, 236, 99, 123, 200, 249], frontUpperR: [207, 236, 99, 123, 809, 249],
    frontLowerL: [184, 0, 117, 218, 20, 82], frontLowerR: [303, 0, 117, 218, 943, 82],
    frontFootL: [467, 418, 51, 48, 250, 18], frontFootR: [0, 498, 51, 48, 880, 18],
    rearUpperL: [308, 236, 104, 94, 218, 689], rearUpperR: [414, 236, 104, 93, 779, 690],
    rearLowerL: [422, 0, 104, 181, 51, 689], rearLowerR: [0, 236, 104, 180, 946, 690],
    rearFootL: [229, 418, 46, 57, 61, 1100], rearFootR: [277, 418, 47, 57, 1079, 1100],
    shoulderL: [326, 418, 26, 57, 461, 326], shoulderR: [396, 418, 27, 57, 732, 326],
    elbowL: [354, 418, 40, 57, 426, 237], elbowR: [425, 418, 40, 57, 732, 237],
    claw: [71, 418, 76, 77, 426, 98], torch: [149, 418, 78, 72, 638, 111],
  };
  const SHRUNK = 2.5;
  // Its joints, in the whole picture. The right side is the left's mirror image.
  const MIDDLE = [627, 600], EYE = [627, 419], NOZZLE = [644, 124];
  const mirrored = ([x, y], right, across = 1255) => right ? [across - x, y] : [x, y];
  // Two legs that are across from each other step together.
  const LEGS = [["front", 0, 0], ["rear", 1, 0], ["front", 1, 1], ["rear", 0, 1]].map(([end, right, pair]) => {
    const [hip, knee, ankle] = (end === "front" ? [[425, 508], [232, 295], [290, 88]] : [[455, 760], [272, 876], [90, 1139]])
      .map((joint) => mirrored(joint, right));
    const thigh = Math.hypot(knee[0] - hip[0], knee[1] - hip[1]), shin = Math.hypot(ankle[0] - knee[0], ankle[1] - knee[1]);
    const cross = (ankle[0] - hip[0]) * (knee[1] - hip[1]) - (ankle[1] - hip[1]) * (knee[0] - hip[0]);
    return { end, side: right ? "R" : "L", pair, hip, knee, ankle, thigh, shin, bend: Math.sign(cross) };
  });
  // How far each arm joint turns, folded up to walk and held out to work: shoulder, elbow, wrist
  const FOLDED = [-0.5, 0.75, 1.15], OUT = [0.12, -0.05, 0];

  const STEP = 0.085;   // how many seconds a foot is off the panel
  const PACE = 330;     // pixels a second, in a dash
  const SIZE = 0.00215; // how big it is for a bulb one pixel wide

  // Inside the hatch, in pixels: how far the eye is above the panel, how thick the plate is, how far
  // below it the machinery is, and how far down the loose cables hang. Spider only goes DIVE down:
  // by then the lid hides it.
  const ABOVE = 300, PLATE = 50, FLOOR = 170, CABLES = 110, DIVE = 80;

  // Where each chirp is in its sound, and how long it lasts, in seconds
  const CHIRPS = [[0.62, 0.83], [2.52, 0.78], [4.37, 1.33], [6.67, 1.18]];

  const angle = ([x, y], [toX, toY]) => Math.atan2(toY - y, toX - x);
  const turned = ([x, y], by) => [x * Math.cos(by) - y * Math.sin(by), x * Math.sin(by) + y * Math.cos(by)];
  const around = (by) => by - Math.PI * 2 * Math.round(by / (Math.PI * 2));  // the short way round
  const between = (from, to, share) => from + (to - from) * share;
  const ease = (share) => share * share * (3 - 2 * share);
  const some = (least, most) => least + Math.random() * (most - least);

  function on({ play, weld }) {
    const canvas = $("spider"), hatch = $("hazard"), pen = canvas.getContext("2d"), picture = new Image(), room = new Image();
    let frame = 0, last = 0, now = 0, passed = 0;
    let doing = null;   // what it does next, a frame at a time
    let bug = null, sparks = [], hole = null;

    // Where something that is this far down the hatch looks to be, how much smaller, and how far down
    // it is. On the panel itself, nothing changes.
    function seen([x, y, down = 0]) {
      const by = ABOVE / (ABOVE + down), overX = hole.left + hole.width / 2, overY = hole.top + 10;
      return [overX + (x - overX) * by, overY + (y - overY) * by, by, down];
    }

    // -- how it moves ------------------------------------------------------ //

    // It chirps to itself as it goes, one chirp at a time.
    function chirp() {
      if (now < bug.quiet) return;
      const [from, lasts] = CHIRPS[Math.floor(Math.random() * CHIRPS.length)];
      play("chirp", 1, from, lasts);
      bug.quiet = now + lasts + some(0.25, 0.7);
    }

    function* wait(seconds, during = () => {}) {
      for (let gone = 0; gone < seconds; gone += passed) {
        during(Math.min(1, gone / seconds));
        yield;
      }
      during(1);
    }

    const look = (at) => { bug.look = at; };
    const glance = (by) => { bug.look = null; bug.eyeTo = by; };

    // It goes in nervous little dashes, and looks about whenever it stops.
    function* scurry(route, pace, calm = false, stops = true) {
      let dash = some(0.3, 0.6), rest = 0;
      for (const [at, [x, y]] of route.entries()) {
        const close = stops && at === route.length - 1 ? 2 : 26;
        for (;;) {
          const far = Math.hypot(x - bug.x, y - bug.y);
          if (far < close) break;
          const way = [(x - bug.x) / far, (y - bug.y) / far];
          let fast = Math.min(pace, close === 2 ? 30 + far * 7 : pace);
          if (rest > 0) {
            rest -= passed;
            fast = 0;
            if (rest <= 0) dash = some(0.25, 0.65);
          } else if ((dash -= passed) <= 0 && far > 60 && !calm) {
            rest = some(0.09, 0.24);
            glance(some(-0.9, 0.9));
          } else if (far > 40) glance(Math.sin(now * 5) * 0.16);
          const catches = 1 - Math.exp(-passed * 16);
          bug.vx += (way[0] * fast - bug.vx) * catches;
          bug.vy += (way[1] * fast - bug.vy) * catches;
          bug.x += bug.vx * passed * bug.slow;
          bug.y += bug.vy * passed * bug.slow;
          chirp();
          if (far > 14) turn(Math.atan2(way[1], way[0]) + Math.PI / 2, 9);
          yield;
        }
      }
      bug.vx = bug.vy = 0;
    }

    function turn(to, quick) {
      const by = around(to - bug.turn), most = quick * passed;
      bug.turn += Math.abs(by) < most ? by : Math.sign(by) * most;
      return Math.abs(by) < 0.02;
    }

    function* face([x, y]) {
      while (!turn(Math.atan2(y - bug.y, x - bug.x) + Math.PI / 2, 6)) yield;
    }

    // Where a point of the body is, this far across the panel from its middle. As it climbs, one end
    // of it is further down than the other.
    function lean([x, y]) {
      const ahead = turned([0, -1], bug.turn), far = x * ahead[0] + y * ahead[1], short = far * (1 - Math.cos(bug.pitch));
      return [bug.x + x - ahead[0] * short, bug.y + y - ahead[1] * short, Math.max(0, Math.min(DIVE, bug.down + far * Math.sin(bug.pitch)))];
    }

    // Where a foot goes: on the panel, or on the way down behind the lid
    function home(leg, spread) {
      const to = lean(turned([(leg.ankle[0] - MIDDLE[0]) * spread * bug.size, (leg.ankle[1] - MIDDLE[1]) * spread * bug.size], bug.turn));
      if (!bug.inside || to[1] < hole.top + 2) return [to[0], to[1], 0];
      const edge = hole.width / 2 - 14, middle = hole.left + hole.width / 2;
      return [Math.max(middle - edge, Math.min(middle + edge, to[0])), to[1], Math.max(to[2], Math.min(DIVE, (to[1] - hole.top) * 1.1))];
    }

    const along = (from, to, share) => from.map((one, at) => between(one, to[at], share));

    function moveFeet() {
      const feet = bug.feet, lead = 0.075;
      for (const foot of feet) {
        const [x, y, down] = home(foot.leg, bug.spread);
        foot.to = [x + bug.vx * lead * bug.slow, y + bug.vy * lead * bug.slow, down];
        foot.off = Math.hypot(...foot.to.map((to, at) => to - foot.at[at]));
      }
      const still = Math.hypot(bug.vx, bug.vy) < 12, far = still ? 3 : 58 * bug.size;
      for (const pair of [0, 1]) {
        const these = feet.filter(({ leg }) => leg.pair === pair), others = feet.filter(({ leg }) => leg.pair !== pair);
        if (others.some((foot) => foot.up !== null) || these.some((foot) => foot.up !== null)) continue;
        if (these.every((foot) => foot.off < far)) continue;
        for (const foot of these) Object.assign(foot, { up: 0, from: foot.at });
      }
      for (const foot of feet) {
        if (foot.up === null) continue;
        foot.up = Math.min(1, foot.up + passed / STEP);
        const share = ease(foot.up);
        foot.at = along(foot.from, foot.to, share);
        foot.turn += around(bug.turn - foot.turn) * share;
        if (foot.up < 1) continue;
        foot.up = null;
        if (foot.leg.end === "front") play("tick", some(0.9, 1.12));  // the pair lands together
      }
    }

    // It noses over the lip and walks on down behind the lid. Coming out is the same the other way.
    function climb() {
      const over = 105, share = bug.inside ? Math.max(0, Math.min(1, (bug.y - hole.top + 12) / over)) : 0;
      const steep = DIVE * 6 * share * (1 - share) / over;
      bug.down = DIVE * ease(share);
      bug.pitch = Math.min(1.12, Math.atan(steep)) * -Math.cos(bug.turn);
      bug.slow = Math.max(0.3, 1 / Math.hypot(1, steep));
    }

    // -- the errand -------------------------------------------------------- //

    function* errand({ bulb, route, mended }) {
      const [first, ...onward] = route;
      const inside = [bug.x, bug.y];
      hatch.classList.add("open");
      play("servo", 1.3);
      yield* wait(0.5);

      // It peeps out from behind the lid, looks about, and climbs out over the top lip
      const { x: middle } = bug;
      yield* scurry([[middle, hole.top + 46]], PACE * 0.42, true);
      yield* wait(0.26, () => glance(0.8));
      yield* wait(0.3, () => glance(-0.8));
      yield* wait(0.14, () => glance(0));
      yield* scurry([first], PACE * 0.5, true);
      bug.inside = false;
      bug.spread = 0.9;
      yield* wait(0.2, () => glance(-0.8));
      yield* wait(0.18, () => glance(0.7));
      yield* scurry(onward, PACE);

      // It finds the bulb, thinks about it, and takes hold of the panel
      look(bulb);
      yield* face(bulb);
      yield* wait(0.45);
      bug.beam = 1;
      yield* wait(0.3);
      for (const foot of bug.feet) {
        const to = home(foot.leg, 1.0);
        Object.assign(foot, { up: 0, from: foot.at, to });
        bug.braced = true;
        while (foot.up !== null) {
          foot.up = Math.min(1, foot.up + passed / 0.1);
          foot.at = along(foot.from, to, ease(foot.up));
          foot.turn = bug.turn;
          if (foot.up === 1) foot.up = null;
          yield;
        }
        play("tick", 0.85);
        yield* wait(0.05);
      }
      yield* wait(0.2, (share) => { bug.height = 1 - 0.06 * ease(share); });
      play("servo", 2.1);
      yield* wait(0.35, (share) => { bug.arms = ease(share); });

      // The repair, in three goes, and the last is the longest
      for (const [seconds, many] of [[0.4, 150], [0.55, 210], [1.0, 340]]) {
        let due = 0;
        weld(seconds);
        yield* wait(seconds, () => {
          bug.torch = some(0.6, 1);
          bug.shake = 1;
          for (due += many * passed; due >= 1; due--) spark();
        });
        bug.torch = bug.shake = 0;
        if (seconds < 1) yield* wait(0.16);
      }
      for (let count = 0; count < 90; count++) spark(1.6);
      play("clamp", 1.5);
      mended();

      // It looks its work over, first from one side and then from the other
      yield* wait(0.35, (share) => { bug.arms = 1 - 0.55 * ease(share); });
      bug.look = null;
      const { x: atX, y: atY, turn: was } = bug, ahead = turned([0, -5], was);
      for (const side of [-1, 1]) {
        const { eyeTo, turn: from } = bug;
        yield* wait(0.42, (share) => {
          const by = ease(Math.min(1, share * 2));
          glance(between(eyeTo, side * 0.55, by));
          bug.turn = between(from, was + side * 0.16, by);
          [bug.x, bug.y] = [atX + ahead[0] * by, atY + ahead[1] * by];
        });
      }
      yield* wait(0.36, (share) => { bug.turn = was + Math.sin(share * Math.PI * 6) * 0.07; glance(0); });  // pleased with it
      bug.beam = 0;
      yield* wait(0.18, (share) => { bug.arms = 0.45 * (1 - share); bug.height = between(0.94, 1, share); });

      bug.braced = false;
      yield* scurry([first], PACE * 1.2);
      // It lines up above the hatch, has a last look round, and walks down in behind the lid
      bug.spread = 0.8;
      yield* face(inside);
      bug.inside = true;
      yield* wait(0.26, () => glance(-1.1));
      yield* wait(0.08, () => glance(0));
      bug.spread = 0.72;
      yield* scurry([inside], PACE * 0.5, true, false);
      hatch.classList.remove("open");
      play("servo", 1.5);
      yield* wait(0.36);
      bug = null;
      play("clamp", 1.2);
      yield* wait(0.2);
    }

    function spark(hard = 1) {
      const [x, y] = tip(), way = some(0, Math.PI * 2), fast = some(40, 290) * hard;
      sparks.push({ x, y, vx: Math.cos(way) * fast, vy: Math.sin(way) * fast - 40, left: some(0.2, 0.75), all: 0.75, wide: some(0.7, 1.8) });
    }

    function moveSparks() {
      for (const one of sparks) {
        one.vy += 420 * passed;
        one.vx *= 1 - passed * 2.2;
        one.x += one.vx * passed;
        one.y += one.vy * passed;
        one.left -= passed;
      }
      sparks = sparks.filter((one) => one.left > 0);
    }

    // -- drawing ----------------------------------------------------------- //

    // Where a point of the whole picture is seen to be, for what is fixed to the body
    function place([x, y]) {
      const size = bug.size * bug.height;
      return seen(lean(turned([(x - MIDDLE[0]) * size, (y - MIDDLE[1]) * size], bug.turn)));
    }

    // Draws a piece with its joint at `at`, turned from how it is in the picture. What is part of the
    // body has no `size`, and is shorter to look at as the body tips.
    function piece(name, joint, at, by, size) {
      const [x, y, width, height, left, top] = PIECES[name], big = size ?? bug.size * bug.height * at[2];
      pen.save();
      pen.translate(at[0], at[1]);
      if (size === undefined) {
        pen.rotate(bug.turn);
        pen.scale(1, Math.cos(bug.pitch));
        pen.rotate(-bug.turn);
      }
      pen.rotate(by);
      pen.scale(big, big);
      pen.drawImage(picture, x, y, width, height, left - joint[0], top - joint[1], width * SHRUNK, height * SHRUNK);
      pen.restore();
    }

    // The thigh and shin bend so that the ankle is at the foot, or as near as they reach.
    function bones(foot) {
      const { leg } = foot, hip = place(leg.hip), at = seen(foot.at), down = (hip[3] + at[3]) / 2;
      const size = bug.size * (hip[2] + at[2]) / 2 * (1 - 0.12 * down / DIVE), thigh = leg.thigh * size, shin = leg.shin * size;
      const far = Math.max(Math.abs(thigh - shin) + 0.5, Math.min(thigh + shin - 0.2, Math.hypot(at[0] - hip[0], at[1] - hip[1])));
      const bend = Math.acos(Math.max(-1, Math.min(1, (thigh * thigh + far * far - shin * shin) / (2 * thigh * far))));
      const way = angle(hip, at), up = way + leg.bend * bend;
      const knee = [hip[0] + Math.cos(up) * thigh, hip[1] + Math.sin(up) * thigh];
      const ankle = [hip[0] + Math.cos(way) * far, hip[1] + Math.sin(way) * far];
      return { size, under: Math.min(hip[3], at[3]), hip, knee, ankle, thighBy: up - angle(leg.hip, leg.knee), shinBy: angle(knee, ankle) - angle(leg.knee, leg.ankle) };
    }

    // Where each of an arm's joints is, and how far each piece of it is turned
    function arm(right) {
      const across = 1259, side = right ? -1 : 1, [shoulder, elbow, wrist] = [[482, 443], [500, 352], [451, 263]].map((one) => mirrored(one, right, across));
      const shake = bug.shake * Math.sin(now * (right ? 71 : 53)) * 0.05, fidget = (1 - bug.arms) * Math.sin(now * (right ? 7 : 9)) * 0.05;
      const bends = FOLDED.map((folded, at) => side * (between(folded, OUT[at], bug.arms)) + shake + fidget);
      const size = bug.size * bug.height, joints = [[shoulder, turned([(shoulder[0] - MIDDLE[0]) * size, (shoulder[1] - MIDDLE[1]) * size], bug.turn), bug.turn + bends[0]]];
      for (const [at, next] of [elbow, wrist].entries()) {
        const [was, from, by] = joints[at], [dx, dy] = turned([(next[0] - was[0]) * size, (next[1] - was[1]) * size], by);
        joints.push([next, [from[0] + dx, from[1] + dy], by + bends[at + 1]]);
      }
      return joints;
    }

    function tip() {
      const [wrist, at, by] = arm(true)[2], size = bug.size * bug.height;
      const [x, y] = turned([(NOZZLE[0] - wrist[0]) * size, (NOZZLE[1] - wrist[1]) * size], by);
      return seen(lean([at[0] + x, at[1] + y]));
    }

    function shadow(far, soft) {  // canvas shadows take no notice of how the pen is turned or scaled
      const sharp = canvas.width / canvas.offsetWidth;
      Object.assign(pen, { shadowColor: far ? "#000000b0" : "#0000", shadowOffsetX: far * 0.6 * sharp, shadowOffsetY: far * sharp, shadowBlur: soft * sharp });
    }

    function glow([x, y], wide, colours) {
      const light = pen.createRadialGradient(x, y, 0, x, y, wide);
      colours.forEach((colour, at) => light.addColorStop(at / (colours.length - 1), colour));
      pen.fillStyle = light;
      pen.beginPath();
      pen.arc(x, y, wide, 0, 7);
      pen.fill();
    }

    // The gap in the plate, as far through it as this, and this much `over` its top and sides
    function gap(down, over = 0) {
      const [left, top] = seen([hole.left, hole.top, down]), [right, bottom] = seen([hole.left + hole.width, hole.top + hole.height, down]);
      pen.beginPath();
      pen.rect(left - over, top - over, right - left + over * 2, bottom - top + over);
      return [left, top, right, bottom];
    }

    // Draws a part whose highest end is this far down. The plate hides what is under it, but not what
    // reaches over its edge.
    function within(down, draws) {
      if (!bug.inside) {
        draws();
        return;
      }
      pen.save();
      gap(Math.max(0, Math.min(down, PLATE)), down < 1 ? 400 : 90 * (1 - Math.min(1, down / 30)));
      pen.clip();
      draws();
      pen.restore();
    }

    // What you see through the open hatch: the machinery a long way down, then the cut sides of the
    // plate, each lit from above.
    function drawInside() {
      const [left, top, right, bottom] = gap(PLATE), wide = right - left, high = bottom - top;
      pen.fillStyle = "#07080a";
      pen.fillRect(hole.left, hole.top, hole.width, hole.height);
      if (room.naturalWidth) pen.drawImage(room, 528, 372, 372, 372 * high / wide, left, top, wide, high);
      const outer = [[hole.left, hole.top], [hole.left + hole.width, hole.top], [hole.left + hole.width, hole.top + hole.height], [hole.left, hole.top + hole.height]];
      const inner = [[left, top], [right, top], [right, bottom], [left, bottom]];
      const sides = [["#0d0f11", "#050607"], ["#4a4f52", "#15181a"], ["#8b8c86", "#33373a"], ["#5b6063", "#191c1e"]];
      for (const [at, [near, far]] of sides.entries()) {
        const next = (at + 1) % 4, [from, to] = [outer[at], inner[at]], upright = at % 2;
        const steel = upright ? pen.createLinearGradient(from[0], 0, to[0], 0) : pen.createLinearGradient(0, from[1], 0, to[1]);
        steel.addColorStop(0, near);
        steel.addColorStop(1, far);
        pen.fillStyle = steel;
        pen.beginPath();
        for (const corner of [outer[at], outer[next], inner[next], inner[at]]) pen.lineTo(...corner);
        pen.fill();
      }
      pen.lineWidth = 1;
      pen.strokeStyle = "#c9c4b6a0";
      pen.strokeRect(hole.left + 0.5, hole.top + 0.5, hole.width - 1, hole.height - 1);
      pen.strokeStyle = "#000000d0";
      gap(PLATE);
      pen.stroke();
    }

    // The plate's shadow on what is under it, darkest beneath its edges
    function shade() {
      const [left, top, right, bottom] = gap(PLATE);
      pen.save();
      pen.clip();
      for (const [x, y, toX, toY] of [[0, top, 0, top + 26], [left, 0, left + 34, 0], [right, 0, right - 34, 0]]) falls(x, y, toX, toY);
      pen.restore();
    }

    // The lid's, on all that is behind it
    function shadeOfLid(dark) {
      const { left, top, width, height } = hole;
      pen.save();
      pen.beginPath();
      pen.rect(left, top, width, height);
      pen.clip();
      pen.globalAlpha = dark * 0.6;
      falls(0, top + height, 0, top + 8);
      pen.restore();
    }

    function falls(x, y, toX, toY) {
      const dark = pen.createLinearGradient(x, y, toX, toY);
      dark.addColorStop(0, "#020304e0");
      dark.addColorStop(1, "#02030400");
      pen.fillStyle = dark;
      pen.fillRect(hole.left, hole.top, hole.width, hole.height);
    }

    // Loose cables between the plate and the machinery. It climbs down past them, and goes under.
    function drawCables() {
      pen.save();
      gap(PLATE);
      pen.clip();
      const { left, top, width } = hole;
      for (const [colour, light, y, sag, wide] of [["#1b1d1f", "#6b7075", 60, 16, 9], ["#6d1c17", "#c9584a", 74, 9, 5.5], ["#8a6417", "#e2b24c", 46, 34, 4.5]]) {
        for (const [ink, thick, down, lift] of [["#00000080", wide + 3, FLOOR, 0], ["#050505", wide + 1.5, CABLES, 0], [colour, wide, CABLES, 0], [light, wide * 0.22, CABLES, wide * 0.24]]) {
          const from = seen([left - 40, top + y, down]), by = seen([left + width * 0.45, top + y + sag, down]), to = seen([left + width + 40, top + y - 4, down]);
          pen.strokeStyle = ink;
          pen.lineWidth = thick * from[2];
          pen.beginPath();
          pen.moveTo(from[0], from[1] - lift);
          pen.quadraticCurveTo(by[0], by[1] - lift, to[0], to[1] - lift);
          pen.stroke();
        }
      }
      pen.restore();
    }

    // Its lamps light what is below it, and its shadow draws in as it gets there.
    function drawBelow() {
      const near = bug.down / DIVE, [x, y, by] = seen([bug.x, bug.y, FLOOR]), wide = 330 * bug.size * by;
      const ahead = lean(turned([0, -330 * bug.size], bug.turn)), lit = seen([ahead[0], ahead[1], FLOOR]);
      within(PLATE, () => {
        pen.globalAlpha = 0.35 + 0.5 * near;
        glow([x + 5 * (1 - near), y + 4 + 12 * (1 - near)], wide * (1.7 - 0.5 * near), ["#000000e0", "#00000099", "#0000"]);
        pen.globalCompositeOperation = "lighter";
        pen.globalAlpha = near;
        glow(lit, 60, ["#ffb04a90", "#ff8a1e38", "#ff800000"]);
      });
    }

    function drawBug() {
      const legs = bug.feet.map((foot) => [foot, bones(foot)]), name = ({ leg }, part) => `${leg.end}${part}${leg.side}`;
      const high = 3 + (bug.height - 0.9) * 40;
      for (const [foot, { ankle, size, under }] of legs) {
        const up = foot.up === null ? 0 : Math.sin(foot.up * Math.PI);
        shadow(1.5 + up * 5, 2 + up * 3);
        within(under, () => piece(name(foot, "Foot"), foot.leg.ankle, ankle, foot.turn, size * (1 + up * 0.12)));
      }
      shadow(high, 4);
      for (const [foot, { knee, shinBy, size, under }] of legs) within(under, () => piece(name(foot, "Lower"), foot.leg.knee, knee, shinBy, size));
      for (const [foot, { hip, thighBy, size, under }] of legs) within(under, () => piece(name(foot, "Upper"), foot.leg.hip, hip, thighBy, size));
      within(bug.down - 330 * bug.size * Math.abs(Math.sin(bug.pitch)), drawBody);
    }

    function drawBody() {
      piece("chassis", MIDDLE, place(MIDDLE), bug.turn);
      shadow(2, 2);
      const eye = place(EYE), looks = bug.turn + bug.eye;
      piece("eye", EYE, eye, looks);
      for (const right of [false, true]) {
        const [shoulder, elbow, wrist] = arm(right).map(([joint, at, by]) => [joint, seen(lean(at)), by]);
        piece(right ? "torch" : "claw", ...wrist);
        piece(right ? "elbowR" : "elbowL", ...elbow);
        piece(right ? "shoulderR" : "shoulderL", ...shoulder);
      }
      shadow(0, 0);
      pen.globalCompositeOperation = "lighter";
      glow(eye, 95 * bug.size * eye[2], ["#ffb03a88", "#ff900000"]);
      if (bug.lit > 0.01) {  // the eye lights up what it looks at
        pen.save();
        pen.globalAlpha = bug.lit;
        pen.translate(eye[0], eye[1]);
        pen.rotate(looks - Math.PI / 2);
        const far = 560 * bug.size, beam = pen.createLinearGradient(0, 0, far, 0);
        for (const [at, colour] of [[0, "#ffbe5070"], [0.6, "#ffae3a30"], [1, "#ffa02000"]]) beam.addColorStop(at, colour);
        pen.fillStyle = beam;
        pen.beginPath();
        pen.moveTo(0, -30 * bug.size);
        pen.lineTo(far, -150 * bug.size);
        pen.lineTo(far, 150 * bug.size);
        pen.lineTo(0, 30 * bug.size);
        pen.fill();
        pen.restore();
      }
      if (bug.torch) {
        glow(tip(), 46 * bug.torch, ["#ffffff", "#a8dcffcc", "#4f9dff55", "#2060ff00"]);
        glow(tip(), 90 * bug.torch, ["#7fc0ff55", "#3070ff00"]);
      }
      pen.globalCompositeOperation = "source-over";
    }

    function drawSparks() {
      pen.globalCompositeOperation = "lighter";
      pen.lineCap = "round";
      for (const one of sparks) {
        const life = one.left / one.all, trail = 0.028;
        pen.strokeStyle = life > 0.55 ? "#fff3c8" : life > 0.28 ? "#ffb545" : "#f2601c";
        pen.globalAlpha = Math.min(1, life * 2.6);
        pen.lineWidth = one.wide;
        pen.beginPath();
        pen.moveTo(one.x, one.y);
        pen.lineTo(one.x - one.vx * trail, one.y - one.vy * trail);
        pen.stroke();
        glow([one.x, one.y], one.wide * 2.6, ["#ffa53a99", "#ff7a1a00"]);
      }
      pen.globalAlpha = 1;
      pen.globalCompositeOperation = "source-over";
    }

    function draw() {
      const sharp = canvas.width / canvas.offsetWidth;
      pen.setTransform(1, 0, 0, 1, 0, 0);
      pen.clearRect(0, 0, canvas.width, canvas.height);
      pen.setTransform(sharp, 0, 0, sharp, 0, 0);
      if (bug) {
        const near = bug.down / DIVE;
        drawInside();
        if (bug.down < CABLES) drawCables();
        shade();
        shadeOfLid(1 - near);
        if (bug.down > 0) drawBelow();
        drawBug();
        if (bug.down >= CABLES) drawCables();
        shadeOfLid(near);
      }
      drawSparks();
    }

    function step(stamp) {
      passed = Math.min(0.05, last ? (stamp - last) / 1000 : 0.016);  // a slow frame doesn't skip ahead
      last = stamp;
      now += passed;
      if (doing.next().done) {
        const { done } = doing;
        gone();
        done();
        return;
      }
      if (bug) {
        const at = bug.look && place(EYE);
        if (at) bug.eyeTo = Math.max(-1.3, Math.min(1.3, around(Math.atan2(bug.look[1] - at[1], bug.look[0] - at[0]) + Math.PI / 2 - bug.turn)));
        climb();
        bug.eye += (bug.eyeTo - bug.eye) * (1 - Math.exp(-passed * 22));
        bug.lit += (bug.beam * some(0.85, 1) - bug.lit) * (1 - Math.exp(-passed * 9));
        if (!bug.braced) moveFeet();
      }
      moveSparks();
      draw();
      frame = requestAnimationFrame(step);
    }

    // -- what the bay can ask for ------------------------------------------ //

    // Sends it to a bulb: where that is in the bay, and how wide. `mended` is told as it mends it,
    // and `done` once it is home.
    function send({ x, y, wide }, mended, done) {
      gone();
      if (picture.naturalWidth === 0) {  // its picture didn't come, or hasn't yet
        mended();
        done();
        return;
      }
      const bay = $("bay"), dock = $("dock"), sharp = Math.min(2, (devicePixelRatio || 1));
      canvas.width = canvas.offsetWidth * sharp;
      canvas.height = canvas.offsetHeight * sharp;
      const left = dock.offsetLeft + hatch.offsetLeft - canvas.offsetLeft, top = dock.offsetTop + hatch.offsetTop - canvas.offsetTop;
      hole = { left: left + 7, top: top + 7, width: 222, height: 74 };
      const bulb = [bay.offsetLeft - canvas.offsetLeft + x, bay.offsetTop - canvas.offsetTop + y];
      const size = wide * SIZE, middle = hole.left + hole.width / 2;
      // Straight up out of the hatch, then to where its torch reaches the bulb
      const route = [[middle, hole.top - 520 * size]];
      const [fromX, fromY] = route.at(-1), far = Math.hypot(bulb[0] - fromX, bulb[1] - fromY) || 1, reach = 455 * size;
      route.push([bulb[0] + (fromX - bulb[0]) / far * reach, bulb[1] + (fromY - bulb[1]) / far * reach]);

      bug = { x: middle, y: hole.top + hole.height + 50, vx: 0, vy: 0, turn: 0, size, height: 1, down: DIVE, pitch: 0, slow: 1, quiet: 0, spread: 0.72, inside: true, braced: false,
        eye: 0, eyeTo: 0, look: null, beam: 0, lit: 0, arms: 0, torch: 0, shake: 0, feet: [] };
      bug.feet = LEGS.map((leg) => ({ leg, at: home(leg, bug.spread), to: [0, 0], from: null, up: null, off: 0, turn: bug.turn }));
      doing = Object.assign(errand({ bulb, route, mended }), { done });
      last = 0;
      frame = requestAnimationFrame(step);
    }

    // Wherever it is, it is home again, and its hatch is shut.
    function gone() {
      cancelAnimationFrame(frame);
      doing = bug = null;
      sparks = [];
      hatch.classList.remove("open");
      pen.setTransform(1, 0, 0, 1, 0, 0);
      pen.clearRect(0, 0, canvas.width, canvas.height);
    }

    picture.src = "parts/spider.webp";
    room.src = "parts/droid-bay.webp";
    return { send, gone };
  }

  return { on };
})();
