import OnChangedCause = browser.cookies.OnChangedCause;

export type DateTime = string;

// https://www.unicode.org/reports/tr35/tr35-dates.html#Date_Field_Symbol_Table
export const dateTimeUnicodeFormatString = "yyyy-MM-dd'T'HH:mm:ss.SSSXX";

/**
 * Corresponds to webNavigation.onBeforeNavigate and webNavigation.onCommitted
 */
export interface Navigation {
  id?: number;
  incognito?: number;
  browser_id?: number;
  visit_id?: number;
  extension_session_uuid?: string;
  process_id?: number;
  window_id?: number;
  tab_id?: number;
  tab_opener_tab_id?: number;
  frame_id?: number;
  parent_frame_id?: number;
  window_width?: number;
  window_height?: number;
  window_type?: string;
  tab_width?: number;
  tab_height?: number;
  tab_cookie_store_id?: string;
  uuid?: string;
  url?: string;
  transition_qualifiers?: string;
  transition_type?: string;
  before_navigate_event_ordinal?: number;
  before_navigate_time_stamp?: DateTime;
  committed_event_ordinal?: number;
  committed_time_stamp?: DateTime;
}

/**
 * Corresponds to webRequest.onBeforeSendHeaders
 */
export interface HttpRequest {
  id?: number;
  incognito?: number;
  browser_id?: number;
  visit_id?: number;
  extension_session_uuid?: string;
  event_ordinal?: number;
  window_id?: number;
  tab_id?: number;
  frame_id?: number;
  url: string;
  top_level_url?: string;
  parent_frame_id?: number;
  frame_ancestors?: string;
  method: string;
  referrer: string;
  headers: string;
  request_id: number;
  is_XHR?: number;
  is_third_party_channel?: number;
  is_third_party_to_top_window?: number;
  triggering_origin?: string;
  loading_origin?: string;
  loading_href?: string;
  req_call_stack?: string;
  resource_type: string;
  post_body?: string;
  post_body_raw?: string;
  time_stamp: DateTime;
}

/**
 * Corresponds to webRequest.onCompleted
 */
export interface HttpResponse {
  id?: number;
  incognito?: number;
  browser_id?: number;
  visit_id?: number;
  extension_session_uuid?: string;
  event_ordinal?: number;
  window_id?: number;
  tab_id?: number;
  frame_id?: number;
  url: string;
  method: string;
  // referrer: string;
  response_status: number;
  response_status_text: string;
  is_cached: number;
  headers: string;
  request_id: number;
  location: string;
  time_stamp: DateTime;
  content_hash?: string;
}

/**
 * Corresponds to webRequest.onBeforeRedirect
 */
export interface HttpRedirect {
  id?: number;
  incognito?: number;
  browser_id?: number;
  visit_id?: number;
  old_request_url?: string;
  old_request_id?: string;
  new_request_url?: string;
  // redirectRequestId is not exposed by the WebExtension API, so this is
  // always null; null is persisted as SQL NULL.
  new_request_id?: string | null;
  extension_session_uuid?: string;
  event_ordinal?: number;
  window_id?: number;
  tab_id?: number;
  frame_id?: number;
  response_status?: number;
  response_status_text?: string;
  headers?: string;
  time_stamp: DateTime;
}

export interface JavascriptOperation {
  id?: number;
  incognito?: number;
  browser_id?: number;
  visit_id?: number;
  extension_session_uuid?: string;
  event_ordinal?: number;
  page_scoped_event_ordinal?: number;
  window_id?: number;
  tab_id?: number;
  frame_id?: number;
  script_url?: string;
  script_line?: string;
  script_col?: string;
  func_name?: string;
  script_loc_eval?: string;
  document_url?: string;
  top_level_url?: string;
  call_stack?: string;
  symbol?: string;
  receiver?: string;
  operation?: string;
  value?: string;
  arguments?: string;
  time_stamp: DateTime;
}

export interface JavascriptCookie {
  expiry?: DateTime;
  is_http_only?: number;
  is_host_only?: number;
  is_session?: number;
  host?: string;
  is_secure?: number;
  name?: string;
  path?: string;
  value?: string;
  same_site?: string;
  first_party_domain?: string;
  store_id?: string;
  time_stamp: DateTime;
}

/**
 * DNS results
 */
export interface DnsResolved {
  browser_id?: number;
  visit_id?: number;
  hostname: string;
  request_id: number;
  redirect_url?: string;
  time_stamp: DateTime;
  addresses?: string;
  used_address?: string;
  canonical_name?: string;
  is_TRR?: string;
  error?: string;
}

/**
 * Corresponds to cookies.onChanged
 */
export interface JavascriptCookieRecord extends JavascriptCookie {
  id?: number;
  browser_id?: number;
  visit_id?: number;
  extension_session_uuid?: string;
  event_ordinal?: number;
  record_type?: "deleted" | "added-or-changed" | "manual-export";
  change_cause?: OnChangedCause;
}

/** A change to a page's localStorage or sessionStorage. */
export interface StorageChangeRecord {
  id?: number;
  browser_id?: number;
  visit_id?: number;
  extension_session_uuid?: string;
  event_ordinal?: number;
  window_id?: number;
  tab_id?: number;
  frame_id?: number;
  document_url?: string;
  top_level_url?: string;
  storage_type: "local" | "session";
  origin?: string;
  partition_key?: string;
  operation: "set" | "remove" | "clear";
  key?: string;
  key_full_length?: number;
  old_value?: string;
  old_value_full_length?: number;
  new_value?: string;
  new_value_full_length?: number;
  time_stamp: DateTime;
}
