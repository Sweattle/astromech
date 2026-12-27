// The model picker: which model and effort each role of the picked AI uses. The droid's
// medallion opens it. It fills in the parameter called crew, with only what isn't usual:
// "coder=gpt-6.2-sol:high, planner=gpt-6.3-astra:high".
"use strict";

const ModelPicker = (() => {
  const LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra"];
  const ONE = new RegExp(`^([\\w-]+)=(\\S+?)(?:[:-](${LEVELS.join("|")}))?$`);

  // Reads what the parameter holds, or gives null if that isn't something the picker writes.
  function read(text, crew) {
    const set = new Map();
    for (const part of text.split(",").map((one) => one.trim().replace(/\s*=\s*/, "=")).filter(Boolean)) {
      const [, name, model, effort] = ONE.exec(part) ?? [];
      const role = crew.find((one) => one.value === name);
      if (!role || set.has(name)) return null;
      set.set(name, { model, effort: effort ?? role.effort });
    }
    return set;
  }

  // What comes back is used the way a box is. `ask` gets an AI's models from the server,
  // `play` makes a sound, and `changed` is called when a role gets another model or effort.
  // `light` is given the dialog while it is open, and null once it isn't.
  function on({ ask, play, changed, light }) {
    const lists = new Map();  // AI -> the models it has, once it has said
    let choices = [];
    let ai = null;            // the choice whose crew is showing
    let sets = new Map();     // AI -> role -> what was set, so going back to an AI keeps it
    let unread = null;        // what the box held, if it can't be read
    let filled = false;       // a variable fills the box if it is left empty
    let at = 0;               // which role
    let roles = null;

    const crew = () => ai?.crew ?? [];
    const mine = (of = ai) => sets.get(of?.value) ?? new Map();
    const uses = (role, of = ai) => mine(of).get(role.value) ?? { model: role.model, effort: role.effort };
    // The role whose work others judge. It should have another model than they do.
    const judged = () => crew().find((role) => crew().some((one) => one.reviews === role.value));
    const usual = (role, { model, effort }) => model === role.model && effort === role.effort;

    // The AI's own list, and any other model that a role has. The usual ones have a name in
    // the droid's details, for before the list has come.
    function models(of = ai) {
      const list = lists.get(of.value) ?? [];
      const names = new Map(of.crew.map((role, number) => [role.model, of.details.rows[number]?.[1]]));
      const others = of.crew.flatMap((role) => [role.model, uses(role, of).model])
        .filter((model) => !list.some((one) => one.value === model));
      return [...list, ...[...new Set(others)].map((model) => (
        { value: model, name: names.get(model) ?? model, description: "", efforts: LEVELS.slice(0, 3), newer: "" }))];
    }
    const find = (model, of = ai) => models(of).find((one) => one.value === model);

    // An AI's tool can take seconds to say, so it is asked as soon as the AI is picked.
    const asking = new Map();
    function learn(value) {
      if (lists.get(value)?.length) return null;
      if (!asking.has(value)) {
        asking.set(value, ask(`models?of=${encodeURIComponent(value)}`)
          .then(({ models: said }) => said, () => [])  // no answer: it says so
          .then((said) => { lists.set(value, said); asking.delete(value); changed(); }));  // it has names
      }
      return asking.get(value);
    }

    function give(role, model, effort) {
      const { efforts } = find(model);
      const next = { model, effort: efforts.includes(effort) ? effort : efforts.at(-1) ?? effort };
      const set = new Map(mine());
      if (usual(role, next)) set.delete(role.value);
      else set.set(role.value, next);
      sets.set(ai.value, set);
      unread = null;
    }

    // -- what it shows ---------------------------------------------------- //

    function part(name, className, ...inside) {
      const made = element(name, "", className);
      made.append(...inside);
      return made;
    }

    function radio(className, ...inside) {
      const button = part("button", className, ...inside);
      button.type = "button";
      button.setAttribute("role", "radio");
      return button;
    }

    function showCrew() {
      [...$("crew").children].forEach((tile, number) => {
        const role = crew()[number], now = uses(role), model = find(now.model);
        const [name, effort, tag] = tile.querySelector(".uses").children;
        name.textContent = model.name;
        effort.textContent = `${now.effort} effort`;
        tag.textContent = model.newer ? "older" : usual(role, now) ? "" : "changed";
        tag.classList.toggle("older", model.newer !== "");
      });
      showWords();
    }

    function showWords() {
      const role = crew()[at], model = find(uses(role).model), worker = judged();
      const alike = crew().filter((one) => one.reviews && uses(one).model === uses(worker).model);
      const newer = model.newer && find(model.newer);
      $("crew-words").textContent = unread !== null ? `This can't be read, so a run would stop: ${unread}`
        : newer ? `${model.name} is an older version`
          : alike.length ? `The ${worker.name} has the same model as the ${alike.map((one) => one.name).join(" and the ")}, so they are more likely to miss the same things`
            : lists.has(ai.value) && !lists.get(ai.value).length ? `${ai.details.title} didn't say which models it has` : "";
      $("use-newer").hidden = !newer;
      if (newer) $("use-newer").textContent = `Use ${newer.name}`;
      $("usual").disabled = mine().size === 0 && unread === null;
      changed();
    }

    function showModels() {
      const role = crew()[at], now = uses(role).model;
      const older = $("older-on").checked;
      const all = models(), listed = all.filter((one) => (one.newer !== "") === older);
      const alone = all.filter((one) => !one.newer).length === 1;
      $("older").hidden = !all.some((one) => one.newer);
      $("model-list").classList.toggle("older", older);
      const buttons = listed.map((one) => radio("switch-row", element("i", ""), element("b", one.name),
        element("small", older ? "" : alone && lists.get(ai.value)?.length ? "Its only current model" : one.description)));
      $("model-list").replaceChildren(...buttons);
      radios(buttons, listed, now, (value) => {
        play("click");
        give(role, value, uses(role).effort);
        showEfforts();
        showCrew();
      });
    }

    function showEfforts() {
      const role = crew()[at], now = uses(role);
      const levels = find(now.model).efforts.map((value) => ({ value }));
      const buttons = levels.map(({ value }) => radio("", element("i", ""), element("span", value)));
      const light = (effort) => buttons.forEach((button, number) => {
        const lit = number <= levels.findIndex(({ value }) => value === effort);
        button.firstElementChild.className = !lit ? "" : number < 3 ? "green" : number < 4 ? "yellow" : "red";
      });
      $("efforts").replaceChildren(...buttons);
      light(now.effort);
      radios(buttons, levels, now.effort, (value) => {
        play("click");
        give(role, uses(role).model, value);
        light(value);
        showCrew();
      });
    }

    function showRole() {
      const role = crew()[at];
      $("role-name").textContent = role.name;
      $("role-does").textContent = role.description;
      $("spread").hidden = role === judged();
      $("spread").textContent = judged() ? `Use for all but the ${judged().name}` : "Use for all";
      $("older-on").checked = find(uses(role).model).newer !== "";
      showModels();
      showEfforts();
      showWords();
    }

    function draw() {
      $("models-title").textContent = `${ai.name} models`;
      $("crew-face").src = `parts/droid-${ai.value}.webp`;
      $("crew-ai").textContent = ai.details.title;
      $("crew-maker").textContent = ai.details.maker;
      const tiles = crew().map((role) => radio("crew-tile", element("b", role.name),
        part("span", "uses", element("b", ""), element("small", ""), element("em", ""))));
      $("crew").replaceChildren(...tiles);
      roles = radios(tiles, crew().map((role) => ({ value: role.value })), crew()[at].value, (value) => {
        play("click");
        at = crew().findIndex((role) => role.value === value);
        showRole();
      });
      showCrew();
      showRole();
    }

    // -- presses ---------------------------------------------------------- //

    $("older-on").addEventListener("change", () => { play("click"); showModels(); });
    $("use-newer").addEventListener("click", () => {
      const role = crew()[at], now = uses(role);
      play("click");
      give(role, find(now.model).newer, now.effort);
      showCrew();
      showRole();
      roles.focus();  // the key that was pressed has gone
    });
    $("spread").addEventListener("click", () => {
      const { model, effort } = uses(crew()[at]);
      play("click");
      for (const role of crew()) if (role !== judged()) give(role, model, effort);
      showCrew();
    });
    $("usual").addEventListener("click", () => {
      play("click");
      sets.delete(ai.value);
      unread = null;
      showCrew();
      showRole();
      roles.focus();
    });
    $("models-done").addEventListener("click", () => { play("click"); $("models").close(); });
    $("models").addEventListener("close", () => light(null));  // however it was closed
    // A press that begins and ends off the plate puts it away.
    const off = ({ target, clientX: x, clientY: y }) => {
      const at = $("models").getBoundingClientRect();
      return target === $("models") && (x < at.left || x > at.right || y < at.top || y > at.bottom);
    };
    let began = false;
    $("models").addEventListener("pointerdown", (event) => { began = off(event); });
    $("models").addEventListener("click", (event) => {
      if (began && off(event)) $("models").close();
    });
    // Tab goes round inside it, not out to the browser's own buttons.
    $("models").addEventListener("keydown", (event) => {
      if (event.key !== "Tab") return;
      const all = [...$("models").querySelectorAll("button, input")]
        .filter((one) => !one.disabled && one.tabIndex >= 0 && one.offsetWidth);
      const [last, first] = event.shiftKey ? [all[0], all.at(-1)] : [all.at(-1), all[0]];
      if (document.activeElement !== last) return;
      event.preventDefault();
      first.focus();
    });

    return {
      // The AIs, the picked one, and what the box starts with.
      load(all, picked, text, byVariable) {
        choices = all;
        sets = new Map();
        filled = byVariable && text !== "";
        this.show(picked);
        this.value = text;
      },
      // Another AI was picked. Each keeps its own, because no AI has another's models.
      show(value) {
        const next = choices.find((choice) => choice.value === value) ?? null;
        if (next !== ai) unread = null;
        ai = next;
        at = 0;
        if (this.usable) learn(ai.value);
        changed();
      },
      get usable() { return crew().length > 0; },
      get changes() { return unread === null ? mine().size : 1; },
      // What the hologram says of this droid: the models its roles have now, not only the
      // usual ones, and how to change them unless a run has them.
      details(choice, locked) {
        if (!choice.crew?.length) return choice.details;
        const changes = mine(choice).size;
        const rows = choice.crew.map((role) => {
          const { model, effort } = uses(role, choice);
          return [role.name, find(model, choice).name, `${effort} effort`];
        });
        if (locked) return { ...choice.details, rows, note: changes ? `${changes} changed for this run.` : choice.details.note };
        return { ...choice.details, rows, note: `${changes ? `${changes} changed` : "Its usual models"}. Press the medallion to change them.` };
      },
      async open() {
        const wanted = ai;
        await learn(wanted.value);
        if (ai !== wanted || $("models").open) return;
        draw();
        $("models").showModal();
        light($("models"));
        roles.focus();
      },
      get value() {
        if (unread !== null) return unread;
        const said = [...mine()].map(([role, { model, effort }]) => `${role}=${model}:${effort}`).join(", ");
        // Left empty, the variable would fill it again. A lone comma sets nothing.
        return said || (filled ? "," : "");
      },
      set value(text) {
        if (ai === null) return;
        const set = read(text, crew());
        unread = set === null ? text : null;
        sets.set(ai.value, new Map([...set ?? []].filter(([name, one]) => (
          !usual(crew().find((role) => role.value === name), one)))));
        changed();
      },
      set disabled(state) { if (state && $("models").open) $("models").close(); },
    };
  }

  return { on };
})();
