import { trackHandler } from "../lib/data-receiver";
import { incrementedEventOrdinal } from "../lib/extension-session-event-ordinal";
import { extensionSessionUuid } from "../lib/extension-session-uuid";
import { HttpPostParser, ParsedPostRequest } from "../lib/http-post-parser";
import { isFromExtension } from "../lib/is-from-extension";
import { goesToServiceWorker, OpenRequests } from "../lib/open-requests";
import { PendingRequest } from "../lib/pending-request";
import { ResponseBodyListener } from "../lib/response-body-listener";
import { boolToInt, escapeString, escapeUrl } from "../lib/string-utils";
import { getTab, tabColumns } from "../lib/tabs";
import { HttpRedirect, HttpRequest, HttpResponse } from "../schema";
import { WebRequestOnBeforeSendHeadersEventDetails } from "../types/browser-web-request-event-details";
import ResourceType = browser.webRequest.ResourceType;
import RequestFilter = browser.webRequest.RequestFilter;
import BlockingResponse = browser.webRequest.BlockingResponse;
import HttpHeaders = browser.webRequest.HttpHeaders;

type SaveContentOption = boolean | string;

/**
 * Note: Different parts of the desired information arrives in different events as per below:
 * request = headers in onBeforeSendHeaders + body in onBeforeRequest
 * response = headers in onCompleted (onResponseStarted if cut off) + body via a onBeforeRequest filter
 * redirect = original request headers+body, followed by a onBeforeRedirect and then a new set of request headers+body and response headers+body
 * Docs: https://developer.mozilla.org/en-US/docs/User:wbamberg/webRequest.RequestDetails
 */

const allTypes: ResourceType[] = [
  "beacon",
  "csp_report",
  "font",
  "image",
  "imageset",
  "main_frame",
  "media",
  "object",
  "ping",
  "script",
  "speculative",
  "stylesheet",
  "sub_frame",
  "web_manifest",
  "websocket",
  "xml_dtd",
  "xmlhttprequest",
  "xslt",
  "other",
];

export { allTypes };

/** Undefined if the origin is opaque, as that of a file: page. */
const namedOrigin = (url: string) => {
  const { origin } = new URL(url);
  return origin === "null" ? undefined : escapeString(origin);
};

const readRequestHeaders = (requestHeaders: HttpHeaders = []) => {
  let referrer = "";
  const headers: string[][] = [];
  let isOcsp = false;
  for (const { name, value } of requestHeaders) {
    headers.push([escapeString(name), escapeString(value)]);
    if (
      name === "Content-Type" &&
      value?.includes("application/ocsp-request")
    ) {
      isOcsp = true;
    }
    if (name === "Referer") {
      referrer = value ?? "";
    }
  }
  return { headers, referrer, isOcsp };
};

export class HttpInstrument {
  private readonly dataReceiver: typeof import("../loggingdb");
  private responseBodyListeners = new Map<string, ResponseBodyListener>();
  private startedResponses = new Map<
    string,
    browser.webRequest._OnResponseStartedDetails
  >();

  constructor(
    dataReceiver: typeof import("../loggingdb"),
    private readonly openRequests: OpenRequests,
  ) {
    this.dataReceiver = dataReceiver;
  }

  public run(crawlID: number, saveContentOption: SaveContentOption) {
    const filter: RequestFilter = { urls: ["<all_urls>"], types: allTypes };

    /*
     * Attach handlers to event listeners
     */

    const onBeforeRequest = (
      details: browser.webRequest._OnBeforeRequestDetails,
    ) => {
      const blockingResponseThatDoesNothing: BlockingResponse = {};
      // Ignore requests made by extensions
      if (isFromExtension(details)) {
        return blockingResponseThatDoesNothing;
      }
      const pendingRequest = this.openRequests.get(details.requestId);
      pendingRequest.resolveOnBeforeRequestEventDetails(details);
      if (this.shouldSaveContent(saveContentOption, details.type)) {
        this.responseBodyListeners.set(
          details.requestId,
          new ResponseBodyListener(details),
        );
      }
      return blockingResponseThatDoesNothing;
    };
    browser.webRequest.onBeforeRequest.addListener(
      onBeforeRequest,
      filter,
      this.isContentSavingEnabled(saveContentOption)
        ? ["requestBody", "blocking"]
        : ["requestBody"],
    );

    const onBeforeSendHeaders = (
      baseDetails: browser.webRequest._OnBeforeSendHeadersDetails,
    ) => {
      // Firefox augments the event details with frameAncestors, which is not
      // part of the upstream @types definition.
      const details = baseDetails as WebRequestOnBeforeSendHeadersEventDetails;
      // Ignore requests made by extensions
      if (isFromExtension(details)) {
        return;
      }
      const pendingRequest = this.openRequests.get(details.requestId);
      pendingRequest.resolveOnBeforeSendHeadersEventDetails(details);
      trackHandler(
        this.dataReceiver,
        "onBeforeSendHeaders",
        this.onBeforeSendHeadersHandler(
          details,
          pendingRequest,
          crawlID,
          incrementedEventOrdinal(),
        ),
      );
    };
    browser.webRequest.onBeforeSendHeaders.addListener(
      onBeforeSendHeaders,
      filter,
      ["requestHeaders"],
    );

    const onBeforeRedirect = (
      details: browser.webRequest._OnBeforeRedirectDetails,
    ) => {
      // Ignore requests made by extensions
      if (isFromExtension(details)) {
        return;
      }
      if (goesToServiceWorker(details)) {
        this.responseBodyListeners.delete(details.requestId);
      }
      this.startedResponses.delete(details.requestId);
      trackHandler(
        this.dataReceiver,
        "onBeforeRedirect",
        this.onBeforeRedirectHandler(
          details,
          this.openRequests.get(details.requestId).visitId,
          crawlID,
          incrementedEventOrdinal(),
        ),
      );
    };
    browser.webRequest.onBeforeRedirect.addListener(onBeforeRedirect, filter, [
      "responseHeaders",
    ]);

    const onCompleted = (details: browser.webRequest._OnCompletedDetails) => {
      // Ignore requests made by extensions
      if (isFromExtension(details)) {
        return;
      }
      const responseBodyListener = this.responseBodyListeners.get(
        details.requestId,
      );
      const { visitId } = this.openRequests.get(details.requestId);
      this.responseBodyListeners.delete(details.requestId);
      this.startedResponses.delete(details.requestId);
      trackHandler(
        this.dataReceiver,
        "onCompleted",
        this.onCompletedHandler(
          details,
          responseBodyListener,
          visitId,
          crawlID,
          incrementedEventOrdinal(),
          saveContentOption,
        ),
      );
    };
    browser.webRequest.onCompleted.addListener(onCompleted, filter, [
      "responseHeaders",
    ]);

    browser.webRequest.onResponseStarted.addListener(
      (details) => {
        // 0: none came, e.g. from a redirect to a port that Firefox blocks
        if (!isFromExtension(details) && details.statusCode) {
          this.startedResponses.set(details.requestId, details);
        }
      },
      filter,
      ["responseHeaders"],
    );

    const onErrorOccurred = (
      details: browser.webRequest._OnErrorOccurredDetails,
    ) => {
      this.responseBodyListeners.delete(details.requestId);
      // A response can be cut off after it started, e.g. Firefox cancels an
      // image load whose body is no image. onCompleted never fires then.
      const response = this.startedResponses.get(details.requestId);
      this.startedResponses.delete(details.requestId);
      if (response) {
        trackHandler(
          this.dataReceiver,
          "onErrorOccurred",
          this.onCompletedHandler(
            { ...response, timeStamp: details.timeStamp },
            undefined,
            this.openRequests.get(details.requestId).visitId,
            crawlID,
            incrementedEventOrdinal(),
            false, // The body is incomplete
          ),
        );
      }
    };
    browser.webRequest.onErrorOccurred.addListener(onErrorOccurred, filter);
  }

  private isContentSavingEnabled(saveContentOption: SaveContentOption) {
    return typeof saveContentOption === "boolean"
      ? saveContentOption
      : this.saveContentResourceTypes(saveContentOption).length > 0;
  }

  private saveContentResourceTypes(saveContentOption: string): ResourceType[] {
    return saveContentOption.split(",") as ResourceType[];
  }

  /**
   * We rely on the resource type to filter responses
   * See: https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/API/webRequest/ResourceType
   *
   * @param saveContentOption
   * @param resourceType
   */
  private shouldSaveContent(
    saveContentOption: SaveContentOption,
    resourceType: ResourceType,
  ) {
    return typeof saveContentOption === "boolean"
      ? saveContentOption
      : this.saveContentResourceTypes(saveContentOption).includes(resourceType);
  }

  /*
   * HTTP Request Handler and Helper Functions
   */

  private async onBeforeSendHeadersHandler(
    details: WebRequestOnBeforeSendHeadersEventDetails,
    pendingRequest: PendingRequest,
    crawlID: number,
    eventOrdinal: number,
  ) {
    const { visitId } = pendingRequest;
    const tab = await getTab(details.tabId);

    const update = {} as HttpRequest;

    Object.assign(update, tabColumns(tab, details.tabId));
    update.browser_id = crawlID;
    update.extension_session_uuid = extensionSessionUuid;
    update.event_ordinal = eventOrdinal;
    update.frame_id = details.frameId;

    // requestId is a unique identifier that can be used to link requests and responses
    update.request_id = Number(details.requestId);

    const url = details.url;
    update.url = escapeUrl(url);

    const requestMethod = details.method;
    update.method = escapeString(requestMethod);

    const current_time = new Date(details.timeStamp);
    update.time_stamp = current_time.toISOString();

    const { headers, referrer, isOcsp } = readRequestHeaders(
      details.requestHeaders,
    );
    update.referrer = escapeString(referrer);

    if (requestMethod === "POST" && !isOcsp /* don't process OCSP requests */) {
      const resolved = await pendingRequest.resolvedWithinTimeout(1000);
      if (!resolved) {
        this.dataReceiver.logError(
          "Pending request timed out waiting for data from both onBeforeRequest and onBeforeSendHeaders events",
        );
      } else {
        const onBeforeRequestEventDetails =
          await pendingRequest.onBeforeRequestEventDetails;
        const requestBody = onBeforeRequestEventDetails.requestBody;

        if (requestBody) {
          const postParser = new HttpPostParser(
            onBeforeRequestEventDetails,
            this.dataReceiver,
          );
          const postObj: ParsedPostRequest = postParser.parsePostRequest();

          // we store POST body in JSON format, except when it's a string without a (key-value) structure
          if ("post_body" in postObj) {
            update.post_body = postObj.post_body;
          }
          if ("post_body_raw" in postObj) {
            update.post_body_raw = postObj.post_body_raw;
          }
        }
      }
    }

    update.headers = JSON.stringify(headers);

    // Check if xhr
    const isXHR = details.type === "xmlhttprequest";
    update.is_XHR = boolToInt(isXHR);

    // Grab the triggering and loading Principals
    if (details.originUrl) {
      update.triggering_origin = namedOrigin(details.originUrl);
    }
    // The loadingDocument is the document the element resides, regardless of
    // how the load was triggered.
    if (details.documentUrl) {
      update.loading_origin = namedOrigin(details.documentUrl);
      update.loading_href = escapeString(details.documentUrl);
    }

    // resourceType of the requesting node. This is set by the type of
    // node making the request (i.e. an <img src=...> node will set to type "image").
    // Documentation:
    // https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/API/webRequest/ResourceType
    update.resource_type = details.type;

    update.top_level_url = escapeUrl(this.getDocumentUrlForRequest(details));
    update.parent_frame_id = details.parentFrameId;
    if (details.frameAncestors) {
      update.frame_ancestors = escapeString(
        JSON.stringify(details.frameAncestors),
      );
    }
    this.dataReceiver.saveRecord("http_requests", update, visitId);
  }

  /**
   * Code taken and adapted from
   * https://github.com/EFForg/privacybadger/pull/2198/files
   *
   * Gets the URL for a given request's top-level document.
   *
   * The request's document may be different from the current top-level document
   * loaded in tab as requests can come out of order:
   *
   * @param {WebRequestOnBeforeSendHeadersEventDetails} details
   *
   * @return {?String} the URL for the request's top-level document
   */
  private getDocumentUrlForRequest(
    details: WebRequestOnBeforeSendHeadersEventDetails,
  ) {
    if (details.type === "main_frame") {
      // Url of the top-level document itself.
      return details.url;
    }
    // In case of nested frames, retrieve url from top-most ancestor.
    // If frameAncestors == [], request comes from the top-level-document.
    // If frameAncestors == undefined, e.g. from a service worker: https://bugzilla.mozilla.org/show_bug.cgi?id=1470537#c13
    const topFrame = details.frameAncestors?.slice(-1)[0];
    return topFrame ? topFrame.url : details.documentUrl;
  }

  private async onBeforeRedirectHandler(
    details: browser.webRequest._OnBeforeRedirectDetails,
    visitId: number | null,
    crawlID: number,
    eventOrdinal: number,
  ) {
    // Save HTTP redirect events
    // Events are saved to the `http_redirects` table

    const responseStatus = details.statusCode;
    const responseStatusText = details.statusLine;

    const tab = await getTab(details.tabId);
    const httpRedirect: HttpRedirect = {
      ...tabColumns(tab, details.tabId),
      browser_id: crawlID,
      old_request_url: escapeUrl(details.url),
      old_request_id: details.requestId,
      new_request_url: escapeUrl(details.redirectUrl),
      new_request_id: null, // TODO: File a bug to make redirectRequestId available
      extension_session_uuid: extensionSessionUuid,
      event_ordinal: eventOrdinal,
      frame_id: details.frameId,
      response_status: responseStatus,
      response_status_text: escapeString(responseStatusText),
      headers: this.jsonifyHeaders(details.responseHeaders).headers,
      time_stamp: new Date(details.timeStamp).toISOString(),
    };

    this.dataReceiver.saveRecord("http_redirects", httpRedirect, visitId);
  }

  /*
   * HTTP Response Handlers and Helper Functions
   */

  private async logWithResponseBody(
    responseBodyListener: ResponseBodyListener | undefined,
    update: HttpResponse,
    visitId: number | null,
  ) {
    try {
      if (!responseBodyListener) {
        throw new Error("No listener for this request");
      }
      const respBody = await responseBodyListener.getResponseBody();
      const contentHash = await responseBodyListener.getContentHash();
      this.dataReceiver.saveContent(respBody, escapeString(contentHash));
      update.content_hash = contentHash;
      this.dataReceiver.saveRecord("http_responses", update, visitId);
    } catch (err) {
      const error = err instanceof Error ? err : new Error(String(err));
      this.dataReceiver.logError(
        `Unable to retrieve response body. ` +
          `${error.name}: ${error.message}\n${error.stack ?? "(no stack available)"}`,
      );
      update.content_hash = "<error>";
      this.dataReceiver.saveRecord("http_responses", update, visitId);
    }
  }

  // Instrument HTTP responses
  private async onCompletedHandler(
    details: browser.webRequest._OnResponseStartedDetails,
    responseBodyListener: ResponseBodyListener | undefined,
    visitId: number | null,
    crawlID: number,
    eventOrdinal: number,
    saveContent: SaveContentOption,
  ) {
    const tab = await getTab(details.tabId);

    const update = {} as HttpResponse;

    Object.assign(update, tabColumns(tab, details.tabId));
    update.browser_id = crawlID;
    update.extension_session_uuid = extensionSessionUuid;
    update.event_ordinal = eventOrdinal;
    update.frame_id = details.frameId;

    // requestId is a unique identifier that can be used to link requests and responses
    update.request_id = Number(details.requestId);

    const isCached = details.fromCache;
    update.is_cached = boolToInt(isCached);

    const url = details.url;
    update.url = escapeUrl(url);

    const requestMethod = details.method;
    update.method = escapeString(requestMethod);

    // TODO: Refactor to corresponding webext logic or discard
    // (request headers are not available in http response event listener object,
    // but the referrer property of the corresponding request could be queried)
    //
    // let referrer = "";
    // if (details.referrer) {
    //   referrer = details.referrer.spec;
    // }
    // update.referrer = escapeString(referrer);

    const responseStatus = details.statusCode;
    update.response_status = responseStatus;

    const responseStatusText = details.statusLine;
    update.response_status_text = escapeString(responseStatusText);

    const current_time = new Date(details.timeStamp);
    update.time_stamp = current_time.toISOString();

    const parsedHeaders = this.jsonifyHeaders(details.responseHeaders);
    update.headers = parsedHeaders.headers;
    update.location = parsedHeaders.location;

    if (this.shouldSaveContent(saveContent, details.type)) {
      await this.logWithResponseBody(responseBodyListener, update, visitId);
    } else {
      this.dataReceiver.saveRecord("http_responses", update, visitId);
    }
  }

  private jsonifyHeaders(headers: HttpHeaders | undefined) {
    const resultHeaders: string[][] = [];
    let location = "";
    if (headers) {
      headers.map((responseHeader) => {
        const { name, value } = responseHeader;
        const header_pair = [escapeString(name), escapeString(value)];
        resultHeaders.push(header_pair);
        if (name.toLowerCase() === "location") {
          location = value ?? "";
        }
      });
    }
    return {
      headers: JSON.stringify(resultHeaders),
      location: escapeString(location),
    };
  }
}
