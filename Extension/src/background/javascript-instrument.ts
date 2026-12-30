import MessageSender = browser.runtime.MessageSender;
import { DataReceiver, trackHandler } from "../lib/data-receiver";
import { incrementedEventOrdinal } from "../lib/extension-session-event-ordinal";
import { extensionSessionUuid } from "../lib/extension-session-uuid";
import { escapeString, escapeUrl } from "../lib/string-utils";
import { tabColumns } from "../lib/tabs";
import { JavascriptOperation } from "../schema";
import {
  InstrumentFailure,
  JSInstrumentRequest,
  JSLogMessageContent,
} from "../lib/js-instruments";

/**
 * Message forwarded from the content script to the background page for each
 * instrumented call/value observation. The content script formats `timeStamp`
 * before forwarding, so it is always present here.
 */
interface JsInstrumentationMessage {
  namespace?: string;
  type?: string;
  data: JSLogMessageContent & { timeStamp: string };
  documentKey?: string;
  topLevelUrl?: string;
}

/** Sent by the content script once per document, and again to retract a failure. */
interface JsInstrumentationStatus {
  namespace: "javascript-instrumentation";
  type: "status";
  failure: InstrumentFailure | null;
  documentKey: string;
}

/**
 * Where a record came from.
 *
 * Legacy instrumentation delivers records over `runtime.sendMessage`, so the
 * sender is a real `MessageSender`. The stealth instrument runs in a privileged
 * actor with no extension messaging available, so `stealthInstrument.onRecord`
 * reconstructs the same few fields in the parent process from the record's
 * browsing context (see `privileged/stealthInstrument/api.js`, `resolveSender`).
 * Only these fields were ever read.
 */
type RecordSender = Pick<MessageSender, "frameId" | "url"> & {
  tab?: Pick<browser.tabs.Tab, "id" | "windowId" | "url" | "incognito">;
};

/** The sender when its document was new; its tab may close or navigate since. */
type FirstSender = Pick<RecordSender, "tab" | "frameId">;

const firstSenderOf = ({
  tab,
  frameId,
}: MessageSender): FirstSender | undefined =>
  tab && {
    tab: {
      id: tab.id,
      windowId: tab.windowId,
      url: tab.url,
      incognito: tab.incognito,
    },
    frameId,
  };

const MAX_FIRST_SENDERS = 20000;

/**
 * How long a row waits for the result of its call (`logCallResults`). The call
 * may never return, as when Firefox stops the script.
 */
const RESULT_TIMEOUT_MS = 2000;

const urlOrigin = (url: string | undefined) => URL.parse(url ?? "")?.origin;

/** One record as delivered by the privileged stealth actor. */
interface StealthRecord {
  type: string;
  data: JSLogMessageContent & { timeStamp: string };
  sender: RecordSender;
  /** Of a call whose result follows. */
  callKey?: string;
}

interface StealthCallResult {
  type: "callResult";
  callKey: string;
  /** Absent if the call threw. */
  value?: string;
}

interface StealthProcessCrash {
  type: "processCrashed";
}

export class JavascriptInstrument {
  /**
   * Converts received call and values data from the JS Instrumentation
   * into the format that the schema expects.
   *
   * @param data
   * @param sender
   * @param firstSender
   * @param topLevelUrl
   */
  private static processCallsAndValues(
    data: JSLogMessageContent & { timeStamp: string },
    sender: RecordSender,
    firstSender?: FirstSender,
    topLevelUrl?: string,
  ) {
    const tab = sender.tab ?? firstSender?.tab;
    const frameId = sender.frameId ?? firstSender?.frameId;
    const update = tabColumns(tab) as JavascriptOperation;
    update.extension_session_uuid = extensionSessionUuid;
    update.event_ordinal = incrementedEventOrdinal();
    update.page_scoped_event_ordinal = data.ordinal;
    update.frame_id = frameId;
    update.script_url = escapeUrl(data.scriptUrl);
    update.script_line = escapeString(data.scriptLine);
    update.script_col = escapeString(data.scriptCol);
    update.func_name = escapeString(data.funcName);
    update.script_loc_eval = escapeString(data.scriptLocEval);
    update.call_stack = escapeString(data.callStack);
    update.symbol = escapeString(data.symbol);
    if (data.receiver !== undefined && data.receiver !== null) {
      update.receiver = escapeString(data.receiver);
    }
    update.operation = escapeString(data.operation);
    update.value = escapeString(data.value);
    update.time_stamp = data.timeStamp;

    // document_url is the current frame's document href, which sender.url has
    // from before any history.pushState in legacy
    // top_level_url is the top-level frame's document href
    update.document_url = escapeUrl(data.documentUrl ?? sender.url);
    if (topLevelUrl === undefined && tab) {
      // The tab's URL follows history.pushState, but also a navigation that has
      // begun since.
      let initialUrl = sender.url;
      if (frameId !== 0) {
        // Stealth has no first sender; its tab.url is already the document's.
        initialUrl = firstSender ? firstSender.tab?.url : tab.url;
      }
      const isSameOrigin = urlOrigin(tab.url) === urlOrigin(initialUrl);
      topLevelUrl = initialUrl && isSameOrigin ? tab.url : initialUrl;
    }
    if (topLevelUrl !== undefined) {
      update.top_level_url = escapeUrl(topLevelUrl);
    }

    if (data.operation === "call" && data.args && data.args.length > 0) {
      update.arguments = escapeString(JSON.stringify(data.args));
    }

    return update;
  }
  private readonly dataReceiver: DataReceiver;
  private legacy: boolean = true;
  private crawlID?: number;
  /** By tab, for its latest top-level document */
  private readonly failures = new Map<number, InstrumentFailure>();
  /** By document key */
  private readonly firstSenders = new Map<string, FirstSender>();
  /** By call key */
  private readonly awaitedResults = new Map<
    string,
    (value: string | undefined) => void
  >();

  constructor(dataReceiver: DataReceiver, legacy: boolean = true) {
    this.dataReceiver = dataReceiver;
    this.legacy = legacy;
  }

  /**
   * Start listening for messages from page/content/background scripts injected to instrument JavaScript APIs
   */
  public run(crawlID: number) {
    this.crawlID = crawlID;
    const onMessage = (
      message: JsInstrumentationMessage | JsInstrumentationStatus,
      sender: MessageSender,
    ) => {
      if (message.type === "status") {
        this.handleStatus(message as JsInstrumentationStatus, sender);
      } else if (
        message.namespace &&
        message.namespace === "javascript-instrumentation"
      ) {
        this.handleJsInstrumentationMessage(
          message as JsInstrumentationMessage,
          sender,
        );
      }
    };
    browser.runtime.onMessage.addListener(onMessage);
  }

  private handleStatus(
    { failure, documentKey }: JsInstrumentationStatus,
    sender: MessageSender,
  ) {
    const firstSender = firstSenderOf(sender);
    if (firstSender && !this.firstSenders.has(documentKey)) {
      if (this.firstSenders.size >= MAX_FIRST_SENDERS) {
        const [oldest] = this.firstSenders.keys();
        if (oldest !== undefined) {
          this.firstSenders.delete(oldest);
        }
      }
      this.firstSenders.set(documentKey, firstSender);
    }
    const tabId = sender.tab?.id;
    if (sender.frameId !== 0 || tabId === undefined) {
      return;
    }
    if (failure) {
      this.failures.set(tabId, failure);
    } else {
      this.failures.delete(tabId);
    }
  }

  /**
   * Writes the failure in the open tab, if any, to where GetCommand reads it.
   */
  public async writeStatus(visitId: number | undefined) {
    const tabs = await browser.tabs.query({});
    const openTabs = new Set(tabs.map((tab) => tab.id));
    for (const tabId of this.failures.keys()) {
      if (!openTabs.has(tabId)) {
        this.failures.delete(tabId);
      }
    }
    const [failure = null] = this.failures.values();
    await browser.profileDirIO.writeFile(
      "js_instrument_status.json",
      JSON.stringify({ visit_id: visitId, failure }),
    );
  }

  /**
   * Saves `update` once the result of its call is here, without a `value` if
   * none comes. A running handler, so the visit does not end before.
   */
  private saveWithResult(update: JavascriptOperation, callKey: string) {
    const visitId = this.dataReceiver.getVisitId();
    const result = new Promise<string | undefined>((resolve) => {
      const timer = setTimeout(resolve, RESULT_TIMEOUT_MS);
      this.awaitedResults.set(callKey, (value) => {
        clearTimeout(timer);
        resolve(value);
      });
    });
    const save = async () => {
      const value = await result;
      this.awaitedResults.delete(callKey);
      // NULL, as "" is a result
      update.value = value === undefined ? undefined : escapeString(value);
      this.dataReceiver.saveRecord("javascript", update, visitId);
    };
    trackHandler(this.dataReceiver, "call result", save());
  }

  public handleJsInstrumentationMessage(
    message: JsInstrumentationMessage,
    sender: RecordSender,
    callKey?: string,
  ) {
    switch (message.type) {
      case "logCall":
      case "logValue": {
        const { documentKey } = message;
        const update = JavascriptInstrument.processCallsAndValues(
          message.data,
          sender,
          documentKey === undefined
            ? undefined
            : (this.firstSenders.get(documentKey) ?? {}),
          message.topLevelUrl,
        );
        update.browser_id = this.crawlID;
        if (callKey) {
          this.saveWithResult(update, callKey);
        } else {
          this.dataReceiver.saveRecord("javascript", update);
        }
        break;
      }
    }
  }

  /**
   * Starts collection: legacy registers content scripts, stealth enables the
   * privileged actor, which also reaches realms no content script runs in.
   */
  public async register(
    testing?: boolean,
    jsInstrumentationSettings?: JSInstrumentRequest[],
  ) {
    if (!this.legacy) {
      const onRecord = (
        record: StealthRecord | StealthCallResult | StealthProcessCrash,
      ) => {
        if (record.type === "processCrashed") {
          for (const settle of this.awaitedResults.values()) {
            settle(undefined);
          }
        } else if ("data" in record) {
          this.handleJsInstrumentationMessage(
            { namespace: "javascript-instrumentation", ...record },
            record.sender,
            record.callKey,
          );
        } else {
          const { callKey, value } = record as StealthCallResult;
          this.awaitedResults.get(callKey)?.(value);
        }
      };
      browser.stealthInstrument.onRecord.addListener(onRecord);
      // Rejects if the actor could not be set up, which fails the browser's
      // start like a rejected content-script registration.
      try {
        await browser.stealthInstrument.enable(jsInstrumentationSettings);
      } catch (error) {
        this.dataReceiver.logError("Stealth instrument actor: " + error);
        throw error;
      }
      return;
    }

    const contentScriptConfig = {
      testing,
      jsInstrumentationSettings,
    };
    // TODO: Avoid using window to pass the content script config
    await browser.contentScripts.register({
      js: [
        {
          code: `window.openWpmContentScriptConfig = ${JSON.stringify(
            contentScriptConfig,
          )};`,
        },
      ],
      matches: ["<all_urls>"],
      allFrames: true,
      runAt: "document_start",
      matchAboutBlank: true,
    });
    return browser.contentScripts.register({
      js: [{ file: "/content.js" }],
      matches: ["<all_urls>"],
      allFrames: true,
      runAt: "document_start",
      matchAboutBlank: true,
    });
  }
}
