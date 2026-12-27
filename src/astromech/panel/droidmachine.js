// The Droid hold's machinery, drawn in 3D: the keys, the medallion on its axle, and the two
// plates that ride up and down on hydraulic arms. droidhold.js moves invisible HTML parts,
// and this draws steel ones in the same places. It draws only when it is asked to.
"use strict";

const DroidMachine = (() => {
  // Lengths are in units of 1/450 of the hold's width. x goes right, y down and z towards you.
  // The opening is 410 x 271 of them, and its middle is 0, 0, 0.
  const WIDE = 450, OPENING = { wide: 410, tall: 271 };
  const SHARPEST = 860;  // pixels across. More can't be seen, and costs time
  const SHADOWS = 1024;
  const IRON = [0.24, 0.25, 0.26], BLACK = [0.065, 0.066, 0.069], BRONZE = [0.55, 0.44, 0.32];
  const ALLOY = [0.64, 0.6, 0.54], CHROME = [0.79, 0.78, 0.74], WHITE = [1, 1, 1];
  const WORLD = new DOMMatrix();

  const VERTEX = `#version 300 es
    layout(location=0) in vec3 position;
    layout(location=1) in vec3 normal;
    layout(location=2) in vec2 uv;
    uniform mat4 model;
    uniform bool depthPass;
    out vec3 point, axis, shadowCoord;
    out vec2 tex;
    void main() {
      vec3 p = (model * vec4(position, 1.)).xyz;
      point = p;
      axis = mat3(model) * normal;
      tex = uv;
      // Parallel rays from a soft light overhead. Both passes use them.
      vec3 lightClip = vec3((p.xy + p.z * vec2(.43, .61)) / vec2(300., 285.), -p.z / 420.);
      shadowCoord = lightClip * .5 + .5;
      float w = 1. - p.z / 1050.;
      gl_Position = depthPass ? vec4(lightClip, 1.)
        : vec4(p.x / 205., -(p.y + .146 * p.z) / 135.5, -p.z / 470., w);
    }`;

  const FRAGMENT = `#version 300 es
    precision highp float;
    precision highp sampler2DShadow;
    in vec3 point, axis, shadowCoord;
    in vec2 tex;
    uniform sampler2D paint;
    uniform sampler2DShadow shadowMap;
    uniform vec3 color;
    uniform float gloss, emission, optic;
    uniform bool depthPass;
    out vec4 pixel;
    void main() {
      vec4 ink = texture(paint, tex);
      if (ink.a < .4) discard;
      if (depthPass) { pixel = vec4(1.); return; }
      vec3 n = normalize(axis), light = normalize(vec3(-.43, -.61, 1.));
      vec3 view = normalize(vec3(0., -153., 1050.) - point);
      float diffuse = max(0., dot(n, light));
      float shade = 0.;
      float spread = .0012 + .000028 * max(0., -point.z);
      float bias = .00095 + .002 * (1. - diffuse);
      for (int i = -2; i <= 2; i++) for (int j = -2; j <= 2; j++) {
        shade += texture(shadowMap, shadowCoord + vec3(vec2(i, j) * spread, -bias)) / 25.;
      }
      float shine = pow(max(0., dot(n, normalize(light + view))), 48.);
      vec3 reflected = reflect(-view, n);
      float strip = exp(-abs(reflected.y + .64) * 19.) + .48 * exp(-abs(reflected.x - .84) * 30.);
      float ambient = .51 + .09 * max(0., -n.y);
      vec3 base = ink.rgb * color;
      vec3 result = base * (ambient + .58 * diffuse * shade + emission);
      result += gloss * (vec3(1., .87, .68) * shine * shade * .62 + vec3(.8, .89, 1.) * strip * .41);
      // The amber strips on the side rails
      float rail = exp(-abs(abs(point.x) - 189.) * .078 - abs(point.z + 94.) * .019);
      result += vec3(.39, .159, .036) * rail * (.19 + abs(n.x) + .4 * gloss);
      // An amber lamp low down inside. Its shield keeps it off the front of the keys.
      vec3 lamp = vec3(-56., 177., -238.) - point;
      float falloff = 1. / (1. + dot(lamp, lamp) / 2400.);
      float facing = max(0., dot(n, normalize(lamp)));
      result += vec3(1., .47, .13) * falloff * (base * (.5 + 2.6 * facing) + .11)
        * smoothstep(160., 220., -point.z);
      if (optic > 0.) {  // Splice's red eye
        vec2 d = tex - vec2(.405, .258);
        float r = dot(d, d);
        result += optic * (vec3(.99, .42, .19) * exp(-r * 1670.)
          + vec3(.56, .032, .008) * exp(-r * 370.) + vec3(.13, .008, .003) * exp(-r * 101.));
      }
      pixel = vec4(result, 1.);
    }`;

  // Where CSS or an animation has put a part right now.
  function poseOf(node) {
    const transform = getComputedStyle(node).transform;
    return transform === "none" ? new DOMMatrix() : new DOMMatrix(transform);
  }

  async function picture(name) {
    const image = new Image();
    image.src = `parts/${name}.webp`;
    await image.decode();
    return image;
  }

  function linked(gl) {
    const program = gl.createProgram();
    for (const [type, source] of [[gl.VERTEX_SHADER, VERTEX], [gl.FRAGMENT_SHADER, FRAGMENT]]) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(shader));
      gl.attachShader(program, shader);
      gl.deleteShader(shader);
    }
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program));
    gl.useProgram(program);
    return program;
  }

  // A shape's corners, as x, y, z, which way it faces, and its place in the picture on it.
  // It has a front, a back, walls, and a slanted edge around the front.
  function shapeOf(wide, tall, deep, round, bevel) {
    const steps = round >= 20 ? 24 : round > 0 ? 5 : 1;
    const outline = [], corners = [];
    for (let corner = 0; corner < 4; corner++) {
      const x = corner === 0 || corner === 3 ? 1 : -1, y = corner < 2 ? 1 : -1;
      for (let step = 0; step <= steps; step++) {
        const angle = (corner + step / steps) * Math.PI / 2;
        const nx = Math.cos(angle), ny = Math.sin(angle);
        outline.push({ x: x * (wide / 2 - round) + round * nx, y: y * (tall / 2 - round) + round * ny, nx, ny });
      }
    }
    function add(from, z, inset, facing) {
      const x = from.x - from.nx * inset, y = from.y - from.ny * inset;
      corners.push(x, y, z, ...facing, x / wide + 0.5, y / tall + 0.5);
    }
    const middle = { x: 0, y: 0, nx: 0, ny: 0 };
    outline.forEach((a, at) => {
      const b = outline[(at + 1) % outline.length];
      for (const one of [middle, a, b]) add(one, 0, bevel, [0, 0, 1]);
      if (!deep) return;
      for (const one of [middle, b, a]) add(one, -deep, 0, [0, 0, -1]);
      const length = Math.hypot(b.x - a.x, b.y - a.y);
      if (length < 0.001) return;
      const out = [(b.y - a.y) / length, (a.x - b.x) / length];
      const wall = [[a, false], [b, false], [a, true], [b, false], [b, true], [a, true]];
      for (const [one, top] of wall) add(one, top ? -bevel : -deep, 0, [...out, 0]);
      if (bevel) for (const [one, top] of wall) add(one, top ? 0 : -bevel, top ? bevel : 0, [...out, 1]);
    });
    return new Float32Array(corners);
  }

  // `look` says how things are: what is picked, which keys are out, and the moving parts.
  // `changed` is called when the 3D is ready to use, and if it stops working.
  // Without WebGL 2 there is nothing to use, and this gives null.
  function on(well, droids, look, changed) {
    const canvas = document.createElement("canvas");
    canvas.className = "machine";
    canvas.setAttribute("aria-hidden", "true");
    const gl = canvas.getContext("webgl2", { alpha: false, antialias: true, preserveDrawingBuffer: true });
    if (!gl) return null;
    let ready = false;
    const place = {};  // where the shaders keep each setting
    let shadowMap, shadowFrame;
    const skins = new Map(), shapes = new Map();
    let parts = [];  // what this drawing is made of
    let services;    // the pipes and lamp at the back, which never move

    function stop() {
      ready = false;
      canvas.remove();
      changed();
    }
    canvas.addEventListener("webglcontextlost", stop);

    // -- pictures on the parts -------------------------------------------- //

    function skin(name, source) {
      const made = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, made);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, source);
      gl.generateMipmap(gl.TEXTURE_2D);
      for (const way of [gl.TEXTURE_WRAP_S, gl.TEXTURE_WRAP_T]) gl.texParameteri(gl.TEXTURE_2D, way, gl.CLAMP_TO_EDGE);
      skins.set(name, made);
    }

    function paint(name, wide, tall, draw) {
      const sheet = document.createElement("canvas");
      sheet.width = wide;
      sheet.height = tall;
      draw(sheet.getContext("2d"), wide, tall);
      skin(name, sheet);
      return sheet;
    }

    // The bare steel, the screws and the frames are cut from the hold's own plate.
    function paintSteel(plate) {
      function cut(pen, x, y, wide, tall, ...to) {
        const across = plate.width / 274, down = plate.height / 350;
        pen.drawImage(plate, x * across, y * down, wide * across, tall * down, ...to);
      }
      paint("bezel", 192, 192, (pen) => cut(pen, 33, 42, 52, 53, 0, 0, 192, 192));
      paint("screw", 64, 64, (pen) => cut(pen, 15, 14, 14, 14, 0, 0, 64, 64));
      paint("trim", 256, 32, (pen) => cut(pen, 78, 253, 115, 3, 0, 0, 256, 32));
      paint("deck", 768, 512, (pen, wide, tall) => {
        // The plate's one clear band, turned over and back so no seam shows
        for (let row = 0; row < 3; row++) {
          pen.save();
          pen.translate(0, row === 0 ? 0 : 342);
          pen.scale(1, row === 1 ? -1 : 1);
          cut(pen, 18, 188, 238, 53, 0, 0, wide, 171);
          pen.restore();
        }
        for (const bottom of [false, true]) {
          pen.save();
          if (bottom) { pen.translate(wide, tall); pen.rotate(Math.PI); }
          cut(pen, 33, 0, 206, 3, 0, 0, wide, 7);
          cut(pen, 0, 31, 3, 268, 0, 0, 7, tall);
          pen.restore();
        }
      });
    }

    function paintKey(value, droid, lens, lit) {
      paint((lit ? "lit" : "key") + value, 192, 192, (pen) => {
        pen.drawImage(lens, lens.width * 0.084, lens.height * 0.084, lens.width * 0.832, lens.height * 0.832, 0, 0, 192, 192);
        pen.globalCompositeOperation = "multiply";
        pen.fillStyle = lit ? droid.lit : droid.paint;
        pen.fillRect(0, 0, 192, 192);
        pen.globalCompositeOperation = "source-over";
        const [x, y, wide, tall] = droid.size.split(" ").map(Number);
        pen.translate(96, 96);
        pen.scale(128 / wide, 128 / wide);
        pen.translate(-x - wide / 2, -y - tall / 2);
        pen.fillStyle = lit ? droid.glow : droid.ink;
        if (lit) { pen.shadowColor = droid.glow; pen.shadowBlur = 4; }
        pen.fill(new Path2D(droid.line), "evenodd");
      });
    }

    function paintLegend(value, { label }) {
      paint(`legend${value}`, 384, 100, (pen, wide, tall) => {
        pen.fillStyle = "white";
        pen.textAlign = "center";
        pen.textBaseline = "middle";
        pen.font = '500 80px Bahnschrift, "DIN Alternate", "Roboto Condensed", "Segoe UI", sans-serif';
        pen.fillText(label, wide / 2, tall * 0.53, wide - 10);
      });
    }

    // The worn warning stripes on the bolts. Half of each bolt is HTML, so it gets them too.
    function paintStripes() {
      const sheet = paint("stripes", 96, 192, (pen, wide, tall) => {
        pen.fillStyle = "#28251f";
        pen.fillRect(0, 0, wide, tall);
        pen.fillStyle = "#987b4c";
        for (let y = -wide; y < tall + wide; y += 62) {
          pen.beginPath();
          pen.moveTo(0, y);
          pen.lineTo(wide, y - wide);
          pen.lineTo(wide, y - wide + 29);
          pen.lineTo(0, y + 29);
          pen.fill();
        }
        let seed = 47;  // the same scratches every time
        const chance = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
        for (let i = 0; i < 860; i++) {
          const x = chance() * wide, y = chance() * tall;
          pen.fillStyle = chance() > 0.55 ? "#18130fb0" : "#d4c4ac88";
          pen.fillRect(x, y, chance() * (x < 9 || x > wide - 9 ? 9 : 3), 1 + chance() * 3);
        }
      });
      well.style.setProperty("--stripes", `url(${sheet.toDataURL()})`);
    }

    // -- parts ------------------------------------------------------------ //

    function shape(...sizes) {
      const key = sizes.join("/");
      if (shapes.has(key)) return shapes.get(key);
      const corners = shapeOf(...sizes);
      const corner = gl.createVertexArray();
      gl.bindVertexArray(corner);
      gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
      gl.bufferData(gl.ARRAY_BUFFER, corners, gl.STATIC_DRAW);
      [[3, 0], [3, 12], [2, 24]].forEach(([size, from], at) => {
        gl.enableVertexAttribArray(at);
        gl.vertexAttribPointer(at, size, gl.FLOAT, false, 32, from);
      });
      const made = { corner, count: corners.length / 8 };
      shapes.set(key, made);
      return made;
    }

    // `at` is the middle of the block's front.
    function block(at, wide, tall, deep, round, color, gloss = 0.45, wears = "white", emission = 0, bevel = Math.min(round * 0.4, deep * 0.35, 2)) {
      parts.push({ at: at.toFloat32Array(), shape: shape(wide, tall, deep, round, bevel), color, gloss, wears, emission });
    }
    function disc(at, radius, deep, color, gloss = 0.6) {
      block(at, radius * 2, radius * 2, deep, radius, color, gloss);
    }

    function keycap(plate, button, x, y, size, picked) {
      const { value } = button.dataset;
      const active = value === picked;
      const at = plate.translate(x, y, 0);
      block(at.translate(0, 0, 8), size + 4, size + 4, 8, 9, BLACK);
      block(at.translate(0, 0, 11), size + 4, size + 4, 5, 9, WHITE, 0.17, "bezel", 0.035, 0.6);
      const height = button.matches(":active") ? 12 : active ? 16 : 19;
      block(at.translate(0, 0, height), size - 11, size - 10, height - 7, 5, WHITE, 0.16, (active ? "lit" : "key") + value, active ? 0.105 : 0.045, 1);
      // Its name, over a black copy that is its shadow
      const under = at.translate(0, size / 2 + 19, 0);
      block(under.translate(0, 0, 0.4), 99, 27, 0, 0, BLACK, 0.09, `legend${value}`);
      block(under.translate(0, 0, 1.3), 99, 27, 0, 0, active ? WHITE : [0.71, 0.69, 0.64], 0.09, `legend${value}`);
    }

    function medallion(plate, { faces, coin, yoke }, unit) {
      const mount = plate.translate(50, -7, 0);
      disc(mount.translate(0, 0, 5), 96, 7, IRON);
      disc(mount.translate(0, 0, 6), 95, 4, BLACK);
      for (let i = 0; i < 24; i++) block(mount.rotate(i * 15).translate(0, 65, 8), 5, 49, 2, 1, IRON, 0.7);
      disc(mount.translate(0, 0, 10), 39, 5, IRON);
      disc(mount.translate(0, 0, 11), 31, 4, BLACK);
      disc(mount.translate(0, 0, 12), 12, 4, BRONZE);
      const out = Math.max(0, poseOf(yoke).m43 * unit);
      const rise = out * 0.096;  // its two rods lean up a little as they push it out
      const spindle = mount.translate(0, -rise, 19 + out);
      for (const side of [-1, 1]) {
        const foot = mount.translate(side * 107, 0, 0);
        disc(foot.translate(0, 0, 11), 12, 12, IRON);
        disc(foot.translate(0, 0, 18), 9, 10, BRONZE);
        // One rod, stretched. A new shape for each length would stay in graphics memory.
        const rod = foot.translate(0, -rise, 19 + out).rotate(5.48, 0, 0).scale(1, 1, 1 + Math.hypot(out, rise));
        block(rod, 11, 11, 1, 5.5, ALLOY, 0.95, "white", 0, 0);
        const hinge = spindle.translate(side * 114, 0, 0).rotate(0, 90 * side, 0);
        disc(hinge, 11, 14, BRONZE);
        disc(hinge.translate(0, 0, 1), 6, 3, IRON);
        disc(hinge.translate(0, 0, -13), 5, 9, ALLOY);
      }
      const rotor = spindle.multiply(poseOf(coin));
      disc(rotor.translate(0, 0, 8), 96, 16, BRONZE, 0.92);
      for (let i = 0; i < 96; i++) {  // the ridges around its edge
        block(rotor.rotate(i * 3.75).translate(96, 0, 0).rotate(0, 90, 0), 13, 2.6, 1, 0, IRON, 0.5);
      }
      faces.forEach((value, side) => {
        const face = rotor.rotate(side * 180, 0, 0);
        disc(face.translate(0, 0, 9), 95, 2, IRON, 0.36);
        disc(face.translate(0, 0, 9.3), 93, 1, BLACK);
        if (value) block(face.translate(0, 0, 9.7), 193, 193, 0, 0, WHITE, 0.26, `badge${value}`, 0.045);
      });
    }

    // What a bolt slides into: a U on each side of a plate.
    function keeper(plate, side) {
      const seat = plate.translate(188 * side, 0, 3);
      block(seat.translate(0, 0, 1), 23, 55, 2, 2, BLACK);
      block(seat.translate(-11 * side, 0, 10), 4, 53, 10, 1, BRONZE);
      for (const y of [-25, 25]) {
        const guide = seat.translate(0, y, 0);
        block(guide.translate(0, 0, 12), 24, 7, 12, 1, IRON, 0.7);
        block(guide.translate(0, -Math.sign(y) * 2, 14), 24, 10, 3, 1, WHITE, 0.35, "trim");
        for (const x of [-8, 8]) disc(guide.translate(x, 0, 15), 1.75, 2, BLACK);
      }
    }

    // The HTML half of a bolt moves just as far, so the two stay in line.
    function lockingBolts(bolt, unit) {
      const back = -poseOf(bolt).m41 * unit;
      for (const side of [-1, 1]) {
        const head = WORLD.translate((192 + back) * side, 0, 0);
        block(head.translate(12 * side, 0, 11), 48, 39, 6, 2, WHITE, 0.38, "trim");
        block(head.translate(side, 0, 17), 22, 32, 6, 3, WHITE, 0.34, "bezel");
        block(head.translate(side, 0, 17.3).scale(side, 1, 1), 17, 28, 0, 0, WHITE, 0.13, "stripes");
      }
    }

    function plateAt(at) {
      block(at, 396, 263, 31, 8, IRON, 0.65);
      block(at.translate(0, 0, -21), 401, 267, 6, 7, BRONZE);
      block(at.translate(0, 0, -12), 398, 265, 6, 6, BLACK);
      for (const x of [-145, -90, 90, 145]) block(at.translate(x, -132, -14), 22, 4, 14, 1, ALLOY);
      block(at.translate(0, 0, 2), 394, 261, 6, 7, IRON);
      block(at.translate(0, 0, 3), 391, 258, 5, 6, WHITE, 0.08, "deck", 0.045, 0.5);
      for (const x of [-183, 183]) for (const y of [-117, 117]) {
        block(at.translate(x, y, 6).rotate(x * y > 0 ? 0 : 72), 12, 12, 4, 6, WHITE, 0.18, "screw");
      }
      for (const side of [-1, 1]) keeper(at, side);
      return at.translate(0, 0, 3);
    }

    function homePlate(at, seen, unit) {
      const plate = plateAt(at);
      seen.near.forEach((button, i) => keycap(plate, button, -130, i * 121 - 78, 78, seen.shown));
      medallion(plate, seen, unit);
    }

    // Five sit three over two. Fewer sit in pairs, with an odd one in the middle.
    function bayPlate(at, { all, shown }) {
      const plate = plateAt(at);
      all.forEach((button, i) => {
        if (all.length > 4) {
          keycap(plate, button, i < 3 ? (i - 1) * 117 : (i - 3.5) * 117, i < 3 ? -78 : 41, 73, shown);
          return;
        }
        const alone = i === all.length - 1 && all.length % 2;
        keycap(plate, button, alone ? 0 : i % 2 ? 70 : -70, Math.floor(i / 2) * 119 - 78, 73, shown);
      });
    }

    function hydraulicArm(join, side) {
      const base = WORLD.translate(215 * side, 35, -278);
      const joint = join.translate(215 * side, 0, 0);
      const down = joint.m42 - base.m42, forward = joint.m43 - base.m43;
      const reach = Math.hypot(down, forward);
      const arm = base.rotate(-Math.atan2(down, forward) * 180 / Math.PI, 0, 0);
      const across = (at) => at.rotate(0, -side * 90, 0);
      function pin(at) {
        const axle = across(at);
        disc(axle.translate(0, 0, 14), 5, 28, ALLOY, 0.96);
        disc(axle.translate(0, 0, 15), 7.5, 2, BRONZE, 0.7);
        disc(axle.translate(0, 0, 16), 4.5, 2, ALLOY, 0.9);
        block(axle.translate(0, 0, 16.3).rotate(32), 6, 1.4, 0, 0, BLACK);
      }
      block(base.translate(side * 16, 0, 12), 14, 36, 28, 3, IRON);
      disc(across(base).translate(0, 0, 9), 14, 20, BRONZE);
      pin(base);
      // Three tubes slide inside each other, and still overlap at full reach.
      const stroke = (reach - 106) / 3;
      disc(arm.translate(0, 0, 88), 11, 78, IRON, 0.84);
      for (const z of [17, 76, 86]) disc(arm.translate(0, 0, z), 12, 5, BRONZE, 0.85);
      for (let stage = 0; stage < 3; stage++) {
        const end = arm.translate(0, 0, 88 + (stage + 1) * stroke), radius = 9 - stage * 1.9;
        block(end, radius * 2, radius * 2, 83, radius, stage === 0 ? ALLOY : CHROME, 1, "white", 0, 0);
        disc(end, radius + 1, 3, BLACK);
        disc(end.translate(0, 0, -3), radius + 1, 2, BRONZE);
      }
      // The fork on its end holds the crossbar.
      const tip = arm.translate(0, 0, reach);
      disc(tip.translate(0, 0, -12), 8, 8, BRONZE);
      for (const prong of [-9, 9]) {
        block(tip.translate(prong, 0, 2), 6, 15, 18, 2, ALLOY, 0.83);
        disc(across(tip.translate(prong, 0, 0)).translate(0, 0, 3), 9, 6, ALLOY);
      }
      block(joint.translate(-side * 15, 0, 6), 31, 17, 13, 3, BRONZE);
      disc(across(joint).translate(0, 0, 6), 11, 12, IRON);
      pin(joint);
    }

    // What you see behind the plates as they move: pipes, cables and a lamp.
    function buildServices() {
      block(WORLD.translate(0, 44, -310), 472, 360, 4, 0, WHITE, 0.06, "bay", 0.23);
      const pipe = WORLD.translate(177, -107, -258).rotate(0, 90, 0);
      disc(pipe, 6, 354, [0.68, 0.36, 0.19], 0.83);
      for (const x of [22, 114, 270, 336]) {
        disc(pipe.translate(0, 0, -x), 9, 13, BRONZE, 0.68);
        disc(pipe.translate(0, 0, -x - 4), 9.5, 3, IRON);
      }
      const hose = WORLD.translate(-152, 160, -265).rotate(-90, 0, 0);
      disc(hose, 8, 251, BLACK);
      for (let i = 0; i < 35; i++) disc(hose.translate(0, 0, -7 * i), 9, 3, IRON, 0.35);
      for (const y of [-90, 44, 157]) {
        block(WORLD.translate(-152, y, -254), 25, 11, 53, 2, BRONZE);
        disc(WORLD.translate(-152, y, -252), 3, 3, IRON);
      }
      const brace = WORLD.translate(0, 174, -282);
      block(brace, 359, 30, 22, 3, IRON, 0.62);
      for (const y of [-14, 14]) block(brace.translate(0, y, 5), 355, 3, 7, 1, BRONZE);
      for (const x of [-155, -98, 22, 92, 158]) {
        disc(brace.translate(x, 0, 3), 5, 4, ALLOY);
        block(brace.translate(x, 0, 4).rotate(36), 7, 1.7, 1, 0, BLACK);
      }
      [[0.56, 0.12, 0.055], [0.13, 0.12, 0.105], [0.71, 0.45, 0.11]].forEach((color, i) => {
        disc(WORLD.translate(168, 189 + i * 6, -244).rotate(0, 90, 0), 3, 336, color, 0.22);
      });
      for (const x of [-145, -12, 77, 145]) {
        block(WORLD.translate(x, 195, -239), 9, 22, 16, 2, IRON);
        disc(WORLD.translate(x, 195, -237), 2.5, 3, BRONZE);
      }
      const lamp = WORLD.translate(-56, 177, -250);
      block(lamp, 68, 23, 25, 4, BLACK);
      block(lamp.translate(0, 0, 3), 60, 16, 5, 3, BRONZE);
      block(lamp.translate(0, 0, 6), 51, 9, 4, 3, [1, 0.51, 0.14], 0.22, "white", 1.07);
      for (const x of [-18, 0, 18]) block(lamp.translate(x, 0, 8), 2, 14, 3, 0, IRON);
      block(lamp.translate(0, 10, 11), 69, 3, 14, 1, IRON);
      return parts.splice(0);
    }

    function mechanism(at, recess) {
      const join = at.translate(0, -150, -7);
      parts.push(...services);
      for (const side of [-1, 1]) {
        const wall = WORLD.translate(238 * side, 0, -150).rotate(0, -90 * side, 0);
        block(wall, 310, 760, 10, 0, IRON);
        for (let i = 0; i < 15; i++) block(wall.translate(i * 13 - 94, 0, 4), 6, 680, 6, 1, i % 3 ? BLACK : BRONZE);
        const track = WORLD.translate(side * 186, 0, -204);
        block(track, 31, 700, 24, 3, BLACK);
        disc(track.translate(0, 350, 12).rotate(-90, 0, 0), 9, 700, ALLOY, 0.94);
        block(track.translate(-side * 16, 0, 10), 3, 700, 3, 1, [1, 0.54, 0.14], 0.3, "white", 0.75);
        for (let i = -5; i <= 5; i++) block(track.translate(0, i * 55, 23), 27, 10, 9, 2, IRON);
        hydraulicArm(join, side);
        const slider = WORLD.translate(side * 191, 0, recess - 38);
        block(slider, 11, 390, 12, 2, IRON);
        for (const y of [-111, -65, -19, 27, 73, 119]) block(slider.translate(0, y, 2), 12, 5, 2, 1, BRONZE);
        block(at.translate(180 * side, -151, -28), 26, 579, 13, 3, IRON);
        block(at.translate(180 * side, -151, -18), 8, 581, 11, 2, ALLOY, 0.9);
      }
      block(join, 396, 32, 24, 4, BLACK);
      disc(join.translate(184, 0, 0).rotate(0, 90, 0), 10, 368, ALLOY, 0.9);
      for (const x of [-178, -139, 139, 178]) {
        block(join.translate(x, 0, 13), 20, 32, 22, 4, BRONZE);
        disc(join.translate(x, 0, 15), 4, 3, IRON);
      }
    }

    // -- drawing ---------------------------------------------------------- //

    function pass(shadows, optic) {
      gl.bindFramebuffer(gl.FRAMEBUFFER, shadows ? shadowFrame : null);
      gl.viewport(0, 0, shadows ? SHADOWS : canvas.width, shadows ? SHADOWS : canvas.height);
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, shadows ? null : shadowMap);
      gl.activeTexture(gl.TEXTURE0);
      gl.uniform1i(place.depthPass, shadows);
      gl.clearColor(0.04, 0.04, 0.04, 1);
      gl.clear(gl.DEPTH_BUFFER_BIT | gl.COLOR_BUFFER_BIT);
      for (const part of parts) {
        gl.uniformMatrix4fv(place.model, false, part.at);
        gl.uniform3fv(place.color, part.color);
        gl.uniform1f(place.gloss, part.gloss);
        gl.uniform1f(place.emission, part.emission);
        gl.uniform1f(place.optic, part.wears === "badgeSplice" ? optic : 0);
        gl.bindTexture(gl.TEXTURE_2D, skins.get(part.wears));
        gl.bindVertexArray(part.shape.corner);
        gl.drawArrays(gl.TRIANGLES, 0, part.shape.count);
      }
    }

    function draw() {
      if (!ready || !well.clientWidth) return;
      const unit = WIDE / well.clientWidth;
      // The page is zoomed to fit its window, so this asks how big the hold really is. It is
      // drawn at twice the screen's pixels. Less, or a bit more, leaves the keys' names ragged.
      const sharp = well.getBoundingClientRect().width * 0.91 * devicePixelRatio * 2;
      const width = Math.max(1, Math.min(SHARPEST, Math.round(sharp)));
      if (canvas.width !== width) {
        canvas.width = width;
        canvas.height = Math.round(width * OPENING.tall / OPENING.wide);
      }
      const seen = look();
      const pose = poseOf(seen.carrier);
      const tilt = Math.atan2(pose.m23, pose.m22);
      const slide = pose.m42 / Math.cos(tilt);
      const recess = (pose.m43 - slide * Math.sin(tilt)) * unit;
      const at = WORLD.translate(0, -recess * 0.11, recess).rotate(tilt * 180 / Math.PI, 0, 0)
        .translate(0, slide * 300 / (well.clientHeight * 0.524), 0);
      parts = [];
      // The edge of the opening, for the shadow it throws on what moves behind it
      block(WORLD.translate(0, -184, 7), 620, 96, 18, 1, IRON);
      block(WORLD.translate(-248, 0, 7), 84, 500, 18, 1, IRON);
      mechanism(at, recess);
      lockingBolts(seen.bolt, unit);
      if (seen.near) homePlate(at, seen, unit);
      if (seen.all) bayPlate(at.translate(0, -300, 0), seen);
      pass(true, 0);
      pass(false, seen.optic);
    }

    function setUp() {
      const program = linked(gl);
      for (const name of ["model", "paint", "shadowMap", "color", "gloss", "emission", "optic", "depthPass"]) {
        place[name] = gl.getUniformLocation(program, name);
      }
      gl.uniform1i(place.paint, 0);
      gl.uniform1i(place.shadowMap, 1);
      shadowMap = gl.createTexture();
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, shadowMap);
      gl.texStorage2D(gl.TEXTURE_2D, 1, gl.DEPTH_COMPONENT24, SHADOWS, SHADOWS);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_COMPARE_MODE, gl.COMPARE_REF_TO_TEXTURE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      shadowFrame = gl.createFramebuffer();
      gl.bindFramebuffer(gl.FRAMEBUFFER, shadowFrame);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.TEXTURE_2D, shadowMap, 0);
      gl.drawBuffers([gl.NONE]);
      gl.readBuffer(gl.NONE);
      if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) throw new Error("no shadows");
      gl.activeTexture(gl.TEXTURE0);
      gl.enable(gl.DEPTH_TEST);
      gl.depthFunc(gl.LEQUAL);
    }

    async function start() {
      const names = Object.keys(droids);
      const [plate, off, lit, bay, ...badges] = await Promise.all(
        ["droid-hold", "switch-off", "switch-on", "droid-bay", ...names.map((value) => `droid-${value}`)].map(picture));
      if (gl.isContextLost()) return;
      setUp();
      paint("white", 2, 2, (pen) => { pen.fillStyle = "white"; pen.fillRect(0, 0, 2, 2); });
      paintSteel(plate);
      paintStripes();
      skin("bay", bay);
      names.forEach((value, i) => {
        skin(`badge${value}`, badges[i]);
        paintKey(value, droids[value], off, false);
        paintKey(value, droids[value], lit, true);
        paintLegend(value, droids[value]);
      });
      services = buildServices();
      ready = true;
      draw();
      if (gl.getError() !== gl.NO_ERROR) throw new Error("it couldn't be drawn");
      well.append(canvas);
      changed();
    }
    start().catch((error) => {
      console.warn("The Droid hold is drawn without 3D:", error);
      stop();
      gl.getExtension("WEBGL_lose_context")?.loseContext();  // browsers allow only a few
    });

    return { draw, get ready() { return ready; } };
  }

  return { on, poseOf };
})();
