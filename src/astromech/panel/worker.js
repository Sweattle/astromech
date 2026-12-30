// Shows "The panel isn't running" when the panel doesn't answer a page load. That page and
// what draws it are all it keeps, so an old version of the panel can't linger.
"use strict";

const OURS = "astromech-away-";
const CACHE = `${OURS}1`;  // a new number whenever a kept file changes
// Each has a query that nothing in the panel asks with, so the panel's own requests pass by.
const PAGE = "/away.html?away";
const NEEDS = [
  "/away.css?away",
  "/away.js?away",
  "/parts/plate.webp?away",
  "/parts/nameplate.webp?away",
  "/parts/screen.webp?away",
  "/parts/key.webp?away",
];

addEventListener("install", (event) => {
  skipWaiting();
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll([PAGE, ...NEEDS])));
});

addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((names) => Promise.all(
    names.filter((name) => name.startsWith(OURS) && name !== CACHE).map((name) => caches.delete(name)))));
});

addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.mode === "navigate") {
    // Any answer is passed on, an error too. Only no answer at all shows the kept page.
    event.respondWith(fetch(request).catch(() => caches.match(PAGE, { cacheName: CACHE })));
    return;
  }
  const { origin, pathname, search } = new URL(request.url);
  const asked = pathname + search;
  if (origin !== location.origin || !NEEDS.includes(asked)) return;
  event.respondWith(caches.match(asked, { cacheName: CACHE }).then((kept) => kept ?? fetch(request)));
});
