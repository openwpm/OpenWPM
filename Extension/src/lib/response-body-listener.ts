import { digestMessage } from "./sha256";

export class ResponseBodyListener {
  private readonly responseBody: Promise<Uint8Array>;

  constructor(details: browser.webRequest._OnBeforeRequestDetails) {
    // Used to parse Response stream
    const filter: any = browser.webRequest.filterResponseData(
      details.requestId.toString(),
    ) as any;

    const chunks: Uint8Array[] = [];
    filter.ondata = (event: { data: ArrayBuffer }) => {
      chunks.push(new Uint8Array(event.data));
      filter.write(event.data);
    };

    this.responseBody = new Promise((resolve, reject) => {
      filter.onstop = (_event: unknown) => {
        filter.disconnect();
        resolve(concat(chunks));
      };
      filter.onerror = (_event: unknown) => {
        reject(new Error(`Response filter failed: ${filter.error}`));
      };
    });
    // Nobody awaits the body of a redirected or aborted request.
    this.responseBody.catch(() => {});
  }

  public async getResponseBody() {
    return this.responseBody;
  }

  public async getContentHash() {
    return digestMessage(await this.responseBody);
  }
}

function concat(chunks: Uint8Array[]) {
  const result = new Uint8Array(
    chunks.reduce((length, chunk) => length + chunk.length, 0),
  );
  let offset = 0;
  for (const chunk of chunks) {
    result.set(chunk, offset);
    offset += chunk.length;
  }
  return result;
}
