const state = location.search.slice(1);

addEventListener("install", (event) => {
  setInterval(() => fetch(`/test_pages/shared/test_image.png?not-active`), 100);
  if (state === "installing") {
    event.waitUntil(new Promise(() => {}));
  }
});
