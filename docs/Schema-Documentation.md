# Schema Documentation

- [Schema Documentation](#schema-documentation)
  - [task](#task)
  - [crawl](#crawl)
  - [site_visits](#site_visits)
  - [crawl_history](#crawl_history)
  - [http_requests](#http_requests)
  - [http_responses](#http_responses)
  - [http_redirects](#http_redirects)
  - [javascript](#javascript)
  - [storage_changes](#storage_changes)
  - [javascript_cookies](#javascript_cookies)
  - [navigations](#navigations)
  - [callstacks](#callstacks)
  - [dns_responses](#dns_responses)
  - [incomplete_visits](#incomplete_visits)
  - [visit_events](#visit_events)

This is an overview of all tables currently existing in OpenWPM. Over time we want to add
a description for all fields and tables here.
If you have any questions on any field, please file an issue or ask in the [OpenWPM riot channel](https://matrix.to/#/#OpenWPM:mozilla.org?via=mozilla.org) and we'll
update the description of the field here.

`nullable` in the column tables is that of the Parquet output.

Older Parquet files lack `start_time` and `dtg`: when reading them together with newer ones, pass `schema=PQ_SCHEMAS[...]`, otherwise the column can be dropped.

## task

<!-- begin task: generated from openwpm/storage/schema.py -->

| Column Name     | Type   | nullable | Description |
| --------------- | ------ | -------- | ----------- |
| task_id         | int64  | False    | |
| start_time      | string |          | When the row was stored, UTC, `YYYY-MM-DD HH:MM:SS` |
| manager_params  | string | False    | |
| openwpm_version | string | False    | |
| browser_version | string | False    | |

<!-- end task -->

## crawl

<!-- begin crawl: generated from openwpm/storage/schema.py -->

| Column Name    | Type   | nullable | Description |
| -------------- | ------ | -------- | ----------- |
| browser_id     | uint32 | False    | |
| task_id        | int64  | False    | |
| browser_params | string | False    | |
| start_time     | string |          | When the row was stored, UTC, `YYYY-MM-DD HH:MM:SS` |

<!-- end crawl -->

## site_visits

<!-- begin site_visits: generated from openwpm/storage/schema.py -->

| Column Name | Type   | nullable | Description |
| ----------- | ------ | -------- | ----------- |
| visit_id    | int64  | False    | |
| browser_id  | uint32 | False    | |
| site_url    | string | False    | |
| site_rank   | uint32 |          | |

<!-- end site_visits -->

## crawl_history

<!-- begin crawl_history: generated from openwpm/storage/schema.py -->

| Column Name    | Type   | nullable | Description |
| -------------- | ------ | -------- | ----------- |
| browser_id     | uint32 | False    | |
| visit_id       | int64  | False    | |
| command        | string |          | |
| arguments      | string |          | |
| retry_number   | int8   |          | |
| command_status | string |          | |
| error          | string |          | |
| traceback      | string |          | |
| duration       | int64  |          | A timer that logs how long a command took (in milliseconds) |
| dtg            | string |          | UTC time at which storage received the command's outcome, `YYYY-MM-DD HH:MM:SS` |

<!-- end crawl_history -->

## http_requests

<!-- begin http_requests: generated from openwpm/storage/schema.py -->

| Column Name                  | Type   | nullable | Description |
| ---------------------------- | ------ | -------- | ----------- |
| incognito                    | int32  |          | |
| browser_id                   | uint32 |          | |
| visit_id                     | int64  |          | |
| extension_session_uuid       | string |          | |
| event_ordinal                | int64  |          | |
| window_id                    | int64  |          | |
| tab_id                       | int64  |          | |
| frame_id                     | int64  |          | |
| url                          | string | False    | |
| top_level_url                | string |          | NULL if Firefox names no document, as for subresources of a sandboxed top-level page. |
| parent_frame_id              | int64  |          | |
| frame_ancestors              | string |          | NULL if Firefox does not supply them. |
| method                       | string | False    | |
| referrer                     | string | False    | |
| headers                      | string | False    | |
| request_id                   | int64  | False    | |
| is_XHR                       | bool   |          | |
| is_third_party_channel       | bool   |          | |
| is_third_party_to_top_window | bool   |          | |
| triggering_origin            | string |          | NULL if Firefox names no origin: the crawler's own navigations and requests from opaque-origin (sandboxed, data:, file:) documents. |
| loading_origin               | string |          | NULL for top-level requests and for requests from opaque-origin (sandboxed, data:, file:) documents. |
| loading_href                 | string |          | NULL for top-level requests and for requests from opaque-origin (sandboxed, data:) documents. |
| req_call_stack               | string |          | |
| resource_type                | string | False    | |
| post_body                    | string |          | |
| post_body_raw                | string |          | |
| time_stamp                   | string | False    | |

<!-- end http_requests -->

## http_responses

A response that started has a row even if it was cut off, e.g. because its tab closed; `content_hash` is then NULL, as the body was never complete, and `time_stamp` is that of the error. A keepalive response that completes later is in the visit of its request.

<!-- begin http_responses: generated from openwpm/storage/schema.py -->

| Column Name            | Type   | nullable | Description |
| ---------------------- | ------ | -------- | ----------- |
| incognito              | int32  |          | |
| browser_id             | uint32 |          | |
| visit_id               | int64  |          | |
| extension_session_uuid | string |          | |
| event_ordinal          | int64  |          | |
| window_id              | int64  |          | |
| tab_id                 | int64  |          | |
| frame_id               | int64  |          | |
| url                    | string | False    | |
| method                 | string | False    | |
| response_status        | int64  |          | |
| response_status_text   | string | False    | |
| is_cached              | bool   | False    | |
| headers                | string | False    | |
| request_id             | int64  | False    | |
| location               | string | False    | |
| time_stamp             | string | False    | |
| content_hash           | string |          | |

<!-- end http_responses -->

## http_redirects

<!-- begin http_redirects: generated from openwpm/storage/schema.py -->

| Column Name            | Type   | nullable | Description |
| ---------------------- | ------ | -------- | ----------- |
| incognito              | int32  |          | |
| browser_id             | uint32 |          | |
| visit_id               | int64  |          | |
| old_request_url        | string |          | |
| old_request_id         | string |          | |
| new_request_url        | string |          | |
| new_request_id         | string |          | |
| extension_session_uuid | string |          | |
| event_ordinal          | int64  |          | |
| window_id              | int64  |          | |
| tab_id                 | int64  |          | |
| frame_id               | int64  |          | |
| response_status        | int64  |          | |
| response_status_text   | string | False    | |
| headers                | string |          | |
| time_stamp             | string | False    | |

<!-- end http_redirects -->

## javascript

<!-- begin javascript: generated from openwpm/storage/schema.py -->

| Column Name               | Type   | nullable | Description |
| ------------------------- | ------ | -------- | ----------- |
| incognito                 | int32  |          | |
| browser_id                | uint32 |          | |
| visit_id                  | int64  |          | |
| extension_session_uuid    | string |          | |
| event_ordinal             | int64  |          | |
| page_scoped_event_ordinal | int64  |          | |
| window_id                 | int64  |          | |
| tab_id                    | int64  |          | |
| frame_id                  | int64  |          | |
| script_url                | string |          | |
| script_line               | string |          | |
| script_col                | string |          | |
| func_name                 | string |          | |
| script_loc_eval           | string |          | |
| document_url              | string |          | |
| top_level_url             | string |          | Legacy: in a frame of another origin than the top-level page, a record made while leaving can have the next page's URL. |
| call_stack                | string |          | |
| symbol                    | string |          | |
| receiver                  | string |          | Stealth only: interface of the object the member was called, read or set on (`GainNode` for `AudioNode.connect`). `openwpm.utilities.db_utils.legacy_symbol` maps `symbol` and `receiver` to legacy's `symbol`. |
| operation                 | string |          | |
| value                     | string |          | For a `call`, what it returned, only with stealth's `logCallResults`. Lone surrogates are written as `\uXXXX`. |
| arguments                 | string |          | |
| time_stamp                | string | False    | |

<!-- end javascript -->

## storage_changes

storage_type: cookie, local, session

operation: set, remove, clear (local, session)

Cookies have no window, document or origin. A cookie removed with change_cause
"overwrite" is described by its replacement, whose value is in new_value.
Lone surrogates in local and session keys and values are written as \uXXXX.
Longer keys and values are cut to 65536 UTF-16 units (65535 where a surrogate
pair would be split). Then, and only then, *_full_length is the length they had.
With storage_value_inline_limit no value is cut. A local or session value over
the limit is NULL here, and *_hash is the SHA-256 it is stored under in the
unstructured storage.

<!-- begin storage_changes: generated from openwpm/storage/schema.py -->

| Column Name            | Type   | nullable | Description |
| ---------------------- | ------ | -------- | ----------- |
| browser_id             | uint32 |          | |
| visit_id               | int64  |          | |
| extension_session_uuid | string |          | |
| event_ordinal          | int64  |          | |
| window_id              | int64  |          | |
| tab_id                 | int64  |          | |
| frame_id               | int64  |          | |
| document_url           | string |          | |
| top_level_url          | string |          | |
| storage_type           | string | False    | |
| origin                 | string |          | |
| partition_key          | string |          | |
| operation              | string | False    | |
| key                    | string |          | |
| key_full_length        | int64  |          | |
| old_value              | string |          | |
| old_value_full_length  | int64  |          | |
| old_value_hash         | string |          | |
| new_value              | string |          | |
| new_value_full_length  | int64  |          | |
| new_value_hash         | string |          | |
| change_cause           | string |          | |
| expiry                 | string |          | |
| is_http_only           | bool   |          | |
| is_host_only           | bool   |          | |
| is_session             | bool   |          | |
| host                   | string |          | |
| is_secure              | bool   |          | |
| path                   | string |          | |
| same_site              | string |          | |
| first_party_domain     | string |          | |
| store_id               | string |          | |
| time_stamp             | string | False    | |

<!-- end storage_changes -->

## javascript_cookies

Replaced by `storage_changes` (see `openwpm/storage/schema.sql`), from which `openwpm.utilities.rebuild_javascript_cookies` rebuilds it.

| Column Name            | Type   | nullable | Description |
| ---------------------- | ------ | -------- | ----------- |
| browser_id             | uint32 |          |             |
| visit_id               | int64  |          |             |
| extension_session_uuid | string |          |             |
| event_ordinal          | int64  |          |             |
| record_type            | string |          |             |
| change_cause           | string |          |             |
| expiry                 | string |          |             |
| is_http_only           | bool   |          |             |
| is_host_only           | bool   |          |             |
| is_session             | bool   |          |             |
| host                   | string |          |             |
| is_secure              | bool   |          |             |
| name                   | string |          |             |
| path                   | string |          |             |
| value                  | string |          |             |
| same_site              | string |          |             |
| first_party_domain     | string |          |             |
| store_id               | string |          |             |
| time_stamp             | string |          |

## navigations

Every complete visit includes a navigation to `about:blank` by OpenWPM, in the tab it opens at the end.

Older Parquet files have `time_stamp` instead of `committed_time_stamp`: when reading them together with newer ones, pass `schema=PQ_SCHEMAS["navigations"]`, otherwise the new column can be dropped.

<!-- begin navigations: generated from openwpm/storage/schema.py -->

| Column Name                   | Type   | nullable | Description |
| ----------------------------- | ------ | -------- | ----------- |
| incognito                     | int32  |          | |
| browser_id                    | uint32 |          | |
| visit_id                      | int64  |          | |
| extension_session_uuid        | string |          | |
| process_id                    | int64  |          | Always NULL: Firefox does not supply it. |
| window_id                     | int64  |          | |
| tab_id                        | int64  |          | |
| tab_opener_tab_id             | int64  |          | |
| frame_id                      | int64  |          | |
| parent_frame_id               | int64  |          | |
| window_width                  | int64  |          | |
| window_height                 | int64  |          | |
| window_type                   | string |          | |
| tab_width                     | int64  |          | |
| tab_height                    | int64  |          | |
| tab_cookie_store_id           | string |          | |
| uuid                          | string |          | |
| url                           | string |          | |
| transition_qualifiers         | string |          | |
| transition_type               | string |          | |
| before_navigate_event_ordinal | int64  |          | |
| before_navigate_time_stamp    | string |          | |
| committed_event_ordinal       | int64  |          | |
| committed_time_stamp          | string |          | |

<!-- end navigations -->

## callstacks

<!-- begin callstacks: generated from openwpm/storage/schema.py -->

| Column Name | Type   | nullable | Description |
| ----------- | ------ | -------- | ----------- |
| visit_id    | int64  | False    | |
| request_id  | int64  | False    | |
| browser_id  | uint32 | False    | |
| call_stack  | string |          | JavaScript stack that initiated the request, one frame per line, innermost first: `name@file:line:column;asyncCause`. In name and file, backslashes, control characters, U+2028, U+2029 and lone surrogates are written as `\uXXXX`, in name also `@`. The content of `data:` URLs is stripped. A stack can be cut without a mark: it has at most 64 frames, none is added once it exceeds 131072 characters, and names and files are cut at 4096. |

<!-- end callstacks -->

## dns_responses

<!-- begin dns_responses: generated from openwpm/storage/schema.py -->

| Column Name    | Type   | nullable | Description |
| -------------- | ------ | -------- | ----------- |
| request_id     | int64  | False    | |
| browser_id     | uint32 | False    | |
| visit_id       | int64  | False    | |
| hostname       | string |          | |
| redirect_url   | string |          | |
| addresses      | string |          | |
| used_address   | string |          | |
| canonical_name | string |          | |
| is_TRR         | bool   |          | |
| error          | string |          | |
| time_stamp     | string | False    | |

<!-- end dns_responses -->

## incomplete_visits

Visits that were interrupted, or of which a record or a saved file was lost.
Their `CommandSequence` callback gets `False`, unless the loss came after it ran.
If the disk is full, a visit may be missing here although its callback got `False`.

<!-- begin incomplete_visits: generated from openwpm/storage/schema.py -->

| Column Name | Type  | nullable | Description |
| ----------- | ----- | -------- | ----------- |
| visit_id    | int64 | False    | |

<!-- end incomplete_visits -->

## visit_events

How each visit went, one row per visit. Join it to `site_visits` on `visit_id`;
a visit without a row was cut off, or was crawled by a version without this
table.
Losing a row does not make its visit incomplete.

`failure_phase` is NULL if storage confirmed the visit. The callback can still
differ: it gets `False` if data is lost later, and after `storage` with `UNKNOWN`
it can get `True`.

`records`, `files`, `file_bytes`, `lost` and `storage_finalize_ms` are NULL if
storage gave no report: it was gone, or did not answer in time, as for a failed
visit while its uploads run. Of a failed visit, `files`, `file_bytes` and `lost`
are lower bounds: storage does not wait for its browser's uploads, and counts
what the browser sends later to the next visit.

<!-- begin visit_events: generated from openwpm/storage/schema.py -->

| Column Name         | Type   | nullable | Description |
| ------------------- | ------ | -------- | ----------- |
| visit_id            | int64  | False    | |
| browser_id          | uint32 | False    | |
| started_at          | string |          | UTC, ISO 8601 |
| duration_ms         | int64  |          | Including restarts and draining |
| failure_phase       | string |          | NULL if counted good, else `launch`, `command`, `storage` or `task_manager` |
| failure_detail      | string |          | Command's class name, storage's answer or the exception |
| confirm_ms          | int64  |          | Time storage took to confirm the visit |
| drain_ms            | int64  |          | Wait for late records, NULL for confirmed visits |
| restarts            | string |          | JSON list of `{when, reason, ms, attempts, ok}` |
| settle_ms           | int64  |          | Sum of the waits for pages to settle |
| still_open          | string |          | JSON of what was still open |
| unfinished_handlers | string |          | JSON list of extension handlers still running at the end |
| records             | string |          | JSON `{table: received}` |
| files               | int64  |          | Files received |
| file_bytes          | int64  |          | Their size |
| lost                | string |          | JSON list of what was lost |
| storage_finalize_ms | int64  |          | Time storage took to write the visit |

<!-- end visit_events -->

A `failure_phase` of `task_manager` without a failed command names, as
`failure_detail`, the exception or the restart reason that cut the visit off.

The `reason` of a restart is one of:

| Reason           | The browser was restarted because                           |
| ---------------- | ----------------------------------------------------------- |
| `command_failed` | A command failed or timed out                               |
| `command_asked`  | A command asked for it                                      |
| `memory`         | It used too much memory                                     |
| `profile_size`   | Its profile grew too large                                  |
| `reset`          | The `CommandSequence` asked for a new profile               |
| `unconfirmed`    | Storage did not confirm the visit                           |
| `browser_quit`   | A command after the end of the visit needed Firefox to quit |
| `thread_error`   | The command thread raised                                   |

`lost` can hold `record:<table>`, `file`, `files_flush`, `message` (one from the
browser was unreadable) and `finalize` (writing the visit's records failed).

`still_open` can hold `close`, which counts what the extension still waited for
after the last wait, by kind, and `service_workers`, the sites whose workers
still ran. A command that timed out or was killed reports neither.
