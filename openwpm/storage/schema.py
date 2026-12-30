"""The tables of the structured storage, for SQLite and Parquet alike.

IF YOU CHANGE THIS FILE run `python -m openwpm.storage.schema` to regenerate
schema.sql and the tables of docs/Schema-Documentation.md, and also change
test_values.py
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import pyarrow as pa


@dataclass(frozen=True)
class Type:
    sql: str
    arrow: pa.DataType


TEXT = Type("TEXT", pa.string())
VARCHAR_500 = Type("VARCHAR(500)", pa.string())
TIMESTAMP = Type("DATETIME", pa.string())
BOOL = Type("INTEGER", pa.bool_())
INT8 = Type("INTEGER", pa.int8())
INT32 = Type("INTEGER", pa.int32())
UINT32 = Type("INTEGER", pa.uint32())
INT64 = Type("INTEGER", pa.int64())


@dataclass(frozen=True)
class Column:
    name: str
    type: Type
    nullable: bool = True
    primary_key: bool = False
    autoincrement: bool = False
    default: Optional[str] = None
    references: Optional[str] = None
    description: str = ""
    # Where SQLite and Parquet differ, along with Table.parquet_order
    sql_only: bool = False
    parquet_nullable: Optional[bool] = None

    def arrow(self) -> pa.Field:
        nullable = self.parquet_nullable
        if nullable is None:
            nullable = self.nullable and not self.primary_key
        return pa.field(self.name, self.type.arrow, nullable=nullable)

    def sql(self) -> str:
        words = [self.name, self.type.sql]
        if self.primary_key:
            words.append("PRIMARY KEY")
        if self.autoincrement:
            words.append("AUTOINCREMENT")
        if not self.nullable:
            words.append("NOT NULL")
        if self.default:
            words.append(f"DEFAULT {self.default}")
        return " ".join(words)


@dataclass(frozen=True)
class Table:
    name: str
    columns: Tuple[Column, ...]
    comment: str = ""
    # Only if it differs from the order of the columns
    parquet_order: Tuple[str, ...] = ()

    def arrow(self) -> pa.Schema:
        columns = [c for c in self.columns if not c.sql_only]
        if self.parquet_order:
            columns.sort(key=lambda c: self.parquet_order.index(c.name))
        return pa.schema([c.arrow() for c in columns])

    def markdown(self) -> str:
        descriptions = {c.name: c.description for c in self.columns}
        rows: List[Tuple[str, ...]] = [
            ("Column Name", "Type", "nullable", "Description")
        ]
        for field in self.arrow():
            nullable = "" if field.nullable else "False"
            description = descriptions[field.name]
            if "|" in description or description.splitlines() not in (
                [],
                [description],
            ):
                raise ValueError(
                    f"{self.name}.{field.name}: a description can't contain"
                    " '|' or a line break"
                )
            row = (field.name, str(field.type), nullable, description)
            rows.append(row)
        # Descriptions are not padded: a long one would reflow the whole table
        widths = [max(len(row[i]) for row in rows) for i in range(3)]
        rows.insert(1, (*("-" * width for width in widths), "-" * 11))
        lines = []
        for *cells, description in rows:
            padded = [
                cell.ljust(width) for cell, width in zip(cells, widths, strict=True)
            ]
            end = f"{description} |" if description else "|"
            lines.append(f"| {' | '.join(padded)} | {end}\n")
        return "".join(lines)

    def sql(self) -> str:
        lines = [c.sql() for c in self.columns]
        lines += [
            f"FOREIGN KEY({c.name}) REFERENCES {c.references}"
            for c in self.columns
            if c.references
        ]
        body = ",\n".join(f"    {line}" for line in lines)
        statement = f"CREATE TABLE IF NOT EXISTS {self.name} (\n{body}\n);\n"
        if not self.comment:
            return statement
        # Outside the statement: SQLite stores what is inside it
        comment = "".join(f" * {line}\n" for line in self.comment.splitlines())
        return f"/*\n{comment} */\n{statement}"


TABLES: Tuple[Table, ...] = (
    Table(
        "task",
        (
            Column("task_id", INT64, primary_key=True, autoincrement=True),
            Column(
                "start_time",
                TIMESTAMP,
                default="CURRENT_TIMESTAMP",
                description="When the row was stored, UTC, `YYYY-MM-DD HH:MM:SS`",
            ),
            Column("manager_params", TEXT, nullable=False),
            Column("openwpm_version", TEXT, nullable=False),
            Column("browser_version", TEXT, nullable=False),
        ),
    ),
    Table(
        "crawl",
        (
            Column("browser_id", UINT32, primary_key=True),
            Column("task_id", INT64, nullable=False, references="task(task_id)"),
            Column("browser_params", TEXT, nullable=False),
            Column(
                "start_time",
                TIMESTAMP,
                default="CURRENT_TIMESTAMP",
                description="When the row was stored, UTC, `YYYY-MM-DD HH:MM:SS`",
            ),
        ),
    ),
    Table(
        "site_visits",
        (
            Column("visit_id", INT64, primary_key=True),
            Column(
                "browser_id", UINT32, nullable=False, references="crawl(browser_id)"
            ),
            Column("site_url", VARCHAR_500, nullable=False),
            Column("site_rank", UINT32),
        ),
    ),
    Table(
        "crawl_history",
        (
            Column(
                "browser_id",
                UINT32,
                references="crawl(browser_id)",
                parquet_nullable=False,
            ),
            Column("visit_id", INT64, parquet_nullable=False),
            Column("command", TEXT),
            Column("arguments", TEXT),
            Column("retry_number", INT8),
            Column("command_status", TEXT),
            Column("error", TEXT),
            Column("traceback", TEXT),
            Column(
                "duration",
                INT64,
                description="A timer that logs how long a command took (in milliseconds)",
            ),
            Column(
                "dtg",
                TIMESTAMP,
                default="(CURRENT_TIMESTAMP)",
                description="UTC time at which storage received the command's outcome, `YYYY-MM-DD HH:MM:SS`",
            ),
        ),
    ),
    Table(
        "http_requests",
        (
            Column("id", INT64, primary_key=True, autoincrement=True, sql_only=True),
            Column("incognito", INT32),
            Column("browser_id", UINT32, nullable=False, parquet_nullable=True),
            Column("visit_id", INT64, nullable=False, parquet_nullable=True),
            Column("extension_session_uuid", TEXT),
            Column("event_ordinal", INT64),
            Column("window_id", INT64),
            Column("tab_id", INT64),
            Column("frame_id", INT64),
            Column("url", TEXT, nullable=False),
            Column(
                "top_level_url",
                TEXT,
                description="NULL if Firefox names no document, as for subresources of a sandboxed top-level page.",
            ),
            Column("parent_frame_id", INT64),
            Column(
                "frame_ancestors",
                TEXT,
                description="NULL if Firefox does not supply them.",
            ),
            Column("method", TEXT, nullable=False),
            Column("referrer", TEXT, nullable=False),
            Column("headers", TEXT, nullable=False),
            Column("request_id", INT64, nullable=False),
            Column("is_XHR", BOOL),
            Column("is_third_party_channel", BOOL),
            Column("is_third_party_to_top_window", BOOL),
            Column(
                "triggering_origin",
                TEXT,
                description="NULL if Firefox names no origin: the crawler's own navigations and requests from opaque-origin (sandboxed, data:, file:) documents.",
            ),
            Column(
                "loading_origin",
                TEXT,
                description="NULL for top-level requests and for requests from opaque-origin (sandboxed, data:, file:) documents.",
            ),
            Column(
                "loading_href",
                TEXT,
                description="NULL for top-level requests and for requests from opaque-origin (sandboxed, data:) documents.",
            ),
            Column("req_call_stack", TEXT),
            Column("resource_type", TEXT, nullable=False),
            Column("post_body", TEXT),
            Column("post_body_raw", TEXT),
            Column("time_stamp", TIMESTAMP, nullable=False),
        ),
    ),
    Table(
        "http_responses",
        (
            Column("id", INT64, primary_key=True, autoincrement=True, sql_only=True),
            Column("incognito", INT32),
            Column("browser_id", UINT32, nullable=False, parquet_nullable=True),
            Column("visit_id", INT64, nullable=False, parquet_nullable=True),
            Column("extension_session_uuid", TEXT),
            Column("event_ordinal", INT64),
            Column("window_id", INT64),
            Column("tab_id", INT64),
            Column("frame_id", INT64),
            Column("url", TEXT, nullable=False),
            Column("method", TEXT, nullable=False),
            Column("response_status", INT64),
            Column("response_status_text", TEXT, nullable=False),
            Column("is_cached", BOOL, nullable=False),
            Column("headers", TEXT, nullable=False),
            Column("request_id", INT64, nullable=False),
            Column("location", TEXT, nullable=False),
            Column("time_stamp", TIMESTAMP, nullable=False),
            Column("content_hash", TEXT),
        ),
    ),
    Table(
        "http_redirects",
        (
            Column("id", INT64, primary_key=True, autoincrement=True, sql_only=True),
            Column("incognito", INT32),
            Column("browser_id", UINT32, nullable=False, parquet_nullable=True),
            Column("visit_id", INT64, nullable=False, parquet_nullable=True),
            Column("old_request_url", TEXT),
            Column("old_request_id", TEXT),
            Column("new_request_url", TEXT),
            Column("new_request_id", TEXT),
            Column("extension_session_uuid", TEXT),
            Column("event_ordinal", INT64),
            Column("window_id", INT64),
            Column("tab_id", INT64),
            Column("frame_id", INT64),
            Column("response_status", INT64, nullable=False, parquet_nullable=True),
            Column("response_status_text", TEXT, nullable=False),
            Column("headers", TEXT, nullable=False, parquet_nullable=True),
            Column("time_stamp", TIMESTAMP, nullable=False),
        ),
    ),
    Table(
        "javascript",
        (
            Column("id", INT64, primary_key=True, sql_only=True),
            Column("incognito", INT32),
            Column("browser_id", UINT32, nullable=False, parquet_nullable=True),
            Column("visit_id", INT64, nullable=False, parquet_nullable=True),
            Column("extension_session_uuid", TEXT),
            Column("event_ordinal", INT64),
            Column("page_scoped_event_ordinal", INT64),
            Column("window_id", INT64),
            Column("tab_id", INT64),
            Column("frame_id", INT64),
            Column("script_url", TEXT),
            Column("script_line", TEXT),
            Column("script_col", TEXT),
            Column("func_name", TEXT),
            Column("script_loc_eval", TEXT),
            Column("document_url", TEXT),
            Column(
                "top_level_url",
                TEXT,
                description="Legacy: in a frame of another origin than the top-level page, a record made while leaving can have the next page's URL.",
            ),
            Column("call_stack", TEXT),
            Column("symbol", TEXT),
            Column(
                "receiver",
                TEXT,
                description="Stealth only: interface of the object the member was called, read or set on (`GainNode` for `AudioNode.connect`). `openwpm.utilities.db_utils.legacy_symbol` maps `symbol` and `receiver` to legacy's `symbol`.",
            ),
            Column("operation", TEXT),
            Column(
                "value",
                TEXT,
                description=r"For a `call`, what it returned, only with stealth's `logCallResults`. Lone surrogates are written as `\uXXXX`.",
            ),
            Column("arguments", TEXT),
            Column("time_stamp", TIMESTAMP, nullable=False),
        ),
    ),
    Table(
        "storage_changes",
        (
            Column("id", INT64, primary_key=True, autoincrement=True, sql_only=True),
            Column("browser_id", UINT32, nullable=False, parquet_nullable=True),
            Column("visit_id", INT64, nullable=False, parquet_nullable=True),
            Column("extension_session_uuid", TEXT),
            Column("event_ordinal", INT64),
            Column("window_id", INT64),
            Column("tab_id", INT64),
            Column("frame_id", INT64),
            Column("document_url", TEXT),
            Column("top_level_url", TEXT),
            Column("storage_type", TEXT, nullable=False),
            Column("origin", TEXT),
            Column("partition_key", TEXT),
            Column("operation", TEXT, nullable=False),
            Column("key", TEXT),
            Column("key_full_length", INT64),
            Column("old_value", TEXT),
            Column("old_value_full_length", INT64),
            Column("old_value_hash", TEXT),
            Column("new_value", TEXT),
            Column("new_value_full_length", INT64),
            Column("new_value_hash", TEXT),
            Column("change_cause", TEXT),
            Column("expiry", TIMESTAMP),
            Column("is_http_only", BOOL),
            Column("is_host_only", BOOL),
            Column("is_session", BOOL),
            Column("host", TEXT),
            Column("is_secure", BOOL),
            Column("path", TEXT),
            Column("same_site", TEXT),
            Column("first_party_domain", TEXT),
            Column("store_id", TEXT),
            Column("time_stamp", TIMESTAMP, nullable=False),
        ),
        comment=r"""storage_type: cookie, local, session
operation: set, remove, clear (local, session)
Cookies have no window, document or origin. A cookie removed with change_cause
"overwrite" is described by its replacement, whose value is in new_value.
Lone surrogates in local and session keys and values are written as \uXXXX.
Longer keys and values are cut to 65536 UTF-16 units (65535 where a surrogate
pair would be split). Then, and only then, *_full_length is the length they had.
With storage_value_inline_limit no value is cut. A local or session value over
the limit is NULL here, and *_hash is the SHA-256 it is stored under in the
unstructured storage.""",
    ),
    Table(
        "navigations",
        (
            Column("id", INT64, sql_only=True),
            Column("incognito", INT32),
            Column("browser_id", UINT32, nullable=False, parquet_nullable=True),
            Column("visit_id", INT64, nullable=False, parquet_nullable=True),
            Column("extension_session_uuid", TEXT),
            Column(
                "process_id",
                INT64,
                description="Always NULL: Firefox does not supply it.",
            ),
            Column("window_id", INT64),
            Column("tab_id", INT64),
            Column("tab_opener_tab_id", INT64),
            Column("frame_id", INT64),
            Column("parent_frame_id", INT64),
            Column("window_width", INT64),
            Column("window_height", INT64),
            Column("window_type", TEXT),
            Column("tab_width", INT64),
            Column("tab_height", INT64),
            Column("tab_cookie_store_id", TEXT),
            Column("uuid", TEXT),
            Column("url", TEXT),
            Column("transition_qualifiers", TEXT),
            Column("transition_type", TEXT),
            Column("before_navigate_event_ordinal", INT64),
            Column("before_navigate_time_stamp", TIMESTAMP),
            Column("committed_event_ordinal", INT64),
            Column("committed_time_stamp", TIMESTAMP),
        ),
    ),
    Table(
        "callstacks",
        (
            Column("id", INT64, primary_key=True, autoincrement=True, sql_only=True),
            Column("request_id", INT64, nullable=False),
            Column("browser_id", UINT32, nullable=False),
            Column("visit_id", INT64, nullable=False),
            Column(
                "call_stack",
                TEXT,
                description="JavaScript stack that initiated the request, one frame per line, innermost first: `name@file:line:column;asyncCause`. In name and file, backslashes, control characters, U+2028, U+2029 and lone surrogates are written as `\\uXXXX`, in name also `@`. The content of `data:` URLs is stripped. A stack can be cut without a mark: it has at most 64 frames, none is added once it exceeds 131072 characters, and names and files are cut at 4096.",
            ),
        ),
        parquet_order=("visit_id", "request_id", "browser_id", "call_stack"),
    ),
    Table(
        "incomplete_visits",
        (Column("visit_id", INT64, nullable=False),),
        comment="Logging all interrupted visits",
    ),
    Table(
        "visit_events",
        (
            Column("visit_id", INT64, primary_key=True),
            Column("browser_id", UINT32, nullable=False),
            Column("started_at", TIMESTAMP, description="UTC, ISO 8601"),
            Column("duration_ms", INT64, description="Including restarts and draining"),
            Column(
                "failure_phase",
                TEXT,
                description="NULL if counted good, else `launch`, `command`, `storage` or `task_manager`",
            ),
            Column(
                "failure_detail",
                TEXT,
                description="Command's class name, storage's answer or the exception",
            ),
            Column(
                "confirm_ms",
                INT64,
                description="Time storage took to confirm the visit",
            ),
            Column(
                "drain_ms",
                INT64,
                description="Wait for late records, NULL for confirmed visits",
            ),
            Column(
                "restarts",
                TEXT,
                description="JSON list of `{when, reason, ms, attempts, ok}`",
            ),
            Column(
                "settle_ms", INT64, description="Sum of the waits for pages to settle"
            ),
            Column("still_open", TEXT, description="JSON of what was still open"),
            Column(
                "unfinished_handlers",
                TEXT,
                description="JSON list of extension handlers still running at the end",
            ),
            Column("records", TEXT, description="JSON `{table: received}`"),
            Column("files", INT64, description="Files received"),
            Column("file_bytes", INT64, description="Their size"),
            Column("lost", TEXT, description="JSON list of what was lost"),
            Column(
                "storage_finalize_ms",
                INT64,
                description="Time storage took to write the visit",
            ),
        ),
        comment="One row per visit about how it went",
    ),
    Table(
        "dns_responses",
        (
            Column("id", INT64, primary_key=True, autoincrement=True, sql_only=True),
            Column("request_id", INT64, nullable=False),
            Column("browser_id", UINT32, nullable=False),
            Column("visit_id", INT64, nullable=False),
            Column("hostname", TEXT),
            Column("redirect_url", TEXT),
            Column("addresses", TEXT),
            Column("used_address", TEXT),
            Column("canonical_name", TEXT),
            Column("is_TRR", BOOL),
            Column("error", TEXT),
            Column("time_stamp", TIMESTAMP, nullable=False),
        ),
    ),
)


def to_sql() -> str:
    header = (
        "/* Generated from schema.py by `python -m openwpm.storage.schema`."
        " Do not edit. */\n"
    )
    return "\n".join([header, *(table.sql() for table in TABLES)])


DOCS = Path(__file__).parents[2] / "docs" / "Schema-Documentation.md"


def update_docs(docs: str) -> str:
    """Replace what is between each table's markers"""
    names = {table.name for table in TABLES}
    for name in re.findall(r"<!-- (?:begin|end) (\w+)", docs):
        if name not in names:
            raise ValueError(f"{DOCS.name} has a marker for {name}, which is no table")
    for table in TABLES:
        begin = f"<!-- begin {table.name}: generated from openwpm/storage/schema.py -->"
        end = f"<!-- end {table.name} -->"
        if (
            docs.count(begin) != 1
            or docs.count(end) != 1
            or docs.index(end) < docs.index(begin)
        ):
            raise ValueError(f"{DOCS.name} needs one {begin!r} followed by one {end!r}")
        head, rest = docs.split(begin)
        _, tail = rest.split(end)
        docs = f"{head}{begin}\n\n{table.markdown()}\n{end}{tail}"
    return docs


if __name__ == "__main__":
    Path(__file__).with_name("schema.sql").write_text(to_sql())
    DOCS.write_text(update_docs(DOCS.read_text()))
