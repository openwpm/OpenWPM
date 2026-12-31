// Run by stealth_worker_creation.html, whose query picks the behaviour.
if (self.SharedWorkerGlobalScope) {
    onconnect = (e) => e.ports[0].postMessage("shared");
} else if (location.search === "?nested") {
    const inner = new Worker("stealth_worker_creation.js?inner");
    inner.onmessage = (e) => postMessage("nested " + e.data);
} else {
    postMessage(location.search);
}
