// Where a droid is reached, for one that has to be told: a pane in the model picker. It draws
// whatever boxes and models the server says there are, and knows no droid by name.
"use strict";

const ConnectionPane = (() => {
  // `ask` talks to the server and `play` makes a sound. `told` is called when there is
  // something new to show on the pane's tile, and `changed` when the droid's models may have.
  function on({ ask, play, told, changed }) {
    let droid = null;         // whose connection this is
    let link = null;          // what the server last said of it
    let typed = new Map();    // box -> what was typed in it, until it has been used
    let busy = false;
    let asked = 0;            // only the newest answer counts
    let boxes = [];           // those on show: [name, input]

    function boxOf({ name, label, value, secret, kept, hint }) {
      const row = element("label", ""), input = document.createElement("input");
      input.type = secret ? "password" : "text";
      input.autocomplete = "off";
      input.spellcheck = false;
      input.value = typed.get(name) ?? value;
      input.placeholder = kept ? "Kept. Type to replace it" : hint;
      input.addEventListener("input", () => { typed.set(name, input.value); showKeys(); });
      row.append(element("span", label), input);
      boxes.push([name, input]);
      return row;
    }

    function showModels() {
      const buttons = link.models.map(({ name }) => {
        const button = element("button", "", "switch-row");
        button.type = "button";
        button.setAttribute("role", "radio");
        button.append(element("i", ""), element("b", name), element("small", ""));
        return button;
      });
      $("link-model-word").hidden = $("link-models").hidden = !buttons.length;
      $("link-models").replaceChildren(...buttons);
      radios(buttons, link.models, link.model, (model) => { play("click"); use("choose-model", { droid, model }); });
    }

    const lampNow = () => busy ? "busy" : link?.on ? link.risk || "good" : "bad";

    function showWords() {
      const lamp = lampNow();
      $("link-lamp").className = `bulb ${lamp}`;
      $("link-screen").className = lamp;
      $("link-says").textContent = busy ? "Asking which models there are..." : link?.says ?? "";
      const note = busy ? "" : link?.note ?? "";
      $("link-note").textContent = note;
      $("link-note").hidden = !note;
      showKeys();
    }

    // Something was typed that hasn't been used. A box with a secret starts empty.
    const changedHere = () => (link?.boxes ?? []).some(({ name, value }) => (typed.get(name) ?? value).trim() !== value);

    // The key that is lit is the one to press next. With nothing new to use, connecting only
    // looks again, so it is Done that is lit, or neither while a model has to be picked.
    function showKeys() {
      const needed = changedHere() || !link?.models.length;
      $("connect").disabled = busy;
      $("connect").textContent = needed ? "Connect" : "Check again";
      $("connect").classList.toggle("main", needed);
      told();
    }

    function draw() {
      boxes = [];
      $("link-boxes").replaceChildren(...link?.boxes.map(boxOf) ?? []);
      if (link === null) $("link-model-word").hidden = $("link-models").hidden = true;
      else showModels();
      showWords();
    }

    // Takes on what the server says. What was typed stays until it has been used.
    async function use(path, body) {
      const mine = ++asked, whose = droid;
      busy = true;
      showWords();
      let said = null, trouble = "";
      try { said = await ask(path, body); } catch (error) {
        trouble = error.answered ? error.message : "The panel isn't answering.";
      }
      if (mine !== asked || whose !== droid) return;
      busy = false;
      if (said === null) {
        link = { boxes: [], models: [], model: "", ...link, on: false, brief: "Not connected", says: trouble, note: "" };
        showWords();
        return;
      }
      link = said;
      if (body !== undefined && (said.on || said.models.length)) typed = new Map();
      draw();
      if (body !== undefined) changed();
    }

    $("link-pane").addEventListener("submit", (event) => {
      event.preventDefault();
      if (busy) return;
      play("click");
      use("connect", { droid, given: Object.fromEntries(boxes.map(([name, input]) => [name, input.value.trim()])) });
    });

    // Asks how it is, unless that is known.
    function look() {
      if (droid !== null && link === null && !busy) use(`connection?of=${encodeURIComponent(droid)}`);
    }

    return {
      look,
      // The server may have stopped or started since it was last asked. What was typed stays.
      forget() { if (!busy) link = null; },
      // Another droid's, or none. It is asked for when the picker opens.
      of(value) {
        if (droid === value) return;
        droid = value;
        link = null;
        typed = new Map();
        busy = false;
        asked++;
      },
      show(title) {
        $("link-who").textContent = `How ${title} is reached`;
        draw();
        look();
      },
      // What it knows of itself: nothing until it has been asked.
      get state() {
        if (link === null && !busy) return null;
        const on = Boolean(link?.on);
        return { on, lamp: lampNow(), brief: busy ? "Connecting" : link.brief, settled: on && !busy && !changedHere() };
      },
    };
  }

  return { on };
})();
