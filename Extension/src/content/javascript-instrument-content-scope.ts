import {
  getInstrumentJS,
  getKeep,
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
  // The block keeps these names off the page's global scope. A function would add
  // a frame to the recorded call stacks.
  const pageScriptString = `{
// Start of js-instruments.
const getInstrumentJS = ${getInstrumentJS};
// End of js-instruments.

// Start of custom instrumentRequests.
const jsInstrumentationSettings = ${JSON.stringify(jsInstrumentationSettings)};
// End of custom instrumentRequests.

// Start of anonymous function from javascript-instrument-page-scope.ts
(${pageScript}(getInstrumentJS, jsInstrumentationSettings, (${getKeep})()));
// End.
}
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
/** Tells the background which document a message is from */
const documentKey = Math.random().toString();

// Not through the DOM, where the page could see and remove it.
function reportStatus(failure: InstrumentFailure | null) {
  currentFailure = failure;
  browser.runtime.sendMessage({
    namespace: "javascript-instrumentation",
    type: "status",
    failure,
    documentKey,
  });
}

// Back from the bfcache, where another document's status replaced this one's.
window.addEventListener("pageshow", (e) => {
  if (e.persisted) {
    reportStatus(currentFailure);
  }
});

const originOf = (url: string) => URL.parse(url)?.origin ?? "null";

/** Undefined if the page has forged it with another origin, or has none itself. */
function sameOriginUrl(url: unknown): string | undefined {
  const origin = originOf(document.URL);
  return typeof url === "string" &&
    origin !== "null" &&
    originOf(url) === origin
    ? url
    : undefined;
}

/** Undefined if the top-level document is of another origin. */
function topLevelUrl(documentUrl: string | undefined): string | undefined {
  if (window === window.top) {
    return documentUrl ?? document.URL;
  }
  try {
    return window.top?.document.URL;
  } catch {
    return undefined;
  }
}

/** Now, if the page has forged a record without a valid time. */
function isoTime(milliseconds: unknown): string {
  const time = new Date(typeof milliseconds === "number" ? milliseconds : NaN);
  return (isNaN(time.getTime()) ? new Date() : time).toISOString();
}

function emitMsg(type: string, msg: InstrumentMessage["content"]) {
  const documentUrl = sameOriginUrl(msg.documentUrl);
  browser.runtime.sendMessage({
    namespace: "javascript-instrumentation",
    type,
    data: { ...msg, timeStamp: isoTime(msg.timeStamp), documentUrl },
    documentKey,
    topLevelUrl: topLevelUrl(documentUrl),
  });
}

const eventId = Math.random().toString();

// listen for messages from the script we are about to insert
interface InstrumentMessage {
  type: string;
  content: { timeStamp: string | number; documentUrl: string };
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
