import { allTypes } from "./background/http-instrument";
import { DataReceiver } from "./lib/data-receiver";
import { isFromExtension } from "./lib/is-from-extension";
import { OpenRequests } from "./lib/open-requests";
import { escapeString } from "./lib/string-utils";

const MAX_REQUESTS = 4096;

interface Request {
  visitId?: number | null;
  stack?: string;
}

/** Records the JS call stack that initiated each request. */
export class CallstackInstrument {
  private readonly dataReceiver: DataReceiver;
  private readonly requests = new Map<string, Request>();

  constructor(
    dataReceiver: DataReceiver,
    private readonly openRequests: OpenRequests,
  ) {
    this.dataReceiver = dataReceiver;
  }

  public async run(browserId: number) {
    // A request and its stack arrive in any order. Only a request that reaches
    // this event has an http_requests row.
    browser.webRequest.onBeforeSendHeaders.addListener(
      (details) => {
        if (isFromExtension(details)) {
          return;
        }
        const { requestId } = details;
        const request = this.getRequest(requestId);
        request.visitId = this.openRequests.get(requestId).visitId;
        this.save(browserId, requestId, request);
      },
      { urls: ["<all_urls>"], types: allTypes },
    );
    browser.stackDump.onStackAvailable.addListener((requestId, stack) => {
      const request = this.getRequest(requestId);
      request.stack = stack;
      this.save(browserId, requestId, request);
    });
    await browser.stackDump.enable();
  }

  private getRequest(requestId: string): Request {
    let request = this.requests.get(requestId);
    if (!request) {
      request = {};
      this.requests.set(requestId, request);
      if (this.requests.size > MAX_REQUESTS) {
        this.requests.delete(this.requests.keys().next().value!);
      }
    }
    return request;
  }

  private save(browserId: number, requestId: string, request: Request) {
    if (request.visitId === undefined || request.stack === undefined) {
      return;
    }
    const record = {
      browser_id: browserId,
      request_id: Number(requestId),
      call_stack: escapeString(request.stack),
    };
    delete request.stack;
    this.dataReceiver.saveRecord("callstacks", record, request.visitId);
  }
}
