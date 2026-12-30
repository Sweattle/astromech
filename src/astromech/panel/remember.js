// Remembers this browser, so a page can be given the panel's key without the link. What is
// kept here is a key that can sign but can't be read back out.
"use strict";

const PanelRemember = (() => {
  const hex = (bytes) => [...new Uint8Array(bytes)].map((byte) => byte.toString(16).padStart(2, "0")).join("");

  // One record for each panel, kept under its id.
  function inStore(mode, work) {
    return new Promise((give, fail) => {
      const opening = indexedDB.open("astromech", 1);
      opening.onupgradeneeded = () => opening.result.createObjectStore("browsers", { keyPath: "panel" });
      opening.onerror = () => fail(opening.error);
      opening.onsuccess = () => {
        const database = opening.result;
        try {
          const doing = database.transaction("browsers", mode);
          const asked = work(doing.objectStore("browsers"));
          doing.oncomplete = () => { database.close(); give(asked.result); };
          doing.onabort = () => { database.close(); fail(doing.error); };
        } catch (error) {  // a browser may refuse at once to keep a key
          database.close();
          fail(error);
        }
      };
    });
  }

  const kept = (panel) => inStore("readonly", (all) => all.get(panel));

  async function post(path, body) {
    const answer = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!answer.ok) throw new Error("not signed in");
    return answer.json();
  }

  // The panel's key, or "" if this browser can't sign in. It tries once.
  async function signIn() {
    try {
      if (typeof indexedDB === "undefined") return "";
      const { panel, number } = await post("challenge", {});
      const record = await kept(panel);
      if (!record) return "";
      const signed = new TextEncoder().encode(JSON.stringify([panel, record.browser, number]));
      const proof = hex(await crypto.subtle.sign("HMAC", record.key, signed));
      return (await post("sign-in", { browser: record.browser, number, proof })).key;
    } catch {
      return "";
    }
  }

  // `ask` sends the panel's key with what it asks.
  async function remember(ask) {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    const key = await crypto.subtle.importKey("raw", bytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const { panel, browser } = await ask("remember", { secret: hex(bytes) });
    bytes.fill(0);
    const record = { panel, browser, key };
    let replaced;
    try {
      // Read and replaced in one go, as another tab may have remembered it meanwhile.
      replaced = await inStore("readwrite", (all) => {
        const before = all.get(panel);
        all.put(record);
        return before;
      });
    } catch (error) {
      await ask("forget", { browser }).catch(() => {});  // it could never sign in
      throw error;
    }
    // Its key is gone from here, so the panel has no use for it.
    if (replaced) await ask("forget", { browser: replaced.browser }).catch(() => {});
    return record;
  }

  // The panel first: if it can't, this browser is still remembered on both sides.
  // Another tab may have replaced the record since this page read it, so it's read again.
  async function forget(ask, { panel }) {
    const record = await kept(panel);
    if (!record) return;
    await ask("forget", { browser: record.browser });
    await inStore("readwrite", (all) => {
      const found = all.get(panel);
      found.onsuccess = () => { if (found.result?.browser === record.browser) all.delete(panel); };
      return found;
    });
  }

  return { kept, signIn, remember, forget };
})();
