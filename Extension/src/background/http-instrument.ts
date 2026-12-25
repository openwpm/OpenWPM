import { logRejection } from "../lib/data-receiver";
import { incrementedEventOrdinal } from "../lib/extension-session-event-ordinal";
import { extensionSessionUuid } from "../lib/extension-session-uuid";
import { HttpPostParser, ParsedPostRequest } from "../lib/http-post-parser";
import { PendingRequest } from "../lib/pending-request";
import { PendingResponse } from "../lib/pending-response";
import { boolToInt, escapeString, escapeUrl } from "../lib/string-utils";
import { getTab } from "../lib/tabs";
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
 * response = headers in onCompleted + body via a onBeforeRequest filter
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

export class HttpInstrument {
  private readonly dataReceiver: typeof import("../loggingdb");
  private pendingRequests: {
    [requestId: string]: PendingRequest;
  } = {};
  private pendingResponses: {
    [requestId: string]: PendingResponse;
  } = {};
  // Assigned in run(); guarded before use in cleanup().
  private onBeforeRequestListener?: (
    details: browser.webRequest._OnBeforeRequestDetails,
  ) => BlockingResponse;
  private onBeforeSendHeadersListener?: (
    details: browser.webRequest._OnBeforeSendHeadersDetails,
  ) => void;
  private onBeforeRedirectListener?: (
    details: browser.webRequest._OnBeforeRedirectDetails,
  ) => void;
  private onCompletedListener?: (
    details: browser.webRequest._OnCompletedDetails,
  ) => void;
  private onErrorOccurredListener?: (
    details: browser.webRequest._OnErrorOccurredDetails,
  ) => void;

  constructor(dataReceiver: typeof import("../loggingdb")) {
    this.dataReceiver = dataReceiver;
  }

  public run(crawlID: number, saveContentOption: SaveContentOption) {
    const filter: RequestFilter = { urls: ["<all_urls>"], types: allTypes };

    const requestStemsFromExtension = (details: {
      originUrl?: string;
    }): boolean => {
      return (
        !!details.originUrl &&
        details.originUrl.indexOf("moz-extension://") > -1
      );
    };

    /*
     * Attach handlers to event listeners
     */

    this.onBeforeRequestListener = (
      details: browser.webRequest._OnBeforeRequestDetails,
    ) => {
      const blockingResponseThatDoesNothing: BlockingResponse = {};
      // Ignore requests made by extensions
      if (requestStemsFromExtension(details)) {
        return blockingResponseThatDoesNothing;
      }
      const pendingRequest = this.getPendingRequest(details.requestId);
      pendingRequest.resolveOnBeforeRequestEventDetails(details);
      const pendingResponse = this.getPendingResponse(details.requestId);
      pendingResponse.resolveOnBeforeRequestEventDetails(details);
      if (this.shouldSaveContent(saveContentOption, details.type)) {
        pendingResponse.addResponseResponseBodyListener(details);
      }
      return blockingResponseThatDoesNothing;
    };
    browser.webRequest.onBeforeRequest.addListener(
      this.onBeforeRequestListener,
      filter,
      this.isContentSavingEnabled(saveContentOption)
        ? ["requestBody", "blocking"]
        : ["requestBody"],
    );

    this.onBeforeSendHeadersListener = (
      baseDetails: browser.webRequest._OnBeforeSendHeadersDetails,
    ) => {
      // Firefox augments the event details with frameAncestors, which is not
      // part of the upstream @types definition.
      const details = baseDetails as WebRequestOnBeforeSendHeadersEventDetails;
      // Ignore requests made by extensions
      if (requestStemsFromExtension(details)) {
        return;
      }
      const pendingRequest = this.getPendingRequest(details.requestId);
      pendingRequest.resolveOnBeforeSendHeadersEventDetails(details);
      logRejection(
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
      this.onBeforeSendHeadersListener,
      filter,
      ["requestHeaders"],
    );

    this.onBeforeRedirectListener = (details) => {
      // Ignore requests made by extensions
      if (requestStemsFromExtension(details)) {
        return;
      }
      logRejection(
        this.dataReceiver,
        "onBeforeRedirect",
        this.onBeforeRedirectHandler(
          details,
          crawlID,
          incrementedEventOrdinal(),
        ),
      );
    };
    browser.webRequest.onBeforeRedirect.addListener(
      this.onBeforeRedirectListener,
      filter,
      ["responseHeaders"],
    );

    this.onCompletedListener = (details) => {
      // Ignore requests made by extensions
      if (requestStemsFromExtension(details)) {
        return;
      }
      const pendingResponse = this.getPendingResponse(details.requestId);
      pendingResponse.resolveOnCompletedEventDetails(details);
      this.forgetRequest(details.requestId);
      logRejection(
        this.dataReceiver,
        "onCompleted",
        this.onCompletedHandler(
          details,
          pendingResponse,
          crawlID,
          incrementedEventOrdinal(),
          saveContentOption,
        ),
      );
    };
    browser.webRequest.onCompleted.addListener(
      this.onCompletedListener,
      filter,
      ["responseHeaders"],
    );

    this.onErrorOccurredListener = (details) => {
      this.forgetRequest(details.requestId);
    };
    browser.webRequest.onErrorOccurred.addListener(
      this.onErrorOccurredListener,
      filter,
    );
  }

  public cleanup() {
    if (this.onBeforeRequestListener) {
      browser.webRequest.onBeforeRequest.removeListener(
        this.onBeforeRequestListener,
      );
    }
    if (this.onBeforeSendHeadersListener) {
      browser.webRequest.onBeforeSendHeaders.removeListener(
        this.onBeforeSendHeadersListener,
      );
    }
    if (this.onBeforeRedirectListener) {
      browser.webRequest.onBeforeRedirect.removeListener(
        this.onBeforeRedirectListener,
      );
    }
    if (this.onCompletedListener) {
      browser.webRequest.onCompleted.removeListener(this.onCompletedListener);
    }
    if (this.onErrorOccurredListener) {
      browser.webRequest.onErrorOccurred.removeListener(
        this.onErrorOccurredListener,
      );
    }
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

  private getPendingRequest(requestId: string): PendingRequest {
    if (!this.pendingRequests[requestId]) {
      this.pendingRequests[requestId] = new PendingRequest();
    }
    return this.pendingRequests[requestId];
  }

  private getPendingResponse(requestId: string): PendingResponse {
    if (!this.pendingResponses[requestId]) {
      this.pendingResponses[requestId] = new PendingResponse();
    }
    return this.pendingResponses[requestId];
  }

  /**
   * Not for redirects, whose next hop has the same request id. Handlers still
   * running hold on to their own entry.
   */
  private forgetRequest(requestId: string) {
    delete this.pendingRequests[requestId];
    delete this.pendingResponses[requestId];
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
    const visitId = this.dataReceiver.getVisitId();
    const tab = await getTab(details.tabId);

    const update = {} as HttpRequest;

    update.incognito = tab.incognito;
    update.browser_id = crawlID;
    update.extension_session_uuid = extensionSessionUuid;
    update.event_ordinal = eventOrdinal;
    update.window_id = tab.windowId;
    update.tab_id = details.tabId;
    update.frame_id = details.frameId;

    // requestId is a unique identifier that can be used to link requests and responses
    update.request_id = Number(details.requestId);

    const url = details.url;
    update.url = escapeUrl(url);

    const requestMethod = details.method;
    update.method = escapeString(requestMethod);

    const current_time = new Date(details.timeStamp);
    update.time_stamp = current_time.toISOString();

    let encodingType = "";
    let referrer = "";
    const headers = [];
    let isOcsp = false;
    if (details.requestHeaders) {
      details.requestHeaders.map((requestHeader) => {
        const { name, value } = requestHeader;
        const header_pair = [];
        header_pair.push(escapeString(name));
        header_pair.push(escapeString(value));
        headers.push(header_pair);
        if (name === "Content-Type") {
          encodingType = value ?? "";
          if (encodingType.includes("application/ocsp-request")) {
            isOcsp = true;
          }
        }
        if (name === "Referer") {
          referrer = value ?? "";
        }
      });
    }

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

          // Add (POST) request headers from upload stream
          if ("post_headers" in postObj) {
            // Only store POST headers that we know and need. We may misinterpret POST data as headers
            // as detection is based on "key:value" format (non-header POST data can be in this format as well)
            const contentHeaders = [
              "Content-Type",
              "Content-Disposition",
              "Content-Length",
            ];
            for (const name in postObj.post_headers) {
              if (contentHeaders.includes(name)) {
                const header_pair = [];
                header_pair.push(escapeString(name));
                header_pair.push(escapeString(postObj.post_headers[name]));
                headers.push(header_pair);
              }
            }
          }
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
    let triggeringOrigin;
    let loadingOrigin;
    if (details.originUrl) {
      const parsedOriginUrl = new URL(details.originUrl);
      triggeringOrigin = parsedOriginUrl.origin;
    }
    if (details.documentUrl) {
      const parsedDocumentUrl = new URL(details.documentUrl);
      loadingOrigin = parsedDocumentUrl.origin;
    }
    update.triggering_origin = escapeString(triggeringOrigin);
    update.loading_origin = escapeString(loadingOrigin);

    // loadingDocument's href
    // The loadingDocument is the document the element resides, regardless of
    // how the load was triggered.
    const loadingHref = details.documentUrl;
    update.loading_href = escapeString(loadingHref);

    // resourceType of the requesting node. This is set by the type of
    // node making the request (i.e. an <img src=...> node will set to type "image").
    // Documentation:
    // https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/API/webRequest/ResourceType
    update.resource_type = details.type;

    /*
    // TODO: Refactor to corresponding webext logic or discard
    const ThirdPartyUtil = Cc["@mozilla.org/thirdpartyutil;1"].getService(
                           Ci.mozIThirdPartyUtil);
    // Do third-party checks
    // These specific checks are done because it's what's used in Tracking Protection
    // See: http://searchfox.org/mozilla-central/source/netwerk/base/nsChannelClassifier.cpp#107
    try {
      const isThirdPartyChannel = ThirdPartyUtil.isThirdPartyChannel(details);
      const topWindow = ThirdPartyUtil.getTopWindowForChannel(details);
      const topURI = ThirdPartyUtil.getURIFromWindow(topWindow);
      if (topURI) {
        const topUrl = topURI.spec;
        const channelURI = details.URI;
        const isThirdPartyToTopWindow = ThirdPartyUtil.isThirdPartyURI(
          channelURI,
          topURI,
        );
        update.is_third_party_to_top_window = isThirdPartyToTopWindow;
        update.is_third_party_channel = isThirdPartyChannel;
      }
    } catch (anError) {
      // Exceptions expected for channels triggered or loading in a
      // NullPrincipal or SystemPrincipal. They are also expected for favicon
      // loads, which we attempt to filter. Depending on the naming, some favicons
      // may continue to lead to error logs.
      if (
        update.triggering_origin !== "[System Principal]" &&
        update.triggering_origin !== undefined &&
        update.loading_origin !== "[System Principal]" &&
        update.loading_origin !== undefined &&
        !update.url.endsWith("ico")
      ) {
        this.dataReceiver.logError(
          "Error while retrieving additional channel information for URL: " +
          "\n" +
          update.url +
          "\n Error text:" +
          JSON.stringify(anError),
        );
      }
    }
    */
    update.top_level_url = escapeUrl(this.getDocumentUrlForRequest(details));
    update.parent_frame_id = details.parentFrameId;
    update.frame_ancestors = escapeString(
      JSON.stringify(details.frameAncestors),
    );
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
    if (Object.prototype.hasOwnProperty.call(details, "frameAncestors")) {
      // In case of nested frames, retrieve url from top-most ancestor.
      // If frameAncestors == [], request comes from the top-level-document.
      return details.frameAncestors.length
        ? details.frameAncestors[details.frameAncestors.length - 1].url
        : details.documentUrl;
    }
    // type != 'main_frame' and frameAncestors == undefined
    // For example service workers: https://bugzilla.mozilla.org/show_bug.cgi?id=1470537#c13
    return details.documentUrl;
  }

  private async onBeforeRedirectHandler(
    details: browser.webRequest._OnBeforeRedirectDetails,
    crawlID: number,
    eventOrdinal: number,
  ) {
    const visitId = this.dataReceiver.getVisitId();
    /*
    console.log(
      "onBeforeRedirectHandler (previously httpRequestHandler)",
      details,
      crawlID,
    );
    */

    // Save HTTP redirect events
    // Events are saved to the `http_redirects` table

    /*
    // TODO: Refactor to corresponding webext logic or discard
    // Events are saved to the `http_redirects` table, and map the old
    // request/response channel id to the new request/response channel id.
    // Implementation based on: https://stackoverflow.com/a/11240627
    const oldNotifications = details.notificationCallbacks;
    let oldEventSink = null;
    details.notificationCallbacks = {
      QueryInterface: XPCOMUtils.generateQI([
        Ci.nsIInterfaceRequestor,
        Ci.nsIChannelEventSink,
      ]),

      getInterface(iid) {
        // We are only interested in nsIChannelEventSink,
        // return the old callbacks for any other interface requests.
        if (iid.equals(Ci.nsIChannelEventSink)) {
          try {
            oldEventSink = oldNotifications.QueryInterface(iid);
          } catch (anError) {
            this.dataReceiver.logError(
              "Error during call to custom notificationCallbacks::getInterface." +
                JSON.stringify(anError),
            );
          }
          return this;
        }

        if (oldNotifications) {
          return oldNotifications.getInterface(iid);
        } else {
          throw Cr.NS_ERROR_NO_INTERFACE;
        }
      },

      asyncOnChannelRedirect(oldChannel, newChannel, flags, callback) {

        newChannel.QueryInterface(Ci.nsIHttpChannel);

        const httpRedirect: HttpRedirect = {
          browser_id: crawlID,
          old_request_id: oldChannel.channelId,
          new_request_id: newChannel.channelId,
          time_stamp: new Date().toISOString(),
        };
        this.dataReceiver.saveRecord("http_redirects", httpRedirect);

        if (oldEventSink) {
          oldEventSink.asyncOnChannelRedirect(
            oldChannel,
            newChannel,
            flags,
            callback,
          );
        } else {
          callback.onRedirectVerifyCallback(Cr.NS_OK);
        }
      },
    };
    */

    const responseStatus = details.statusCode;
    const responseStatusText = details.statusLine;

    const tab = await getTab(details.tabId);
    const httpRedirect: HttpRedirect = {
      incognito: tab.incognito,
      browser_id: crawlID,
      old_request_url: escapeUrl(details.url),
      old_request_id: details.requestId,
      new_request_url: escapeUrl(details.redirectUrl),
      new_request_id: null, // TODO: File a bug to make redirectRequestId available
      extension_session_uuid: extensionSessionUuid,
      event_ordinal: eventOrdinal,
      window_id: tab.windowId,
      tab_id: details.tabId,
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
    pendingResponse: PendingResponse,
    update: HttpResponse,
    visitId: number | null,
  ) {
    try {
      const responseBodyListener = pendingResponse.responseBodyListener;
      const respBody = await responseBodyListener.getResponseBody();
      const contentHash = await responseBodyListener.getContentHash();
      this.dataReceiver.saveContent(respBody, escapeString(contentHash));
      update.content_hash = contentHash;
      this.dataReceiver.saveRecord("http_responses", update, visitId);
    } catch (err) {
      /*
      // TODO: Refactor to corresponding webext logic or discard
      dataReceiver.logError(
        "Unable to retrieve response body." + JSON.stringify(aReason),
      );
      update.content_hash = "<error>";
      dataReceiver.saveRecord("http_responses", update);
      */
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
    details: browser.webRequest._OnCompletedDetails,
    pendingResponse: PendingResponse,
    crawlID: number,
    eventOrdinal: number,
    saveContent: SaveContentOption,
  ) {
    const visitId = this.dataReceiver.getVisitId();
    /*
    console.log(
      "onCompletedHandler (previously httpRequestHandler)",
      details,
      crawlID,
      saveContent,
    );
    */

    const tab = await getTab(details.tabId);

    const update = {} as HttpResponse;

    update.incognito = tab.incognito;
    update.browser_id = crawlID;
    update.extension_session_uuid = extensionSessionUuid;
    update.event_ordinal = eventOrdinal;
    update.window_id = tab.windowId;
    update.tab_id = details.tabId;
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
      await this.logWithResponseBody(pendingResponse, update, visitId);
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
