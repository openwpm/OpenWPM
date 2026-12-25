import { DataReceiver, logRejection } from "../lib/data-receiver";
import { DnsResolved } from "../schema";
import { allTypes } from "./http-instrument";
import {
  WebRequestOnErrorOccurredDetails,
  WebRequestOnHeadersReceivedDetails,
} from "../types/browser-web-request-event-details";
import RequestFilter = browser.webRequest.RequestFilter;

// Firefox error strings that indicate DNS resolution failure.
// Note: NS_ERROR_NET_TIMEOUT is intentionally excluded — it is a generic
// network timeout (TCP connect, TLS handshake, HTTP read, etc.), not
// DNS-specific. DNS timeouts in Firefox surface as NS_ERROR_UNKNOWN_HOST
// when the resolver gives up; there is no dedicated DNS timeout error.
const DNS_ERROR_STRINGS = ["NS_ERROR_UNKNOWN_HOST"];

export class DnsInstrument {
  private readonly dataReceiver: DataReceiver;
  private onHeadersReceivedListener:
    ((details: WebRequestOnHeadersReceivedDetails) => void) | undefined;
  private onErrorOccurredListener:
    ((details: WebRequestOnErrorOccurredDetails) => void) | undefined;

  constructor(dataReceiver: DataReceiver) {
    this.dataReceiver = dataReceiver;
  }

  public run(crawlID: number) {
    const filter: RequestFilter = { urls: ["<all_urls>"], types: allTypes };

    const requestStemsFromExtension = (
      details:
        WebRequestOnHeadersReceivedDetails | WebRequestOnErrorOccurredDetails,
    ) => {
      return (
        details.originUrl &&
        details.originUrl.includes("moz-extension://") &&
        details.originUrl.includes("fakeRequest")
      );
    };

    /*
     * Attach handlers to event listeners
     */
    this.onHeadersReceivedListener = (
      details: WebRequestOnHeadersReceivedDetails,
    ) => {
      // Ignore requests made by extensions
      if (requestStemsFromExtension(details)) {
        return;
      }

      logRejection(
        this.dataReceiver,
        "onHeadersReceived",
        this.onHeadersReceivedDnsHandler(details, crawlID),
      );
    };

    browser.webRequest.onHeadersReceived.addListener(
      this.onHeadersReceivedListener,
      filter,
    );

    this.onErrorOccurredListener = (
      details: WebRequestOnErrorOccurredDetails,
    ) => {
      // Ignore requests made by extensions
      if (requestStemsFromExtension(details)) {
        return;
      }

      // Only capture DNS-related errors
      const isDnsError = DNS_ERROR_STRINGS.some((errStr) =>
        details.error.includes(errStr),
      );
      if (!isDnsError) {
        return;
      }

      this.onErrorOccurredDnsHandler(details, crawlID);
    };

    browser.webRequest.onErrorOccurred.addListener(
      this.onErrorOccurredListener,
      filter,
    );
  }

  public cleanup() {
    if (this.onHeadersReceivedListener) {
      browser.webRequest.onHeadersReceived.removeListener(
        this.onHeadersReceivedListener,
      );
    }
    if (this.onErrorOccurredListener) {
      browser.webRequest.onErrorOccurred.removeListener(
        this.onErrorOccurredListener,
      );
    }
  }

  private async onHeadersReceivedDnsHandler(
    details: WebRequestOnHeadersReceivedDetails,
    crawlID: number,
  ) {
    const visitId = this.dataReceiver.getVisitId();
    // Create and populate DnsResolve object
    const dnsRecord = {} as DnsResolved;
    dnsRecord.browser_id = crawlID;
    dnsRecord.request_id = Number(details.requestId);
    dnsRecord.used_address = details.ip;
    dnsRecord.redirect_url = details.url;
    const currentTime = new Date(details.timeStamp);
    dnsRecord.time_stamp = currentTime.toISOString();

    // Query DNS API
    const url = new URL(details.url);
    dnsRecord.hostname = url.hostname;
    const record = await browser.dns.resolve(dnsRecord.hostname, [
      "canonical_name",
    ]);

    dnsRecord.addresses = record.addresses.toString();
    dnsRecord.canonical_name = record.canonicalName;
    dnsRecord.is_TRR = record.isTRR;
    this.dataReceiver.saveRecord("dns_responses", dnsRecord, visitId);
  }

  private onErrorOccurredDnsHandler(
    details: WebRequestOnErrorOccurredDetails,
    crawlID: number,
  ) {
    const dnsRecord = {} as DnsResolved;
    dnsRecord.browser_id = crawlID;
    dnsRecord.request_id = Number(details.requestId);
    dnsRecord.redirect_url = details.url;
    const currentTime = new Date(details.timeStamp);
    dnsRecord.time_stamp = currentTime.toISOString();

    const url = new URL(details.url);
    dnsRecord.hostname = url.hostname;
    dnsRecord.error = details.error;

    this.dataReceiver.saveRecord("dns_responses", dnsRecord);
  }
}
