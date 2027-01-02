// Only a running background script can provide the answer
browser.runtime.sendMessage(null).then((answer) => {
  document.documentElement.dataset.seedExtension = answer;
});
