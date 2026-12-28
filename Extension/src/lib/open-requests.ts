import { DataReceiver } from "./data-receiver";
import { isFromExtension } from "./is-from-extension";
import { PendingRequest } from "./pending-request";

/**
 * Whether a service worker takes the request over. If the worker answers it,
 * this is the last event. Otherwise a new onBeforeRequest with the same id
 * follows. A server's redirect to the same URL has a status.
 */
export const goesToServiceWorker = ({
  statusCode,
  redirectUrl,
  url,
}: browser.webRequest._OnBeforeRedirectDetails) =>
  statusCode === 0 && redirectUrl === url;

interface Entry {
  readonly pending: PendingRequest;
  readonly type: string;
  /**
   * False between a redirect and the next hop. The entry stays: dropped too
   * early, that hop would get a later visit.
   */
  isOpen: boolean;
}

/**
 * The open requests, shared by the instruments and the settling. Listeners run
 * in the order in which they were added: call `trackStarted` before the
 * instruments add theirs and `forgetFinished` after.
 */
export class OpenRequests {
  private readonly requests = new Map<string, Entry>();

  constructor(
    private readonly dataReceiver: DataReceiver,
    private readonly filter: browser.webRequest.RequestFilter,
    private readonly noteActivity: (visitId: number | null) => void,
  ) {}

  public trackStarted() {
    browser.webRequest.onBeforeRequest.addListener((details) => {
      if (isFromExtension(details)) {
        return;
      }
      const { requestId, type } = details;
      // The next hop of a redirect has the same request id, and can come
      // during a later visit.
      let entry = this.requests.get(requestId);
      if (entry) {
        entry.isOpen = true;
      } else {
        const pending = new PendingRequest(this.dataReceiver.getVisitId());
        entry = { pending, type, isOpen: true };
        this.requests.set(requestId, entry);
      }
      this.noteActivity(entry.pending.visitId);
    }, this.filter);
  }

  public forgetFinished() {
    const forget = ({ requestId }: { requestId: string }) => {
      const entry = this.requests.get(requestId);
      if (entry) {
        this.noteActivity(entry.pending.visitId);
        this.requests.delete(requestId);
      }
    };
    browser.webRequest.onCompleted.addListener(forget, this.filter);
    browser.webRequest.onErrorOccurred.addListener(forget, this.filter);
    browser.webRequest.onBeforeRedirect.addListener((details) => {
      const entry = this.requests.get(details.requestId);
      if (goesToServiceWorker(details)) {
        forget(details);
      } else if (entry) {
        this.noteActivity(entry.pending.visitId);
        entry.isOpen = false; // Nothing more comes if it leads to e.g. mailto:
      }
    }, this.filter);
  }

  public openTypes(visitId: number | null): string[] {
    return [...this.requests.values()]
      .filter(({ isOpen, pending }) => isOpen && pending.visitId === visitId)
      .map(({ type }) => type);
  }

  /** An unknown request gets no visit, the current one may be wrong. */
  public get(requestId: string): PendingRequest {
    const entry = this.requests.get(requestId);
    if (entry) {
      return entry.pending;
    }
    this.dataReceiver.logWarn(
      `Request ${requestId} is not open, its records get no visit`,
    );
    return new PendingRequest(null);
  }
}
