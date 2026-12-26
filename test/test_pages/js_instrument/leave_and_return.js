window.addEventListener("pageshow", () => {
  // Without the bfcache this script runs again on return.
  if (sessionStorage.getItem("left")) {
    document.title = "Returned";
    return;
  }
  sessionStorage.setItem("left", "1");
  setTimeout(() => (location.href = "go_back.html"), 300);
});
