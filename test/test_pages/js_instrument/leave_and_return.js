window.addEventListener("load", () => {
  // Without the bfcache this runs again on return.
  if (!sessionStorage.getItem("left")) {
    sessionStorage.setItem("left", "1");
    setTimeout(() => (location.href = "go_back.html"), 300);
  }
});
