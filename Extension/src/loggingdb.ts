import * as socket from "./socket";
import { forgetHandlers, handlersDone } from "./lib/data-receiver";
import { noteActivity, settled } from "./lib/settling";
import { escapeString, Uint8ToBase64 } from "./lib/string-utils";

/**
 * Control message exchanged over the listening socket. In the legacy path the
 * peer may instead send a bare visit id (number or numeric string), which is
 * why the callback also handles non-object payloads.
 */
interface VisitControlMessage {
  action?: "Initialize" | "Settle" | "Finalize" | "JSInstrumentStatus";
  visit_id?: number;
  browser_id?: number | null;
  success?: boolean;
  /** Of Settle, returned with its answer. */
  request?: number;
  unfinished_handlers?: string[];
  /** Of the visit's span, only with tracing. */
  traceparent?: string;
  /** Of Settle, in ms. */
  timeout?: number;
}

// Well below the 15 s after which the storage controller calls a browser silent
const HANDLERS_TIMEOUT = 5000;

let crawlID: number | null = null;
let visitID: number | null = null;
let debugging = false;
/** Sent along with the log messages of a visit. */
let traceparent: string | undefined;
let storageController: socket.SendingSocket | null = null;
let logAggregator: socket.SendingSocket | null = null;
let listeningSocket: socket.ListeningSocket | null = null;

type StatusRequestHandler = (visitId: number | undefined) => Promise<void>;
let jsInstrumentStatusHandler: StatusRequestHandler | null = null;

export const onJSInstrumentStatusRequest = function (
  handler: StatusRequestHandler,
) {
  jsInstrumentStatusHandler = handler;
};

/** Without an answer the visit would end with a restart and no cause in the log. */
const settledOrTimeout = async (visitId: number | null, timeout: number) => {
  const limit = new Promise((resolve) => setTimeout(resolve, timeout));
  try {
    return await settled(visitId, timeout);
  } catch (error) {
    logError(`Cannot tell what is open: ${error}\n${(error as Error).stack}`);
    await limit;
    return ["unknown"];
  }
};

const listeningSocketCallback = async (
  data: unknown,
  sender: socket.SendingSocket,
) => {
  // This works even if data is an int
  const message = data as VisitControlMessage;
  const action = message.action;
  let newVisitID = message.visit_id ?? null;
  switch (action) {
    case "Initialize":
      if (visitID) {
        logWarn("Set visit_id while another visit_id was set");
      }
      visitID = newVisitID;
      traceparent = message.traceparent;
      message.browser_id = crawlID ?? null;
      storageController?.send(JSON.stringify(["meta_information", message]));
      break;
    case "Settle": {
      const open = await settledOrTimeout(newVisitID, message.timeout ?? 0);
      sender.send(
        JSON.stringify({ action: "Settled", request: message.request, open }),
      );
      break;
    }
    case "Finalize": {
      if (!visitID) {
        logWarn("Received Finalize while no visit_id was set");
      }
      if (newVisitID !== visitID) {
        logError(
          "Received Finalize but visit_id didn't match. " +
            `Current visit_id ${newVisitID}, received visit_id ${visitID}.`,
        );
      }
      const unfinished = [...new Set(await handlersDone(HANDLERS_TIMEOUT))];
      forgetHandlers();
      if (unfinished.length) {
        logWarn(
          `Handlers still running at the end of visit ${newVisitID}, their ` +
            `records come late or never: ${unfinished.join(", ")}`,
        );
      }
      message.browser_id = crawlID ?? null;
      message.success = true;
      message.unfinished_handlers = unfinished;
      storageController?.send(JSON.stringify(["meta_information", message]));
      if (visitID === newVisitID) {
        visitID = null;
        traceparent = undefined;
      }
      break;
    }
    case "JSInstrumentStatus":
      await jsInstrumentStatusHandler?.(message.visit_id);
      break;
    default:
      // Just making sure that it's a valid number before logging
      newVisitID = parseInt(String(data), 10);
      logDebug("Setting visit_id the legacy way");
      visitID = newVisitID;
  }
};
/** A network endpoint as a `[host, port]` tuple. */
type SocketAddress = [host: string, port: number];

export const open = async function (
  storageControllerAddress: SocketAddress | null,
  logAddress: SocketAddress | null,
  curr_crawlID: number,
) {
  if (
    storageControllerAddress == null &&
    logAddress == null &&
    curr_crawlID === 0
  ) {
    console.log("Debugging, everything will output to console");
    debugging = true;
    return;
  }
  crawlID = curr_crawlID;

  console.log("Opening socket connections...");

  // Connect to MPLogger for extension info/debug/error logging
  if (logAddress != null) {
    logAggregator = new socket.SendingSocket();
    const rv = await logAggregator.connect(logAddress[0], logAddress[1]);
    console.log("logSocket started?", rv);
  }

  // Connect to databases for saving data
  if (storageControllerAddress != null) {
    storageController = new socket.SendingSocket();
    const rv = await storageController.connect(
      storageControllerAddress[0],
      storageControllerAddress[1],
    );
    console.log("StorageController started?", rv);
  }
  storageController?.send(JSON.stringify(`Browser-${crawlID}`));
  // Listen for incoming urls as visit ids
  listeningSocket = new socket.ListeningSocket(listeningSocketCallback);
  console.log("Starting socket listening for incoming connections.");
  await listeningSocket.startListening();
  browser.profileDirIO.writeFile(
    "extension_port.txt",
    `${listeningSocket.port}`,
  );
};

// Accessor for echo mode (see Extension/src/echo.ts). The connected
// storageController SendingSocket is module-private; expose it rather than
// reaching into internals so the echo routine can reuse the live connection
// instead of opening a second one.
export const getStorageController = function (): socket.SendingSocket | null {
  return storageController;
};

const makeLogJSON = function (lvl: number, msg: string) {
  const log_json = {
    name: "Extension-Logger",
    level: lvl,
    pathname: "FirefoxExtension",
    lineno: 1,
    msg: escapeString(msg),
    args: null,
    exc_info: null,
    func: null,
    traceparent,
  };
  return log_json;
};

export const logDebug = function (msg: string) {
  // Always log to browser console
  console.log(msg);

  if (debugging) {
    return;
  }

  // Log level DEBUG == 10 (https://docs.python.org/2/library/logging.html#logging-levels)
  const log_json = makeLogJSON(10, msg);
  logAggregator?.send(JSON.stringify(["EXT", JSON.stringify(log_json)]));
};

export const logWarn = function (msg: string) {
  // Always log to browser console
  console.warn(msg);

  if (debugging) {
    return;
  }

  // Log level WARN == 30 (https://docs.python.org/2/library/logging.html#logging-levels)
  const log_json = makeLogJSON(30, msg);
  logAggregator?.send(JSON.stringify(["EXT", JSON.stringify(log_json)]));
};

export const logError = function (msg: string) {
  // Always log to browser console
  console.error(msg);

  if (debugging) {
    return;
  }

  // Log level ERROR == 40 (https://docs.python.org/2/library/logging.html#logging-levels)
  const log_json = makeLogJSON(40, msg);
  logAggregator?.send(JSON.stringify(["EXT", JSON.stringify(log_json)]));
};

/**
 * The bookkeeping fields this module reads or stamps onto every record before
 * persisting it. Instruments build concrete, fully typed records (e.g.
 * `StorageChangeRecord`); we view them through this narrow shape.
 */
interface InstrumentRecordFields {
  visit_id?: number | null;
  url?: string;
}

export const getVisitId = () => visitID;

export const saveRecord = function (
  instrument: string,
  record: object,
  visitId: number | null = visitID,
) {
  noteActivity(visitId);
  const fields = record as InstrumentRecordFields;
  fields.visit_id = visitId;

  if (!visitId && !debugging) {
    // Between visits, OpenWPM itself navigates to about:blank.
    if (instrument === "navigations" && fields.url === "about:blank") {
      logDebug(
        "Extension-" +
          crawlID +
          " : Dropping navigation to about:blank in intermediate period",
      );
      return;
    }
    logDebug(
      `Extension-${crawlID} : visitID is null while attempting to insert into table ${instrument}\n` +
        JSON.stringify(record),
    );
    fields.visit_id = -1;
  }

  // send to console if debugging
  if (debugging) {
    console.log("EXTENSION", instrument, record);
    return;
  }
  storageController?.send(JSON.stringify([instrument, record]));
};

export const saveContent = async function (
  content: string | Uint8Array,
  contentHash: string,
) {
  // Send page content to the data aggregator
  // deduplicated by contentHash in a levelDB database
  if (debugging) {
    console.log("LDB contentHash:", contentHash, "with length", content.length);
    return;
  }
  // Since the content might not be a valid utf8 string and it needs to be
  // json encoded later, it is encoded using base64 first.
  const bytes =
    typeof content === "string" ? new TextEncoder().encode(content) : content;
  const b64 = Uint8ToBase64(bytes);
  storageController?.send(JSON.stringify(["page_content", [b64, contentHash]]));
};
