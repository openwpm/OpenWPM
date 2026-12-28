/* This file is sourced during the initialization
 * of the crawler. Make sure everything is CREATE
 * IF NOT EXISTS, otherwise there will be errors
 * IF YOU CHANGE THIS FILE ALSO CHANGE test_values.py and parquet_schema.py
 * AND Schema-Documentation.md
 */

CREATE TABLE IF NOT EXISTS task (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_time DATETIME DEFAULT CURRENT_TIMESTAMP,
    manager_params TEXT NOT NULL,
    openwpm_version TEXT NOT NULL,
    browser_version TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS crawl (
    browser_id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,
    browser_params TEXT NOT NULL,
    start_time DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(task_id) REFERENCES task(task_id));

/*
# site_visits
 */
CREATE TABLE IF NOT EXISTS site_visits (
    visit_id INTEGER PRIMARY KEY,
    browser_id INTEGER NOT NULL,
    site_url VARCHAR(500) NOT NULL,
    site_rank INTEGER,
    FOREIGN KEY(browser_id) REFERENCES crawl(browser_id));

/*
# crawl_history
 */
CREATE TABLE IF NOT EXISTS crawl_history (
    browser_id INTEGER,
    visit_id INTEGER,
    command TEXT,
    arguments TEXT,
    retry_number INTEGER,
    command_status TEXT,
    error TEXT,
    traceback TEXT,
    duration INTEGER,
    dtg DATETIME DEFAULT (CURRENT_TIMESTAMP),
    FOREIGN KEY(browser_id) REFERENCES crawl(browser_id));

/*
# http_requests
 */
CREATE TABLE IF NOT EXISTS http_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incognito INTEGER,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  extension_session_uuid TEXT,
  event_ordinal INTEGER,
  window_id INTEGER,
  tab_id INTEGER,
  frame_id INTEGER,
  url TEXT NOT NULL,
  top_level_url TEXT,
  parent_frame_id INTEGER,
  frame_ancestors TEXT,
  method TEXT NOT NULL,
  referrer TEXT NOT NULL,
  headers TEXT NOT NULL,
  request_id INTEGER NOT NULL,
  is_XHR INTEGER,
  is_third_party_channel INTEGER,
  is_third_party_to_top_window INTEGER,
  triggering_origin TEXT,
  loading_origin TEXT,
  loading_href TEXT,
  req_call_stack TEXT,
  resource_type TEXT NOT NULL,
  post_body TEXT,
  post_body_raw TEXT,
  time_stamp DATETIME NOT NULL
);

/*
# http_responses
 */
CREATE TABLE IF NOT EXISTS http_responses(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incognito INTEGER,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  extension_session_uuid TEXT,
  event_ordinal INTEGER,
  window_id INTEGER,
  tab_id INTEGER,
  frame_id INTEGER,
  url TEXT NOT NULL,
  method TEXT NOT NULL,
  response_status INTEGER,
  response_status_text TEXT NOT NULL,
  is_cached INTEGER NOT NULL,
  headers TEXT NOT NULL,
  request_id INTEGER NOT NULL,
  location TEXT NOT NULL,
  time_stamp DATETIME NOT NULL,
  content_hash TEXT
);

/*
# http_redirects
 */
CREATE TABLE IF NOT EXISTS http_redirects(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incognito INTEGER,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  old_request_url TEXT,
  old_request_id TEXT,
  new_request_url TEXT,
  new_request_id TEXT,
  extension_session_uuid TEXT,
  event_ordinal INTEGER,
  window_id INTEGER,
  tab_id INTEGER,
  frame_id INTEGER,
  response_status INTEGER NOT NULL,
  response_status_text TEXT NOT NULL,
  headers TEXT NOT NULL,
  time_stamp DATETIME NOT NULL
);

/*
# javascript
 */
CREATE TABLE IF NOT EXISTS javascript(
  id INTEGER PRIMARY KEY,
  incognito INTEGER,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  extension_session_uuid TEXT,
  event_ordinal INTEGER,
  page_scoped_event_ordinal INTEGER,
  window_id INTEGER,
  tab_id INTEGER,
  frame_id INTEGER,
  script_url TEXT,
  script_line TEXT,
  script_col TEXT,
  func_name TEXT,
  script_loc_eval TEXT,
  document_url TEXT,
  top_level_url TEXT,
  call_stack TEXT,
  symbol TEXT,
  receiver TEXT,
  operation TEXT,
  value TEXT,
  arguments TEXT,
  time_stamp DATETIME NOT NULL
);

/*
# storage_changes
# storage_type: cookie, local, session
# operation: set, remove, clear (local, session)
# Cookies have no window, document or origin. A cookie removed with change_cause
# "overwrite" is described by its replacement, whose value is in new_value.
# Lone surrogates in local and session keys and values are written as \uXXXX.
# Longer keys and values are cut to 65536 UTF-16 units (65535 where a surrogate
# pair would be split). Then, and only then, *_full_length is the length they had.
# With storage_value_inline_limit no value is cut. A local or session value over
# the limit is NULL here, and *_hash is the SHA-256 it is stored under in the
# unstructured storage.
 */
CREATE TABLE IF NOT EXISTS storage_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  extension_session_uuid TEXT,
  event_ordinal INTEGER,
  window_id INTEGER,
  tab_id INTEGER,
  frame_id INTEGER,
  document_url TEXT,
  top_level_url TEXT,
  storage_type TEXT NOT NULL,
  origin TEXT,
  partition_key TEXT,
  operation TEXT NOT NULL,
  key TEXT,
  key_full_length INTEGER,
  old_value TEXT,
  old_value_full_length INTEGER,
  old_value_hash TEXT,
  new_value TEXT,
  new_value_full_length INTEGER,
  new_value_hash TEXT,
  change_cause TEXT,
  expiry DATETIME,
  is_http_only INTEGER,
  is_host_only INTEGER,
  is_session INTEGER,
  host TEXT,
  is_secure INTEGER,
  path TEXT,
  same_site TEXT,
  first_party_domain TEXT,
  store_id TEXT,
  time_stamp DATETIME NOT NULL
);

/*
# Navigations
 */
CREATE TABLE IF NOT EXISTS navigations(
  id INTEGER,
  incognito INTEGER,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  extension_session_uuid TEXT,
  process_id INTEGER,
  window_id INTEGER,
  tab_id INTEGER,
  tab_opener_tab_id INTEGER,
  frame_id INTEGER,
  parent_frame_id INTEGER,
  window_width INTEGER,
  window_height INTEGER,
  window_type TEXT,
  tab_width INTEGER,
  tab_height INTEGER,
  tab_cookie_store_id TEXT,
  uuid TEXT,
  url TEXT,
  transition_qualifiers TEXT,
  transition_type TEXT,
  before_navigate_event_ordinal INTEGER,
  before_navigate_time_stamp DATETIME,
  committed_event_ordinal INTEGER,
  committed_time_stamp DATETIME
);

/*
# Callstacks
 */
CREATE TABLE IF NOT EXISTS callstacks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id INTEGER NOT NULL,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  call_stack TEXT
);

/*
 # Logging all interrupted visits
 */
CREATE TABLE IF NOT EXISTS incomplete_visits (
   visit_id INTEGER NOT NULL
);

/*
# One row per visit about how it went
 */
CREATE TABLE IF NOT EXISTS visit_events(
  visit_id INTEGER PRIMARY KEY,
  browser_id INTEGER NOT NULL,
  started_at DATETIME,
  duration_ms INTEGER,
  failure_phase TEXT,
  failure_detail TEXT,
  confirm_ms INTEGER,
  drain_ms INTEGER,
  restarts TEXT,
  settle_ms INTEGER,
  still_open TEXT,
  unfinished_handlers TEXT,
  records TEXT,
  files INTEGER,
  file_bytes INTEGER,
  lost TEXT,
  storage_finalize_ms INTEGER
);

/* 
# DNS Requests
 */
CREATE TABLE IF NOT EXISTS dns_responses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id INTEGER NOT NULL,
  browser_id INTEGER NOT NULL,
  visit_id INTEGER NOT NULL,
  hostname TEXT,
  redirect_url TEXT,
  addresses TEXT,
  used_address TEXT,
  canonical_name TEXT,
  is_TRR INTEGER,
  error TEXT,
  time_stamp DATETIME NOT NULL
 );
