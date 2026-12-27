// Answers one request itself and leaves the others to the network.
addEventListener("install", () => skipWaiting());
addEventListener("activate", (event) => event.waitUntil(clients.claim()));
addEventListener("fetch", (event) => {
  if (event.request.url.endsWith("from_worker")) {
    event.respondWith(new Response("made up"));
  }
});
