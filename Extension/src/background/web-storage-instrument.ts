import { DataReceiver } from "../lib/data-receiver";
import { incrementedEventOrdinal } from "../lib/extension-session-event-ordinal";
import { extensionSessionUuid } from "../lib/extension-session-uuid";
import {
  escapeLoneSurrogates,
  escapeString,
  escapeUrl,
} from "../lib/string-utils";
import { StorageChangeRecord } from "../schema";
import StorageChange = browser.storageInstrument.StorageChange;
import Text = browser.storageInstrument.Text;

// In UTF-16 units. Sending a value blocks the page, for longer the longer it is.
const MAX_LENGTH = 65536;
const MAX_SENT_HASHES = 1000;

const operationOf = ({ key, newValue }: StorageChange) => {
  if (key.data === null) {
    return "clear";
  }
  return newValue.data === null ? "remove" : "set";
};

const optional = <T>(
  value: T | null | undefined,
  convert: (value: T) => string,
) => (value === null || value === undefined ? undefined : convert(value));

const decoder = new TextDecoder("utf-8", { ignoreBOM: true });

const toInline = ({ data }: Text) =>
  optional(data, (text) =>
    escapeString(
      typeof text === "string"
        ? escapeLoneSurrogates(text)
        : decoder.decode(text),
    ),
  );

const toBytes = (data: string | Uint8Array<ArrayBuffer>) =>
  typeof data === "string"
    ? new TextEncoder().encode(escapeLoneSurrogates(data))
    : data;

export class WebStorageInstrument {
  private readonly dataReceiver: DataReceiver;
  private onChangedListener?: (change: StorageChange) => void;
  /** Hashes of the blobs sent last, most recent at the end. */
  private readonly sentHashes = new Set<string>();

  constructor(dataReceiver: DataReceiver) {
    this.dataReceiver = dataReceiver;
  }

  public async run(crawlID: number, inlineLimit: number | null) {
    this.onChangedListener = (change) => {
      const oldValue = this.storeValue(change.oldValue, inlineLimit);
      const newValue = this.storeValue(change.newValue, inlineLimit);
      const update: StorageChangeRecord = {
        browser_id: crawlID,
        extension_session_uuid: extensionSessionUuid,
        event_ordinal: incrementedEventOrdinal(),
        window_id: change.windowId,
        tab_id: change.tabId,
        frame_id: change.frameId,
        document_url: escapeUrl(change.documentUrl),
        top_level_url: optional(change.topLevelUrl, escapeUrl),
        storage_type: change.storageType,
        origin: optional(change.origin, escapeString),
        partition_key: optional(change.partitionKey, escapeString),
        operation: operationOf(change),
        key: toInline(change.key),
        key_full_length: change.key.fullLength,
        old_value: oldValue.inline,
        old_value_full_length: change.oldValue.fullLength,
        old_value_hash: oldValue.hash,
        new_value: newValue.inline,
        new_value_full_length: change.newValue.fullLength,
        new_value_hash: newValue.hash,
        time_stamp: new Date(change.timeStamp).toISOString(),
      };
      this.dataReceiver.saveRecord("storage_changes", update);
    };
    browser.storageInstrument.onChanged.addListener(this.onChangedListener);
    await browser.storageInstrument.enable(
      MAX_LENGTH,
      inlineLimit === null ? MAX_LENGTH : null,
    );
  }

  /**
   * Sends a value of more than `inlineLimit` UTF-8 bytes as a blob. All of it is
   * synchronous, so that the visit cannot be finalized before the blob and the
   * row are sent.
   */
  private storeValue(
    value: Text,
    inlineLimit: number | null,
  ): { inline?: string; hash?: string } {
    if (inlineLimit !== null && value.data !== null) {
      const bytes = toBytes(value.data);
      if (bytes.length > inlineLimit) {
        return { hash: this.sendBlob(bytes) };
      }
    }
    return { inline: toInline(value) };
  }

  private sendBlob(bytes: Uint8Array<ArrayBuffer>): string {
    const hash = browser.storageInstrument.sha256(bytes.buffer);
    if (!this.sentHashes.delete(hash)) {
      void this.dataReceiver.saveContent(bytes, hash);
    }
    this.sentHashes.add(hash);
    if (this.sentHashes.size > MAX_SENT_HASHES) {
      this.sentHashes.delete(this.sentHashes.values().next().value!);
    }
    return hash;
  }

  public cleanup() {
    if (this.onChangedListener) {
      browser.storageInstrument.onChanged.removeListener(
        this.onChangedListener,
      );
    }
  }
}
