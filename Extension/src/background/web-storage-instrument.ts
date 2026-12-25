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

export class WebStorageInstrument {
  private readonly dataReceiver: DataReceiver;
  private onChangedListener?: (change: StorageChange) => void;

  constructor(dataReceiver: DataReceiver) {
    this.dataReceiver = dataReceiver;
  }

  public async run(crawlID: number) {
    this.onChangedListener = (change) => {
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
        old_value: toInline(change.oldValue),
        old_value_full_length: change.oldValue.fullLength,
        new_value: toInline(change.newValue),
        new_value_full_length: change.newValue.fullLength,
        time_stamp: new Date(change.timeStamp).toISOString(),
      };
      this.dataReceiver.saveRecord("storage_changes", update);
    };
    browser.storageInstrument.onChanged.addListener(this.onChangedListener);
    await browser.storageInstrument.enable(MAX_LENGTH, MAX_LENGTH);
  }

  public cleanup() {
    if (this.onChangedListener) {
      browser.storageInstrument.onChanged.removeListener(
        this.onChangedListener,
      );
    }
  }
}
