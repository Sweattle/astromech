// The splash screen. This runs in the head, so it is decided before the first paint.
"use strict";

const PanelSplash = (() => {
  const LEAST_MS = 1800, FADE_MS = 200, MOST_MS = 10000;
  const RELOAD_AS = "astromech-reloading";
  // A reload that was called off leaves its mark, which mustn't count for good.
  const MARK_LASTS_MS = 30000;
  const root = document.documentElement;
  let up = false, leaving = false, since = 0, limit = 0, next = 0;

  function gone() {
    up = false;
    clearTimeout(limit);
    clearTimeout(next);
    root.classList.remove("splashing");
    root.classList.remove("splash-going");
  }

  function leave() {
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) return gone();
    root.classList.add("splash-going");
    next = setTimeout(gone, FADE_MS);  // a transition may never end
  }

  // The first answer is drawn.
  function ready() {
    if (!up || leaving) return;
    leaving = true;
    const left = LEAST_MS - (performance.now() - since);
    if (left > 0) next = setTimeout(leave, left);
    else leave();
  }

  function markReload() {
    try { sessionStorage.setItem(RELOAD_AS, String(Date.now())); } catch { /* it shows again */ }
  }

  let marked = 0;
  try {
    marked = Number(sessionStorage.getItem(RELOAD_AS));
    sessionStorage.removeItem(RELOAD_AS);
  } catch { /* with no storage, it shows */ }
  if (Date.now() - marked > MARK_LASTS_MS) {
    up = true;
    since = performance.now();
    root.classList.add("splashing");
    limit = setTimeout(gone, MOST_MS);
  }

  return { ready, gone, markReload };
})();
