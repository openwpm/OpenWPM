const forged = {
  "no time": { timeStamp: undefined },
  text: { timeStamp: "yesterday" },
  "out of range": { timeStamp: 1e300 },
  "valid time": { timeStamp: 1e12 },
  "other origin": { documentUrl: "https://victim.example/" },
  getter: {
    get documentUrl() {
      return "https://victim.example/";
    },
  },
  "no URL": { documentUrl: {} },
  about: { documentUrl: "about:blank" },
  "own origin": { documentUrl: window.origin + "/test_pages/forged" },
};
const dispatch = document.dispatchEvent.bind(document);
document.dispatchEvent = (event) => {
  for (const { content } of event.detail ?? []) {
    Object.defineProperties(
      content,
      Object.getOwnPropertyDescriptors(forged[content.value] ?? {}),
    );
  }
  return dispatch(event);
};
for (const value in forged) {
  window.name = value;
}
window.name = Date.now();
