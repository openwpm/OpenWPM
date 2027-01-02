browser.runtime.onMessage.addListener(() =>
  Promise.resolve("background running"),
);
