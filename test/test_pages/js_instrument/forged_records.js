const forged = {
  "no time": { timeStamp: undefined },
  text: { timeStamp: "yesterday" },
  "out of range": { timeStamp: 1e300 },
  "valid time": { timeStamp: 1e12 },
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
