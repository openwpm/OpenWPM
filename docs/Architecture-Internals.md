# Architecture Internals

This document describes OpenWPM's internal architecture in detail: process
model, communication channels, timeouts, and coupling points. For a high-level
overview, see [Platform-Architecture.md](Platform-Architecture.md).

## Process Model

```
Main Process (TaskManager)
  ├── StorageController Process (asyncio TCP server)
  │   ├── StructuredStorageProvider (SQLite/Parquet/S3/GCS)
  │   └── UnstructuredStorageProvider (LevelDB/Gzip/S3/GCS)
  ├── BrowserManager Process 1..N
  │   ├── Selenium WebDriver → Firefox
  │   └── WebExtension (HTTP/Cookie/JS/Nav/DNS instrumentation)
  ├── MPLogger Process (log aggregation)
  └── Watchdog Threads (memory/process monitoring)
```

The **TaskManager** is the user-facing entry point. It spawns:

- A **StorageController** in a child process, which runs an asyncio TCP server
  to receive data from both the WebExtension (JSON serialization) and the
  TaskManager itself (dill serialization via `DataSocket`).
- One or more **BrowserManager** child processes, each driving a Firefox instance
  via Selenium WebDriver. Each browser loads the OpenWPM WebExtension for
  instrumentation.
- An **MPLogger** thread for centralized log aggregation.
- **Watchdog threads** for memory and process monitoring.

## Communication Channels

| Channel | Direction | Mechanism | Pattern |
|---------|-----------|-----------|---------|
| TaskManager → BrowserManager | `command_queue` (`mp.Queue`) | Request (one command at a time) |
| BrowserManager → TaskManager | `status_queue` (`mp.Queue`) | Reply (`"OK"` / `"RESTART"` / `"FAILED"` / `"BLOCKED"` / `"CRITICAL"` / `"NETERROR"`) |
| BrowserManager → Extension | TCP socket (JSON) | Fire-and-forget, except `Settle` |
| Extension → StorageController | TCP socket (JSON) | Fire-and-forget |
| TaskManager → StorageController | `DataSocket` (TCP, dill), one per browser and one for the crawl's configuration | Fire-and-forget, except `confirm_visit` |
| StorageController → TaskManager | `status_queue` (`mp.Queue`) | Periodic push (every 5s) |
| StorageController → TaskManager | `completion_queue` (`mp.Queue`) | Polled by callback thread (every 1s/5s) |
| TaskManager → StorageController | `shutdown_queue` (`mp.Queue`) | One-shot signal |
| Extension startup → BrowserManager | File-based (`extension_port.txt`) | Polling every 0.1s for 5s |

Three channels have replies. The TaskManager sends the BrowserManager one command,
then blocks until exactly one status arrives in the `status_queue`. After
`FinalizeCommand`, `DataSocket.confirm_visit` asks the StorageController whether the
visit is saved:

| Answer | When | Consequence |
|---|---|---|
| `SAVED` | The extension has finalized the visit, which it does once its event handlers are done, and all records received so far are written (SQLite) or in the batch (Parquet, S3, GCS). The files they refer to are written | The visit counts |
| `LOST` | The same, but a record or file was lost, or a message of the browser was unreadable. The log has the cause | The visit fails and its later commands, e.g. `dump_profile`, are skipped. The browser goes on |
| `DISCONNECTED` | The browser's connection closed before that, noticed within 5 s | The visit fails, the browser restarts |
| `SILENT` | Nothing came from the browser for 15 s, and nothing of it is being read or stored | The same |
| `UNKNOWN` | No answer within 300 s | The same |

"Fails" means that the visit counts towards `failure_limit`. The callback of a
`CommandSequence` comes from the StorageController, once the batch is written. It
can still report success if the visit's end arrives after `SILENT` or `UNKNOWN`.
A file that cannot be stored fails the browser's next visit if it arrives after the
end of its own, because it carries no visit id.

The files of a visit are stored up to 8 at a time while its records are read. A
connection with more than 64 MB of files waiting is not read until one is stored.
If S3 or GCS cannot be reached, a file that failed is tried again for up to 250 s, so that
its visit is usually `LOST` before it is `UNKNOWN`. With many files, or a server that
accepts connections and never answers, it can end as `UNKNOWN`. Errors that would come
again, such as wrong credentials, are not repeated, nor is anything once storage shuts
down.

While `LevelDbProvider` cannot write, e.g. on a full disk, every visit that ends is
`LOST`, also one without files.

`SAVED` does not cover what arrives later (from a handler that the extension stopped
waiting for, which it logs, or the `crawl_history` row of a `dump_profile` after the
visit) or on a connection that a custom command opened itself.

The next visit starts at once, so an event that comes late and belongs to no request
(cookies, storage, JavaScript, navigation) gets the next visit's id. `http_*` and
`dns_responses` rows keep the visit of their request.

The extension answers `Settle` on the same connection once the closed pages of a visit
have no window, content process, request, event handler or unfinished service worker
setup left and nothing has happened for 0.5 s, or when the given limit is over. The
answer names what is still open. Processes are counted once all windows are closed.
Firefox checks the script of a page's service worker 1 s after the page has loaded, also
if it has closed by then. So a page with an active service worker counts until 2 s after
its closing.
Nothing shows whether a running service worker still has work to do, so it is not ended
before 5 s after the closing. A page with service workers and a request without an end
waits twice, as `EndServiceWorkersCommand` asks again.

Without an answer the visit goes on, as a busy page can delay it. Whether the visit is
good depends on `Finalize`, which the extension reads after all that came before. The
browser restarts afterwards.

## Socket Wire Protocol and Security

Both the Extension → StorageController data channel and the reverse
TaskManager → Extension control channel use the same length-prefixed framing
(`openwpm/socket_interface.py`, `Extension/bundled/privileged/sockets/api.js`):
a 5-byte header (`>Lc` = big-endian `uint32` byte length + 1-byte serialization
tag) followed by the payload. The tag is one of `n` (raw bytes), `u` (UTF-8
string), `j` (JSON), or `d` (dill pickle). Payloads are framed on the **payload
byte length** (UTF-8 bytes for the `j`/`u` text frames; raw bytes for the `n`
and `d` binary frames — the `d` dill pickles are not UTF-8), and the length
field rejects payloads ≥ 4 GiB rather than
silently truncating.

### Security model (single-tenant assumption)

The sockets are **loopback-only** (`StorageController` binds
`("localhost", 0)`; the extension listener uses `init(-1, true, -1)`), bound to
**random ephemeral ports** exchanged out-of-band via the profile directory, and
**not reachable from web content or off-host**. They are, however,
**unauthenticated** — there is no per-connection token, and the first client
message is just a name string.

Consequently, any **local process running as the same (or a more privileged)
user** can, while a port is open, inject or forge framed records — and a forged
`d` (dill) frame is deserialized via `dill.loads`, an **arbitrary-code-execution
primitive** in the StorageController process. This is **acceptable for
single-tenant deployments** (the typical measurement host) but a **real risk on
shared / multi-tenant hosts**. The wire protocol is intentionally left
unchanged; hardening (auth token / dropping dill on the wire) is tracked in
[#1179](https://github.com/openwpm/OpenWPM/issues/1179).

## Timeout Inventory

| Location | Timeout | Purpose |
|----------|---------|---------|
| `BrowserManagerHandle._SPAWN_TIMEOUT` | 120s | Browser spawn per attempt |
| `CommandSequence.get()` default | 60s | Page navigation |
| `CommandSequence.screenshot()` default | 30s | Screenshot capture |
| `CommandSequence.dump_profile()` default | 120s | Profile archiving |
| `BrowserManager._start_extension` | 5s | Find `extension_port.txt` |
| `BrowserManager._start_extension` | 10s | Find `OPENWPM_STARTUP_SUCCESS.txt` |
| `BrowserManagerHandle.close_browser_manager` | 30s | Webdriver shutdown response |
| `BrowserManagerHandle.close_browser_manager` | 30s | Browser process exit |
| `StorageController.STATUS_TIMEOUT` | 120s | Storage status heartbeat, and progress if its queue is full |
| `StorageController.CONFIRM_TIMEOUT` | 300s | Answer whether a visit is saved |
| `REPORT_TIMEOUT` in `visit_event.py` | 5s | Storage's report on a failed visit |
| `StorageController.UPLOAD_TIMEOUT` | 250s | Repeating a failed upload of a file |
| `StorageController.SILENT_CHECK_INTERVAL` | 3 × 5s | Browser that sends nothing at the end of a visit, or never connects |
| `StorageController.BATCH_COMMIT_TIMEOUT` | 30s | Flush if idle |
| `StorageController.STATUS_UPDATE_INTERVAL` | 5s | Status push interval |
| `StorageController.update_completion_queue` | 5s | Completion poll interval |
| `_mark_command_sequences_complete` | 1s | Callback thread poll |
| `BrowserManagerHandle.drain` | 2s | Late records of a failed visit |
| `HANDLERS_TIMEOUT` in `loggingdb.ts` | 5s | Event handlers of the extension at the end of a visit |
| `CloseWindowsCommand.execute` | 7s | Closed pages that do not settle, again after a late window |
| `SERVICE_WORKER_GRACE` in `browser_commands.py` | 5s | Service workers that run after the closing of their pages; every visit without Fission, which hides them |
| `SETTLE_ANSWER_TIMEOUT` in `browser_commands.py` | 10s more | Extension that does not answer |
| `CloseWindowsCommand` in a `CommandSequence` | 60s | Closing the windows and both waits, each without an answer |
| `EndServiceWorkersCommand.execute` | 65s | Unregistered workers, which Firefox ends within 60s |
| `EndServiceWorkersCommand` in a `CommandSequence` | 85s | The same and 5s for their last records, for a browser that hangs |
| `FinalizeCommand` in a `CommandSequence` | 30s | Telling the extension |
| Watchdog | 10s | Check interval |
| Process watchdog buffer | 300s | Avoid killing fresh browsers |

## Coupling Analysis

### BaseCommand Coupling

Commands (in `openwpm/commands/types.py`) require concrete types: `Firefox`
webdriver, `BrowserParamsInternal`, `ManagerParamsInternal`, `ClientSocket`.
Commands cannot be executed without a real browser and extension socket.

### TaskManager.__init__ Sequencing

The constructor performs all initialization sequentially: validates config →
starts MPLogger → launches StorageController → initializes browsers → launches
browsers → starts watchdog → starts storage logger → saves config → starts
callback thread. Any test touching TaskManager must pay all these costs.
