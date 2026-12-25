import { DataReceiver } from "../lib/data-receiver";
import { incrementedEventOrdinal } from "../lib/extension-session-event-ordinal";
import { extensionSessionUuid } from "../lib/extension-session-uuid";
import { escapeString } from "../lib/string-utils";
import { StorageChangeRecord } from "../schema";
import Cookie = browser.cookies.Cookie;
import OnChangedCause = browser.cookies.OnChangedCause;

/**
 * The cookie's partition in the form Firefox and web storage records use:
 * `(scheme,site[,port][,f])`, or "" if it is not partitioned.
 */
const partitionKeyOf = ({ domain, partitionKey }: Cookie): string => {
  const parts = partitionKey?.topLevelSite?.match(
    /^([^:]+):\/\/(.*?)(?::(\d+))?$/,
  );
  if (!parts) {
    return "";
  }
  const [, scheme, site, port] = parts;
  const sameSite = `.${domain}`.endsWith(`.${site}`);
  const key = [scheme, site];
  if (port) {
    key.push(port);
  }
  // The API also sets hasCrossSiteAncestor for every cross-site cookie.
  if (sameSite && partitionKey?.hasCrossSiteAncestor) {
    key.push("f");
  }
  return `(${key.join(",")})`;
};

const cookieColumns = (cookie: Cookie) => {
  // Expiry time (in seconds)
  // May return ~Max(int64). I believe this is a session
  // cookie which doesn't expire. Sessions cookies with
  // non-max expiry time expire after session or at expiry.
  const expiryTime = cookie.expirationDate; // returns seconds
  let expiryTimeString;
  const maxInt64 = 9223372036854776000;
  if (!expiryTime || expiryTime === maxInt64) {
    expiryTimeString = "9999-12-31T21:59:59.000Z";
  } else {
    const expiryTimeDate = new Date(expiryTime * 1000); // requires milliseconds
    expiryTimeString = expiryTimeDate.toISOString();
  }
  return {
    storage_type: "cookie" as const,
    partition_key: escapeString(partitionKeyOf(cookie)),
    key: escapeString(cookie.name),
    expiry: expiryTimeString,
    is_http_only: cookie.httpOnly,
    is_host_only: cookie.hostOnly,
    is_session: cookie.session,
    host: escapeString(cookie.domain),
    is_secure: cookie.secure,
    path: escapeString(cookie.path),
    same_site: escapeString(cookie.sameSite),
    first_party_domain: escapeString(cookie.firstPartyDomain),
    store_id: escapeString(cookie.storeId),
    time_stamp: new Date().toISOString(),
  };
};

export class CookieInstrument {
  private readonly dataReceiver: DataReceiver;
  private onChangedListener:
    | ((changeInfo: {
        removed: boolean;
        cookie: Cookie;
        cause: OnChangedCause;
      }) => Promise<void>)
    | undefined;

  constructor(dataReceiver: DataReceiver) {
    this.dataReceiver = dataReceiver;
  }

  public run(crawlID: number) {
    // Instrument cookie changes
    this.onChangedListener = async (changeInfo: {
      /** True if a cookie was removed. */
      removed: boolean;
      /** Information about the cookie that was set or removed. */
      cookie: Cookie;
      /** The underlying reason behind the cookie's change. */
      cause: OnChangedCause;
    }) => {
      const { removed, cookie, cause } = changeInfo;
      const value = escapeString(cookie.value);
      const update: StorageChangeRecord = {
        operation: removed ? "remove" : "set",
        // An overwrite is reported as a removal and an addition that both carry
        // the new cookie; its old value is not available.
        ...(removed && cause !== "overwrite"
          ? { old_value: value }
          : { new_value: value }),
        change_cause: cause,
        browser_id: crawlID,
        extension_session_uuid: extensionSessionUuid,
        event_ordinal: incrementedEventOrdinal(),
        ...cookieColumns(cookie),
      };
      this.dataReceiver.saveRecord("storage_changes", update);
    };
    browser.cookies.onChanged.addListener(this.onChangedListener);
  }

  public async saveAllCookies(crawlID: number) {
    const allCookies = await browser.cookies.getAll({});
    await Promise.all(
      allCookies.map((cookie: Cookie) => {
        const update: StorageChangeRecord = {
          operation: "snapshot",
          new_value: escapeString(cookie.value),
          browser_id: crawlID,
          extension_session_uuid: extensionSessionUuid,
          ...cookieColumns(cookie),
        };
        return this.dataReceiver.saveRecord("storage_changes", update);
      }),
    );
  }

  public cleanup() {
    if (this.onChangedListener) {
      browser.cookies.onChanged.removeListener(this.onChangedListener);
    }
  }
}
