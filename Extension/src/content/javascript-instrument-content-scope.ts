import {
  getInstrumentJS,
  InstrumentFailure,
  JSInstrumentRequest,
} from "../lib/js-instruments";
import { pageScript } from "./javascript-instrument-page-scope";
import { openWpmContentScriptConfig } from "../types/javascript-instrument";

function getPageScriptAsString(
  jsInstrumentationSettings: JSInstrumentRequest[],
): string {
  // The JS Instrument Requests are setup and validated python side
  // including setting defaults for logSettings. See JSInstrumentation.py
  const pageScriptString = `
// Start of js-instruments.
${getInstrumentJS}
// End of js-instruments.

// Start of custom instrumentRequests.
const jsInstrumentationSettings = ${JSON.stringify(jsInstrumentationSettings)};
// End of custom instrumentRequests.

// Start of anonymous function from javascript-instrument-page-scope.ts
(${pageScript}(getInstrumentJS, jsInstrumentationSettings));
// End.
  `;
  return pageScriptString;
}

// Whether the policy allows neither script elements nor inline handlers.
// Firefox reports policies without the duplicate directives that CSP ignores.
function forbidsAllScripts(policy: string): boolean {
  const directives = new Map(
    policy.split(";").map((directive) => {
      const [name, ...sources] = directive.trim().split(/\s+/);
      return [name, sources];
    }),
  );
  const sourcesOf = (name: string) =>
    directives.get(name) ??
    directives.get("script-src") ??
    directives.get("default-src");
  return (
    !!sourcesOf("script-src-elem")?.every((source) =>
      ["'none'", "'report-sample'"].includes(source),
    ) &&
    // Handlers need 'unsafe-inline' or 'unsafe-hashes'.
    !!sourcesOf("script-src-attr")?.every(
      (source) => !source.startsWith("'unsafe-"),
    )
  );
}

function insertScript(
  pageScriptString: string,
  eventId: string,
  testing: boolean = false,
) {
  const parent = document.documentElement;
  // createElement would yield an inert, namespaceless element in SVG and XML.
  const script = document.createElementNS(
    "http://www.w3.org/1999/xhtml",
    "script",
  ) as HTMLScriptElement;
  script.text = pageScriptString;
  script.async = false;
  script.setAttribute("data-event-id", eventId);
  script.setAttribute("data-testing", `${testing}`);
  parent.insertBefore(script, parent.firstChild);
  parent.removeChild(script);
  // Inline scripts run synchronously on insertion.
  const result = script.getAttribute("data-result");
  if (result !== null) {
    reportStatus(JSON.parse(result));
    return;
  }
  // Where the page cannot run scripts either, there is nothing to record.
  if (window.matchMedia("(scripting: none)").matches) {
    reportStatus(null); // e.g. CSP sandbox without allow-scripts
    return;
  }
  reportStatus({
    message:
      "page script: it did not run, e.g. because a CSP blocks inline scripts",
    blocked: true,
  });
  // Only the violation event, which is dispatched later, exposes the policy.
  // A page can fake this by adding such a policy itself, in a <meta>.
  window.addEventListener(
    "securitypolicyviolation",
    (e) => {
      if (
        e.isTrusted &&
        e.disposition === "enforce" &&
        forbidsAllScripts(e.originalPolicy)
      ) {
        reportStatus(null);
      }
    },
    true,
  );
}

let currentFailure: InstrumentFailure | null = null;
/** The background's reply to the first status, sent back with each record */
let firstSender: unknown;

// Not through the DOM, where the page could see and remove it.
function reportStatus(failure: InstrumentFailure | null) {
  currentFailure = failure;
  void (async () => {
    const reply = await browser.runtime.sendMessage({
      namespace: "javascript-instrumentation",
      type: "status",
      failure,
    });
    firstSender ??= reply;
  })();
}

// Back from the bfcache, where another document's status replaced this one's.
window.addEventListener("pageshow", (e) => {
  if (e.persisted) {
    reportStatus(currentFailure);
  }
});

/** Undefined if the top-level document is of another origin. */
function topLevelUrl(): string | undefined {
  try {
    return window.top?.document.URL;
  } catch {
    return undefined;
  }
}

function emitMsg(type: string, msg: { timeStamp?: string }) {
  msg.timeStamp = new Date().toISOString();
  browser.runtime.sendMessage({
    namespace: "javascript-instrumentation",
    type,
    data: msg,
    firstSender,
    topLevelUrl: topLevelUrl(),
  });
}

const eventId = Math.random().toString();

// listen for messages from the script we are about to insert
interface InstrumentMessage {
  type: string;
  content: { timeStamp?: string };
}

document.addEventListener(eventId, (e: Event) => {
  // pass these on to the background page
  (e as CustomEvent<InstrumentMessage[]>).detail.forEach((msg) => {
    emitMsg(msg.type, msg.content);
  });
});

export const injectJavascriptInstrumentPageScript = (
  contentScriptConfig: openWpmContentScriptConfig,
) => {
  insertScript(
    getPageScriptAsString(contentScriptConfig.jsInstrumentationSettings),
    eventId,
    contentScriptConfig.testing,
  );
};
