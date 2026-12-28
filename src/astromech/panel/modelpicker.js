// The model picker: which model and effort each role of the picked AI uses. The droid's
// medallion opens it. It fills in the parameter called crew, with only what isn't usual:
// "coder=gpt-6.2-sol:high, planner=gpt-6.3-astra:high". A mix, which is Splice, has an AI to
// pick for each role as well: "coder=Codex/gpt-6.2-sol:high".
"use strict";

const ModelPicker = (() => {
  const LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra"];
  const ONE = /^([\w-]+)=(\S*?[^\s:])(?::([a-z]+))?$/i;
  const GEMINI = "Gemini";  // the names of its models can end with the effort

  // Each role of a mix says which AI its usual model is from.
  const mixes = (choice) => Boolean(choice.crew?.some((role) => role.ai));
  const usualOf = (role, choice) => ({ ai: role.ai || choice.value, model: role.model, effort: role.effort });
  const roleOf = (choice, name) => choice.crew?.find((role) => role.value === name);

  // Reads what the parameter holds, the way the runbook does. It gives null if it can't make out
  // the roles, AIs or efforts, so the text is sent as it is and the run says why. The run checks
  // the models' names. `ais` are those a mix can have.
  function read(text, choice, ais) {
    const set = new Map();
    for (const part of text.split(",").map((one) => one.trim().replace(/\s*=\s*/, "=")).filter(Boolean)) {
      const [, name, wanted, effort] = ONE.exec(part) ?? [];
      const role = roleOf(choice, name);
      if (!role || set.has(name) || (effort && !LEVELS.includes(effort))) return null;
      const named = ais.find((one) => wanted.startsWith(`${one.value}/`));
      if (!named && ais.length && wanted.includes("/")) return null;
      const from = usualOf(named && roleOf(named, name) || role, named ?? choice);
      let model = named ? wanted.slice(named.value.length + 1) : wanted;
      const ending = from.ai === GEMINI ? LEVELS.find((level) => model.endsWith(`-${level}`)) : undefined;
      if (ending) model = model.slice(0, -ending.length - 1);
      set.set(name, { ai: from.ai, model, effort: effort ?? ending ?? from.effort });
    }
    return set;
  }

  // The effort to use with a model that has these: the same, or else the nearest below it.
  function fitted(effort, efforts) {
    const below = efforts.filter((one) => LEVELS.indexOf(one) <= LEVELS.indexOf(effort));
    return below.at(-1) ?? efforts[0] ?? effort;
  }

  // What comes back is used the way a box is. `ask` gets an AI's models from the server,
  // `play` makes a sound, and `changed` is called when a role gets another model or effort.
  // `light` is given the dialog while it is open, and null once it isn't. `problems` gives what
  // stops each AI from being used here. `keep` saves what was picked for a droid.
  // `connected` is called when a droid's connection was changed here.
  function on({ ask, play, changed, light, problems, keep, connected }) {
    const lists = new Map();  // AI -> the models it has, once it has said
    let choices = [];
    let ai = null;            // the choice whose crew is showing
    let sets = new Map();     // AI -> role -> what was set, so going back to an AI keeps it
    let unread = new Map();   // AI -> what the box held for it, if that can't be read
    let filled = false;       // a variable fills the box if it is left empty
    let locked = false;       // a run has the crew
    let at = 0;               // which role
    let linking = false;      // the droid's connection is showing, not a role
    let roles = null;
    const pane = ConnectionPane.on({ ask, play, told: showLink, changed: connected });

    const crew = () => ai?.crew ?? [];
    const mine = (of = ai) => sets.get(of?.value) ?? new Map();
    const uses = (role, of = ai) => mine(of).get(role.value) ?? usualOf(role, of);
    // The role whose work others judge. It should have another model than they do.
    const judged = () => crew().find((role) => crew().some((one) => one.reviews === role.value));
    function usual(role, now, of = ai) {
      const { ai: from, model, effort } = usualOf(role, of);
      return now.ai === from && now.model === model && now.effort === effort;
    }

    const choiceOf = (value) => choices.find((choice) => choice.value === value);
    // The AIs a role can have, and those that the crew has now.
    const offered = (of = ai) => mixes(of) ? choices.filter((one) => one.crew?.length && !mixes(one)) : [];
    const inUse = (of = ai) => of?.crew?.length ? [...new Set(of.crew.map((role) => uses(role, of).ai))] : of ? [of.value] : [];

    // One AI's own list, and any other of its models that a role has. The usual ones have a
    // name in that droid's details, for before the list has come.
    function models(value, of = ai) {
      const list = lists.get(value) ?? [], maker = choiceOf(value);
      const names = new Map(maker.crew.map((role) => (
        [role.model, maker.details.rows.find(([who]) => who === role.name)?.[1]])));
      const have = of.crew.map((role) => uses(role, of)).filter((one) => one.ai === value);
      const others = [...maker.crew, ...have]
        .map(({ model }) => model).filter((model) => !list.some((one) => one.value === model));
      // Nobody says which efforts those have, so it is the first three and any that a role has.
      const efforts = (model) => LEVELS.filter((level, number) => number < 3 || have.some((one) => one.model === model && one.effort === level));
      return [...list, ...[...new Set(others)].map((model) => (
        { value: model, name: (names.get(model) ?? model) || "No model yet", description: "", efforts: model ? efforts(model) : [], newer: "" }))];
    }
    const find = ({ ai: value, model }, of = ai) => models(value, of).find((one) => one.value === model);

    // An AI's tool can take seconds to say, so it is asked as soon as the AI is picked.
    const asking = new Map();
    function learn(value) {
      if (lists.get(value)?.length) return null;
      if (!asking.has(value)) {
        const mine = ask(`models?of=${encodeURIComponent(value)}`)
          .then(({ models: said }) => said, () => [])  // no answer: it says so
          .then((said) => {
            if (asking.get(value) !== mine) return;  // it was asked before the AI's setup changed
            lists.set(value, said);
            asking.delete(value);
            if ($("models").open) {  // the AI was picked before it had said
              showCrew();
              if (!linking && uses(crew()[at]).ai === value) {
                const group = ["model-list", "efforts"].map($).find((one) => one.contains(document.activeElement));
                showItsModels();
                group?.querySelector('[tabindex="0"]')?.focus();  // the keyboard's button is a new one
              }
            }
            changed();  // it has names
          });
        asking.set(value, mine);
      }
      return asking.get(value);
    }

    function give(role, next) {
      const set = new Map(mine());
      if (usual(role, next)) set.delete(role.value);
      else set.set(role.value, next);
      sets.set(ai.value, set);
      unread.delete(ai.value);
    }

    function giveModel(role, { value, efforts }) {
      const now = uses(role);
      give(role, { ...now, model: value, effort: fitted(now.effort, efforts) });
    }

    // Takes on what the text says for this droid, or gives false if it can't be read.
    function take(text, of) {
      const set = read(text, of, offered(of));
      sets.set(of.value, new Map([...set ?? []].filter(([name, one]) => !usual(roleOf(of, name), one, of))));
      return set !== null;
    }

    const written = () => [...mine()].map(([role, { ai: from, model, effort }]) => (
      `${role}=${mixes(ai) ? `${from}/` : ""}${model}:${effort}`)).join(", ");

    // Something was pressed that changes the crew.
    function edit(change) {
      play("click");
      change();
      keep(ai.value, written());
      changed();
    }

    // What to say of a droid's crew. If it is `fixed` it can't be changed here.
    const CANT_READ = "Its crew can't be read.";
    function noteOf(choice, fixed) {
      if (unread.has(choice.value)) return fixed ? CANT_READ : `${CANT_READ} Press the medallion to see why.`;
      const changes = mine(choice).size;
      if (fixed) return changes ? `${changes} changed for this run.` : choice.details.note;
      return `${changes ? `${changes} changed` : "Its usual models"}. Press the medallion to change them.`;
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

    const picture = (value) => `parts/droid-${value}.webp`;
    function coin(value) {
      const image = element("img", "");
      image.alt = "";
      image.src = picture(value);
      return image;
    }

    // Some models don't say that they have any effort to set, so nothing is said of one.
    const effortOf = (now, model) => model.efforts.length ? `${now.effort} effort` : "";

    // The connection's tile. Until its own answer has come, what stops the droid says how it is.
    function showLink() {
      const { lamp, brief } = pane.state ?? (problems()[ai?.value]
        ? { lamp: "bad", brief: "Not connected" } : { lamp: "good", brief: "Connected" });
      $("link-bulb").className = `bulb ${lamp}`;
      $("link-brief").textContent = brief;
      $("link-tile").setAttribute("aria-checked", String(linking));
      $("models-done").classList.toggle("main", Boolean(linking && pane.state?.settled));
    }

    // Shows one of the two: the droid's connection, or the role that is lit.
    function turnTo(connection) {
      linking = connection;
      $("link-pane").hidden = $("connect").hidden = !linking;
      $("role-pane").hidden = $("usual").hidden = linking;
      [...$("crew").children].forEach((tile, number) => tile.setAttribute("aria-checked", String(!linking && number === at)));
      if (linking) pane.show(ai.details.title);
      else showRole();
      showLink();
      showWords();
    }

    function showCrew() {
      [...$("crew").children].forEach((tile, number) => {
        const role = crew()[number], now = uses(role), model = find(now);
        if (mixes(ai)) tile.querySelector("img").src = picture(now.ai);
        const [name, effort, tag] = tile.querySelector(".uses").children;
        name.textContent = model.name;
        effort.textContent = effortOf(now, model);
        tag.textContent = model.newer ? "older" : usual(role, now) ? "" : "changed";
        tag.classList.toggle("older", model.newer !== "");
      });
      showWords();
    }

    function showWords() {
      if (linking) {
        const ready = pane.state?.on || !problems()[ai.value];
        $("crew-words").textContent = ready ? "" : `${ai.details.title} can't run until it is connected`;
        $("use-newer").hidden = true;
        return;
      }
      const role = crew()[at], now = uses(role), model = find(now), worker = judged();
      const fusion = ai.value === "Copilot" && worker && uses(worker).model.startsWith("fusion-");
      const alike = fusion ? [] : crew().filter((one) => one.reviews === worker?.value && uses(one).model === uses(worker).model);
      const newer = model.newer && find({ ...now, model: model.newer });
      $("crew-words").textContent = unread.has(ai.value) ? `This can't be read, so a run would stop: ${unread.get(ai.value)}`
        : mixes(ai) && problems()[now.ai] ? problems()[now.ai]
          : newer ? `${model.name} is an older version`
            : alike.length ? `The ${worker.name} has the same model as the ${alike.map((one) => one.name).join(" and the ")}, so they are more likely to miss the same things`
              : lists.has(now.ai) && !lists.get(now.ai).length ? `${choiceOf(now.ai).details.title} didn't say which models it has` : "";
      $("use-newer").hidden = !newer;
      if (newer) $("use-newer").textContent = `Use ${newer.name}`;
      $("usual").disabled = mine().size === 0 && !unread.has(ai.value);
    }

    // A mix has a key for each AI. Pressing one gives the role that AI's usual model for it.
    function showAis() {
      const role = crew()[at], all = offered().filter((one) => roleOf(one, role.value));
      const keys = all.map((one) => radio("ai-key", coin(one.value), element("b", one.details.title)));
      $("ais").hidden = !all.length;
      $("ais").replaceChildren(...keys);
      radios(keys, all, uses(role).ai, (value) => {
        const from = choiceOf(value);
        edit(() => give(role, usualOf(roleOf(from, role.value), from)));
        showCrew();
        showItsModels();
      });
    }

    function showModels() {
      const role = crew()[at], { ai: maker, model: now } = uses(role);
      const older = $("older-on").checked;
      const all = models(maker), listed = all.filter((one) => (one.newer !== "") === older);
      const alone = all.filter((one) => !one.newer).length === 1;
      $("older").hidden = !all.some((one) => one.newer);
      $("model-list").classList.toggle("older", older);
      const buttons = listed.map((one) => radio("switch-row", element("i", ""), element("b", one.name),
        element("small", older ? "" : alone && lists.get(maker)?.length ? "Its only current model" : one.description)));
      $("model-list").replaceChildren(...buttons);
      radios(buttons, listed, now, (value) => {
        edit(() => giveModel(role, listed.find((one) => one.value === value)));
        showEfforts();
        showCrew();
      });
    }

    function showEfforts() {
      const role = crew()[at], now = uses(role);
      const levels = find(now).efforts.map((value) => ({ value }));
      $("effort-word").hidden = $("efforts").hidden = !levels.length;
      const buttons = levels.map(({ value }) => radio("", element("i", ""), element("span", value)));
      const lightUpTo = (effort) => buttons.forEach((button, number) => {
        const lit = number <= levels.findIndex(({ value }) => value === effort);
        button.firstElementChild.className = !lit ? "" : number < 3 ? "green" : number < 4 ? "yellow" : "red";
      });
      $("efforts").replaceChildren(...buttons);
      lightUpTo(now.effort);
      radios(buttons, levels, now.effort, (value) => {
        edit(() => give(role, { ...uses(role), effort: value }));
        lightUpTo(value);
        showCrew();
      });
    }

    function showRole() {
      const role = crew()[at];
      $("role-name").textContent = role.name;
      $("role-does").textContent = role.description;
      $("spread").hidden = role === judged();
      $("spread").textContent = judged() ? `Use for all but the ${judged().name}` : "Use for all";
      showAis();
      showItsModels();
      showWords();
    }

    function showItsModels() {
      $("older-on").checked = find(uses(crew()[at])).newer !== "";
      showModels();
      showEfforts();
    }

    function draw() {
      // The nameplate strikes out a zero, as the droid's badge does.
      $("models-title").textContent = `${ai.name.replaceAll("0", "Ø")} models`;
      $("crew-face").src = picture(ai.value);
      $("crew-ai").textContent = ai.details.title;
      $("crew-maker").textContent = ai.details.maker;
      const coins = (role) => mixes(ai) ? [coin(uses(role).ai)] : [];
      const tiles = crew().map((role) => radio("crew-tile", ...coins(role), element("b", role.name),
        part("span", "uses", element("b", ""), element("small", ""), element("em", ""))));
      $("crew").replaceChildren(...tiles);
      roles = radios(tiles, crew().map((role) => ({ value: role.value })), crew()[at].value, (value) => {
        play("click");
        at = crew().findIndex((role) => role.value === value);
        turnTo(false);
      });
      // The lit role is the picked one already, so pressing it to leave the connection does this.
      tiles.forEach((tile, number) => tile.addEventListener("click", () => {
        if (linking && number === at) { play("click"); turnTo(false); }
      }));
      $("link").hidden = !ai.connects;
      showCrew();
      // One that can't be used yet opens where that is put right.
      turnTo(Boolean(ai.connects) && (Boolean(problems()[ai.value]) || !usualOf(crew()[at], ai).model));
    }

    // -- presses ---------------------------------------------------------- //

    $("link-tile").addEventListener("click", () => { if (!linking) { play("click"); turnTo(true); } });
    $("older-on").addEventListener("change", showModels);  // the page plays its sound
    $("use-newer").addEventListener("click", () => {
      const role = crew()[at], now = uses(role);
      edit(() => giveModel(role, find({ ...now, model: find(now).newer })));
      showCrew();
      showRole();
      roles.focus();  // the key that was pressed has gone
    });
    $("spread").addEventListener("click", () => {
      const now = uses(crew()[at]);
      edit(() => { for (const role of crew()) if (role !== judged()) give(role, now); });
      showCrew();
    });
    $("usual").addEventListener("click", () => {
      edit(() => { sets.delete(ai.value); unread.delete(ai.value); });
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
      // The AIs, the picked one, what the box starts with, and what was kept for each droid. A
      // `text` of null means nothing says what this one's crew is, so it is what was kept.
      load(all, picked, text, byVariable, kept = {}) {
        choices = all;
        sets = new Map();
        unread = new Map();
        for (const choice of choices) if (choice.crew?.length && kept[choice.value]) take(kept[choice.value], choice);
        filled = Boolean(byVariable && text);
        this.show(picked);
        if (text !== null) this.value = text;
      },
      // Another AI was picked. Each keeps its own, because no AI has another's models.
      show(value) {
        ai = choiceOf(value) ?? null;
        at = 0;
        pane.of(ai?.connects ? value : null);
        this.learnAll();
        changed();
      },
      // Has every AI that the picked one's roles can have say its models, if it hasn't yet.
      learnAll() {
        if (this.usable) for (const one of new Set([...inUse(), ...offered().map((choice) => choice.value)])) learn(one);
      },
      // The connections of these AIs changed, so they can have other models and another usual crew.
      // What was picked stays. The choices are changed in place, as the hold has them too.
      renew(fresh) {
        for (const { value, crew: team, details } of fresh) {
          const choice = choiceOf(value);
          if (!choice) continue;
          Object.assign(choice, { crew: team, details });
          sets.set(value, new Map([...mine(choice)].filter(([name, one]) => !usual(roleOf(choice, name), one, choice))));
          lists.delete(value);
          asking.delete(value);
        }
        this.learnAll();
        if ($("models").open) showCrew();
        changed();
      },
      get usable() { return crew().length > 0; },
      // The AIs that would do the work.
      get ais() { return inUse(); },
      get mixed() { return ai !== null && mixes(ai); },
      // What stops each droid. A mix is stopped by what stops any AI in it.
      withMixes(known) {
        const mixed = choices.filter(mixes).map((mix) => (
          [mix.value, inUse(mix).map((value) => known[value]).filter(Boolean).join(". ")]));
        return { ...known, ...Object.fromEntries(mixed.filter(([, problem]) => problem)) };
      },
      // What the picked one's crew has that isn't usual, in words, or nothing.
      get news() { return unread.has(ai?.value) ? CANT_READ : mine().size ? `${mine().size} changed.` : ""; },
      // What stops the AIs has changed.
      problemsChanged() { if ($("models").open) { showLink(); showWords(); } },
      // What the hologram says of this droid: the models its roles have now, not only the
      // usual ones. While they are `fixed`, what was picked for another droid isn't used.
      details(choice, fixed) {
        if (!choice.crew?.length || (fixed && choice !== ai)) return choice.details;
        const rows = choice.crew.map((role) => {
          const now = uses(role, choice), model = find(now, choice);
          return [role.name, model.name, effortOf(now, model)].filter(Boolean);
        });
        return { ...choice.details, rows, note: noteOf(choice, fixed) };
      },
      async open() {
        const wanted = ai;
        await Promise.all(inUse().map(learn));
        // The lists can take seconds, and another dialog may be open by now.
        if (locked || ai !== wanted || document.querySelector("dialog[open]")) return;
        pane.forget();
        draw();
        $("models").showModal();
        light($("models"));
        pane.look();  // its tile says how safe it is, even while a role is showing
        if (linking) $("link-tile").focus();
        else roles.focus();
      },
      get value() {
        if (unread.has(ai?.value)) return unread.get(ai.value);
        // Left empty, the variable would fill it again. A lone comma sets nothing.
        return written() || (filled ? "," : "");
      },
      set value(text) {
        if (ai === null) return;
        if (take(text, ai)) unread.delete(ai.value);
        else unread.set(ai.value, text);
        changed();
      },
      set disabled(state) {
        locked = state;
        if (locked && $("models").open) $("models").close();
      },
    };
  }

  return { on };
})();
