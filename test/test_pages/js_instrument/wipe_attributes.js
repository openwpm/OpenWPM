const root = document.documentElement;
new Image().src = `/attributes-${root.getAttributeNames().join()}`;
window.addEventListener("load", () => {
  for (const name of root.getAttributeNames()) {
    root.removeAttribute(name);
  }
});
