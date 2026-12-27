// The hologram over the holo pad: a group's picture, or its name, drawn as light.
// Nothing here is sent or kept. page.js says what to show.
"use strict";

const Hologram = (() => {
  // The pad's picture is 900 x 389, and the canvas stands on its bottom edge. The
  // light comes from the ring on it, an ellipse.
  const WIDE = 900, TALL = 960, RING = { x: 450, y: 723, rx: 322, ry: 117 };
  const FOOT = 593;                    // a picture floats just above the back of the ring
  const ROOM = { wide: 600, tall: 500 };
  const NAME = { tall: 400, lift: 100, biggest: 120, smallest: 34 };
  const MARGIN = 60;                   // room for a line to slip sideways
  const EVERY_MS = 55;
  const calm = matchMedia("(prefers-reduced-motion: reduce)");
  const some = (most) => Math.random() * most;
  const either = (most) => (Math.random() - 0.5) * most;

  function sheet(wide, tall) {
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(wide));
    canvas.height = Math.max(1, Math.round(tall));
    return canvas;
  }

  // -- what is shown ------------------------------------------------------ //

  // The picture without its empty border, so it floats where it should.
  function trimmed(image) {
    const scale = Math.min(1, 1000 / Math.max(image.naturalWidth, image.naturalHeight));
    const all = sheet(image.naturalWidth * scale, image.naturalHeight * scale);
    const pen = all.getContext("2d", { willReadFrequently: true });
    pen.drawImage(image, 0, 0, all.width, all.height);
    const dots = pen.getImageData(0, 0, all.width, all.height).data;
    let left = all.width, top = all.height, right = -1, bottom = -1;
    for (let y = 0; y < all.height; y++) {
      for (let x = 0; x < all.width; x++) {
        if (dots[(y * all.width + x) * 4 + 3] < 13) continue;
        left = Math.min(left, x); right = Math.max(right, x);
        top = Math.min(top, y); bottom = Math.max(bottom, y);
      }
    }
    if (right < 0) return null;  // there is nothing to see in it
    const cut = sheet(right - left + 1, bottom - top + 1);
    cut.getContext("2d").drawImage(all, -left, -top);
    return cut;
  }

  function lines(pen, name, wide) {
    const found = [];
    let line = "";
    for (const word of name.split(/(?<=[\s._/-])/)) {
      if (line && pen.measureText((line + word).trimEnd()).width > wide) { found.push(line); line = ""; }
      for (const letter of word) {  // a word can be longer than a line
        if (line && pen.measureText(line + letter.trimEnd()).width > wide) { found.push(line); line = ""; }
        line += letter;
      }
    }
    return [...found, line].map((one) => one.trim()).filter(Boolean);
  }

  function written(name) {
    const pen = sheet(1, 1).getContext("2d");
    let size = NAME.biggest, found;
    for (;; size -= 4) {
      pen.font = `700 ${size}px Consolas, monospace`;
      found = lines(pen, name, ROOM.wide - 10);
      if (size <= NAME.smallest) break;
      const most = size > 60 ? 1 : 3;  // smaller on one line beats big on several
      if (found.length <= most && found.length * size * 1.2 <= NAME.tall) break;
    }
    found = found.slice(0, Math.floor(NAME.tall / (size * 1.2)));
    const canvas = sheet(ROOM.wide, found.length * size * 1.2);
    const ink = canvas.getContext("2d");
    ink.font = `700 ${size}px Consolas, monospace`;
    ink.textAlign = "center"; ink.textBaseline = "middle"; ink.fillStyle = "#ccc";
    found.forEach((line, at) => ink.fillText(line, ROOM.wide / 2, (at + 0.5) * size * 1.2));
    return canvas;
  }

  // Any picture as light: its dark parts thin and deep blue, its bright parts and
  // its edges nearly white.
  function asLight(source, wide, tall) {
    const light = sheet(wide, tall), pen = light.getContext("2d", { willReadFrequently: true });
    wide = light.width; tall = light.height;
    pen.drawImage(source, 0, 0, wide, tall);
    const picture = pen.getImageData(0, 0, wide, tall), dots = picture.data;
    const grey = new Float32Array(wide * tall), solid = [];
    for (let i = 0; i < grey.length; i++) {
      const shown = dots[i * 4 + 3] / 255;
      grey[i] = shown * (0.3 * dots[i * 4] + 0.59 * dots[i * 4 + 1] + 0.11 * dots[i * 4 + 2]) / 255;
      if (shown > 0.9 && i % 7 === 0) solid.push(grey[i]);
    }
    solid.sort((a, b) => a - b);
    const low = solid[Math.floor(solid.length * 0.03)] ?? 0;
    const high = solid[Math.floor(solid.length * 0.97)] ?? 1;
    const plain = high - low < 0.15;  // one colour all over, like a name: all of it bright
    const at = (x, y) => grey[Math.min(tall - 1, Math.max(0, y)) * wide + Math.min(wide - 1, Math.max(0, x))];
    for (let y = 0; y < tall; y++) {
      for (let x = 0; x < wide; x++) {
        const i = y * wide + x, shown = dots[i * 4 + 3] / 255;
        if (!shown) continue;
        const flat = plain ? 1.5 : Math.min(1, Math.max(0, (grey[i] / shown - low) / (high - low)));
        const edge = Math.min(1, 1.5 * Math.hypot(at(x + 2, y) - at(x - 2, y), at(x, y + 2) - at(x, y - 2)));
        const bright = Math.min(1, 0.1 + 0.42 * flat + 0.75 * edge);
        dots[i * 4] = 20 + 215 * bright ** 2.1;
        dots[i * 4 + 1] = 85 + 165 * bright;
        dots[i * 4 + 2] = 225 + 30 * bright;
        dots[i * 4 + 3] = 255 * shown * (0.24 + 0.76 * bright);
      }
    }
    pen.putImageData(picture, 0, 0);
    return light;
  }

  // -- the light it stands in --------------------------------------------- //

  function spot(pen, y, rx, ry, colours) {
    const fade = pen.createRadialGradient(0, 0, 0, 0, 0, 1);
    for (const [at, colour] of colours) fade.addColorStop(at, colour);
    pen.save();
    pen.translate(RING.x, y);
    pen.scale(rx, ry);
    pen.fillStyle = fade;
    pen.fillRect(-1, -1, 2, 2);
    pen.restore();
  }

  function spill() {  // blue over the pad and up into the air
    const canvas = sheet(WIDE, TALL), pen = canvas.getContext("2d");
    pen.globalCompositeOperation = "lighter";
    spot(pen, RING.y - 60, 450, 330, [[0, "#2f7dffa0"], [0.45, "#2a6cff48"], [1, "#2a6cff00"]]);
    spot(pen, RING.y, RING.rx * 1.06, RING.ry * 1.06,
      [[0, "#9fc4ffc0"], [0.4, "#6ea6ff90"], [0.8, "#3f86ff60"], [1, "#3f86ff00"]]);
    return canvas;
  }

  function hotMiddle() {  // where the light comes out, nearly white
    const canvas = sheet(WIDE, TALL), pen = canvas.getContext("2d");
    for (const [y, rx, ry, much] of [[RING.y, 250, 90, 0.8], [RING.y - 34, 120, 105, 0.7]]) {
      spot(pen, y, rx, ry, [
        [0, `rgba(240, 247, 255, ${much})`], [0.3, `rgba(190, 218, 255, ${much * 0.72})`],
        [0.65, `rgba(110, 165, 255, ${much * 0.28})`], [1, "rgba(80, 140, 255, 0)"]]);
    }
    return canvas;
  }

  // Light going from the middle of the pad up into the picture, in the picture's shape.
  function streams(light, left, top) {
    const sharp = sheet(WIDE, TALL), pen = sharp.getContext("2d"), many = 46;
    pen.globalCompositeOperation = "lighter";
    for (let n = 1; n <= many; n++) {
      const scale = 1 - 0.8 * n / many;
      pen.globalAlpha = 0.055 * (1 - 0.55 * n / many);
      pen.drawImage(light, RING.x + (left - RING.x) * scale, RING.y + (top - RING.y) * scale,
        light.width * scale, light.height * scale);
    }
    const soft = sheet(WIDE, TALL), brush = soft.getContext("2d");
    brush.filter = "blur(2px)";
    brush.drawImage(sharp, 0, 0);
    return soft;
  }

  // The light standing on the ring is a wall all the way round, front and back, so its
  // foot follows the whole ellipse. It is drawn small and stretched, which softens it.
  const wall = sheet(WIDE / 4, TALL / 4);
  const wallPen = wall.getContext("2d"), wallPicture = wallPen.createImageData(wall.width, wall.height);
  const ripple = (angle, seconds) => 0.5 + 0.2 * Math.sin(angle * 9 + seconds * 0.7)
    + 0.16 * Math.sin(angle * 23 - seconds * 1.1) + 0.14 * Math.sin(angle * 41 + seconds * 1.9);

  function drawWall(seconds) {
    const dots = wallPicture.data, step = WIDE / wall.width, height = 640;
    for (let x = 0; x < wall.width; x++) {
      const across = ((x + 0.5) * step - RING.x) / RING.rx, inside = Math.max(0, 1 - across * across);
      const depth = Math.sqrt(inside), angle = Math.asin(Math.max(-1, Math.min(1, across)));
      const thick = Math.min(1, inside * 9) * (0.3 + 0.3 / (depth + 0.32));  // most at the sides
      const sides = [[RING.y + RING.ry * depth, thick * ripple(angle, seconds)],
        [RING.y - RING.ry * depth, thick * ripple(Math.PI - angle, seconds)]];
      for (let y = 0; y < wall.height; y++) {
        let much = 0;
        for (const [foot, light] of sides) {
          const up = (foot - (y + 0.5) * step) / height;
          if (up > 0 && up < 1) much += light * (1 - up) ** 3 * Math.min(1, up * 40);
        }
        const i = (y * wall.width + x) * 4;
        dots[i] = 60 + 110 * much; dots[i + 1] = 150 + 70 * much; dots[i + 2] = 255;
        dots[i + 3] = 255 * Math.min(0.8, much * 0.62);
      }
    }
    wallPen.putImageData(wallPicture, 0, 0);
  }

  function noise() {  // short dashes, as on a worn tape
    const canvas = sheet(256, 256), pen = canvas.getContext("2d"), picture = pen.createImageData(256, 256);
    let much = 0;
    for (let i = 0; i < 256 * 256; i++) {
      if (i % 3 === 0 || Math.random() < 0.3) much = Math.random();
      picture.data.set([170, 215, 255, much > 0.62 ? 255 * (much - 0.5) : 0], i * 4);
    }
    pen.putImageData(picture, 0, 0);
    return canvas;
  }

  function speckle(pen, dashes, wide, tall) {  // noise() over a whole picture, somewhere new each time
    for (let y = -some(256); y < tall; y += 512) {
      for (let x = -some(256); x < wide; x += 768) pen.drawImage(dashes, x, y, 768, 512);
    }
  }

  // The lines a picture made of light is shown in. Each lands a little to one side. Now and
  // then a band of them tears, and a dark bar rolls down through it. Make one for each canvas
  // and ask it once a frame: it remembers what is going on. For each line it gives where it is,
  // how far aside, how bright, and whether it drops out. `lit` and `gap` are how high a line
  // and the dark gap under it are.
  // `dot` is how many of the picture's dots go across one of the page's pixels. The numbers
  // here are for the library's picture: `size` is how much bigger to make them, and `spread`
  // how much taller still the tear and the bar are.
  function scanLines() {
    const slip = [];
    let tear = 0, tearFor = 0;
    return ({ tall, seconds, dot, size = 1, spread = 1 }) => {
      const moving = !calm.matches, reach = 34 * size * spread;
      if (moving && tearFor <= 0 && Math.random() < 0.028) { tear = some(tall); tearFor = 2 + some(5); }
      const push = either(Math.min(110 * size, tall * 0.3)), bar = (seconds * 0.16 % 1.4 - 0.2) * tall;
      // Lines three dots of the screen apart: any closer and they blur into thick bars.
      const pitch = Math.max(4, Math.ceil(3 * dot / devicePixelRatio)), gap = Math.max(1, Math.round(pitch * 0.3));
      const lines = [];
      for (let y = 0, at = 0; y < tall; y += pitch, at++) {
        let aside = 0, bright = 1, dropped = false;
        if (moving) {
          slip[at] = (slip[at] ?? 0) * 0.4 + either(3.2 * size);
          aside = slip[at] + 2.2 * size * Math.sin(y / size * 0.045 + seconds * 5);
          const near = Math.abs(y - tear);
          if (tearFor > 0 && near < reach) aside += push * (1 - near / reach) + either(16 * size);
          bright = Math.min(1, 0.5 + Math.abs(y - bar) / (92 * size * spread)) * (0.86 + some(0.14));
          dropped = tall > 200 && Math.random() < 0.008;
        }
        lines.push({ y, aside, bright, dropped });
      }
      tearFor--;
      return { lit: pitch - gap, gap, lines };
    };
  }

  // -- putting it together ------------------------------------------------ //

  function on(canvas) {
    canvas.width = WIDE;
    canvas.height = TALL;
    const pen = canvas.getContext("2d");
    const kept = { spill: spill(), hot: hotMiddle(), noise: noise() };
    let shown = null;    // the picture as light, and where it goes
    let since = 0;       // when it came on
    let timer = 0;
    let dip = 0;
    const scan = scanLines();

    function lay(seconds) {
      const { light, frame } = shown, ink = frame.getContext("2d"), tall = light.height;
      const { lit, gap, lines } = scan({ tall, seconds, dot: WIDE / canvas.clientWidth });
      ink.globalCompositeOperation = "source-over";
      ink.clearRect(0, 0, frame.width, tall);
      for (const { y, aside, bright, dropped } of lines) {
        if (dropped) continue;
        ink.globalAlpha = bright;
        ink.drawImage(light, 0, y, light.width, lit, MARGIN + aside, y, light.width, lit);
        ink.globalAlpha = bright * 0.3;  // the dark gap between two lines still shows a little
        ink.drawImage(light, 0, y + lit, light.width, gap, MARGIN + aside, y + lit, light.width, gap);
      }
      ink.globalAlpha = 0.5;
      ink.globalCompositeOperation = "source-atop";
      speckle(ink, kept.noise, frame.width, tall);
    }

    function comingOn(now) {  // it flickers on
      const gone = (now - since) / 500;
      return calm.matches || gone >= 1 ? 1 : [0.1, 0.8, 0.15, 1, 0.35, 0.9][Math.floor(gone * 6)];
    }

    function draw() {
      if (!canvas.clientWidth) return;  // a small window has no pad
      const now = performance.now(), seconds = calm.matches ? 1.7 : now / 1000;
      dip = calm.matches ? 0 : Math.random() < 0.035 ? 0.45 : dip * 0.5;
      const steady = 1 - dip - (calm.matches ? 0 : some(0.07));
      const put = (picture, much, x = 0, y = 0) => { pen.globalAlpha = much; pen.drawImage(picture, x, y); };
      drawWall(seconds);
      pen.globalCompositeOperation = "source-over";
      pen.clearRect(0, 0, WIDE, TALL);
      pen.globalAlpha = 0.75 * steady;
      pen.drawImage(wall, 0, 0, WIDE, TALL);
      pen.globalCompositeOperation = "lighter";
      put(kept.spill, 0.8 * steady);
      const much = shown ? steady * comingOn(now) : 0;
      if (shown) put(shown.streams, 0.85 * much, calm.matches ? 0 : either(3));
      pen.globalCompositeOperation = "source-over";
      put(kept.hot, 0.92 * steady);
      pen.globalCompositeOperation = "lighter";
      if (shown) {
        lay(seconds);
        const left = shown.left - MARGIN;
        pen.filter = "blur(18px)";
        put(shown.frame, 0.8 * much, left, shown.top);
        pen.filter = "none";
        put(shown.frame, 0.16 * much, left - 9, shown.top);  // a ghost of it
        put(shown.frame, 0.92 * much, left, shown.top);
      }
      pen.fillStyle = "#bfe4ff";
      for (let n = 0; n < (calm.matches ? 0 : 44); n++) {  // static in the light itself
        const up = Math.random();
        pen.globalAlpha = 0.4 * (1 - up) * Math.random();
        pen.fillRect(RING.x + either(1.8 * RING.rx), RING.y - 20 - up * 520, 4 + some(34), 2);
      }
      pen.globalAlpha = 1;
    }

    function run() {
      canvas.hidden = false;
      clearInterval(timer);
      timer = calm.matches ? 0 : setInterval(draw, EVERY_MS);
      draw();
    }

    calm.addEventListener("change", () => { if (!canvas.hidden) run(); });
    addEventListener("resize", () => { if (!canvas.hidden && calm.matches) draw(); });

    return {
      off() {
        clearInterval(timer);
        canvas.hidden = true;
        shown = null;
      },
      empty() {  // the light alone, before something shows in it
        shown = null;
        run();
      },
      // `image` has loaded. Without one, or if it is blank, the name stands in for it.
      // Says whether the picture is what shows.
      show(image, name) {
        const picture = image ? trimmed(image) : null, source = picture ?? written(name);
        const scale = Math.min(ROOM.wide / source.width, ROOM.tall / source.height);
        const light = asLight(source, source.width * scale, source.height * scale);
        const left = Math.round((WIDE - light.width) / 2);
        const top = FOOT - (picture ? 0 : NAME.lift) - light.height;
        if (!shown) since = performance.now();
        shown = { light, left, top, frame: sheet(light.width + 2 * MARGIN, light.height), streams: streams(light, left, top) };
        run();
        return picture !== null;
      },
    };
  }

  return { on, sheet, asLight, noise, speckle, scanLines };  // droidhologram.js uses all but the first
})();
