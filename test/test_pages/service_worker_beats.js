// Fetches after its page has gone: for ever, or for 20 s once unregistered.
const beat = () => fetch(`/test_pages/shared/test_image.png?beat`);

addEventListener("install", () => skipWaiting());
addEventListener("activate", (event) => event.waitUntil(clients.claim()));
addEventListener("message", (event) => {
  const { unregister } = event.data;
  if (unregister) {
    event.waitUntil(registration.unregister());
  }
  event.waitUntil(
    new Promise((resolve) => {
      setInterval(beat, 100);
      event.source.postMessage("beating");
      if (unregister) {
        setTimeout(resolve, 20000);
      }
    }),
  );
});
