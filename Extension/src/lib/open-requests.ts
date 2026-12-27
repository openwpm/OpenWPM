import { DataReceiver } from "./data-receiver";
import { PendingRequest } from "./pending-request";

/**
 * The open requests, shared by the instruments. Listeners run in the order in
 * which they were added: call `trackStarted` before the instruments add theirs
 * and `forgetFinished` after.
 */
export class OpenRequests {
  private readonly requests = new Map<string, PendingRequest>();

  constructor(
    private readonly dataReceiver: DataReceiver,
    private readonly filter: browser.webRequest.RequestFilter,
  ) {}

  public trackStarted() {
    browser.webRequest.onBeforeRequest.addListener(({ requestId }) => {
      // The next hop of a redirect has the same request id.
      if (!this.requests.has(requestId)) {
        this.requests.set(
          requestId,
          new PendingRequest(this.dataReceiver.getVisitId()),
        );
      }
    }, this.filter);
  }

  public forgetFinished() {
    const forget = ({ requestId }: { requestId: string }) => {
      this.requests.delete(requestId);
    };
    browser.webRequest.onCompleted.addListener(forget, this.filter);
    browser.webRequest.onErrorOccurred.addListener(forget, this.filter);
  }

  /** A request that is not open gets no visit, the current one may be wrong. */
  public get(requestId: string): PendingRequest {
    const request = this.requests.get(requestId);
    if (request) {
      return request;
    }
    this.dataReceiver.logWarn(
      `Request ${requestId} is not open, its records get no visit`,
    );
    return new PendingRequest(null);
  }
}
