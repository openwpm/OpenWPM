function worker_xhr() {
  const xhr = new XMLHttpRequest();
  xhr.open("GET", "test_script.js?worker_xhr");
  xhr.send();
}
function worker_sync_xhr() {
  const xhr = new XMLHttpRequest();
  xhr.open("GET", "test_script.js?worker_sync_xhr", false);
  xhr.send();
}
onmessage = () => {
  worker_xhr();
  worker_sync_xhr();
};
postMessage("loaded");
