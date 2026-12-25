"""Rebuild the ``javascript_cookies`` table from ``storage_changes``.

python -m openwpm.utilities.rebuild_javascript_cookies crawl-data.sqlite
python -m openwpm.utilities.rebuild_javascript_cookies path/to/parquet/tables
"""

import argparse
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import List, Optional

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq

SOURCE = "storage_changes"
TARGET = "javascript_cookies"

RECORD_TYPES = {
    "set": "added-or-changed",
    "remove": "deleted",
    "snapshot": "manual-export",
}

SQL_TABLE = f"""CREATE TABLE {TARGET}(
    id INTEGER PRIMARY KEY ASC,
    browser_id INTEGER NOT NULL,
    visit_id INTEGER NOT NULL,
    extension_session_uuid TEXT,
    event_ordinal INTEGER,
    record_type TEXT,
    change_cause TEXT,
    expiry DATETIME,
    is_http_only INTEGER,
    is_host_only INTEGER,
    is_session INTEGER,
    host TEXT,
    is_secure INTEGER,
    name TEXT,
    path TEXT,
    value TEXT,
    same_site TEXT,
    first_party_domain TEXT,
    store_id STRING,
    time_stamp DATETIME
)"""

PARQUET_SCHEMA = pa.schema(
    [
        pa.field("browser_id", pa.uint32()),
        pa.field("visit_id", pa.int64()),
        pa.field("instance_id", pa.uint32(), nullable=False),
        pa.field("extension_session_uuid", pa.string()),
        pa.field("event_ordinal", pa.int64()),
        pa.field("record_type", pa.string()),
        pa.field("change_cause", pa.string()),
        pa.field("expiry", pa.string()),
        pa.field("is_http_only", pa.bool_()),
        pa.field("is_host_only", pa.bool_()),
        pa.field("is_session", pa.bool_()),
        pa.field("host", pa.string()),
        pa.field("is_secure", pa.bool_()),
        pa.field("name", pa.string()),
        pa.field("path", pa.string()),
        pa.field("value", pa.string()),
        pa.field("same_site", pa.string()),
        pa.field("first_party_domain", pa.string()),
        pa.field("store_id", pa.string()),
        pa.field("time_stamp", pa.string()),
    ]
)

# Columns that storage_changes holds in another form; exactly one of old_value
# and new_value is set for a cookie.
SQL_EXPRESSIONS = {
    "record_type": "CASE operation "
    + " ".join(f"WHEN '{new}' THEN '{old}'" for new, old in RECORD_TYPES.items())
    + " END",
    "name": "key",
    "value": "COALESCE(new_value, old_value)",
}


class RebuildError(Exception):
    pass


def rebuild_sqlite(
    source: Path, output: Optional[Path] = None, overwrite: bool = False
) -> int:
    """Returns the number of rows written to ``output``, or to ``source``."""
    if not source.is_file():
        raise RebuildError(f"{source} does not exist")
    target = output or source
    in_place = target.resolve() == source.resolve()
    if target.is_dir():
        raise RebuildError(f"{target} is a directory, not a SQLite database")
    is_new = not target.exists()
    try:
        return _rebuild_sqlite(source, target, in_place, overwrite)
    except BaseException:
        if is_new:
            target.unlink(missing_ok=True)
        raise


def _rebuild_sqlite(source: Path, target: Path, in_place: bool, overwrite: bool) -> int:
    # Attached to itself, the database would block its own commit.
    source_schema = "main" if in_place else "source"
    columns = [name for name in PARQUET_SCHEMA.names if name != "instance_id"]
    expressions = [SQL_EXPRESSIONS.get(name, name) for name in columns]
    # isolation_level=None: the transaction below has to include the DDL
    with closing(
        sqlite3.connect(target.absolute().as_uri(), uri=True, isolation_level=None)
    ) as con:
        if not in_place:
            con.execute(
                "ATTACH ? AS source", (source.absolute().as_uri() + "?mode=ro",)
            )
        tables = "SELECT 1 FROM {}.sqlite_master WHERE type = 'table' AND name = ?"
        if not con.execute(tables.format(source_schema), (SOURCE,)).fetchone():
            raise RebuildError(f"{source} has no {SOURCE} table")
        con.execute("BEGIN IMMEDIATE")
        try:
            if con.execute(tables.format("main"), (TARGET,)).fetchone():
                if not overwrite:
                    raise RebuildError(f"{target} already has a {TARGET} table")
                con.execute(f"DROP TABLE main.{TARGET}")
            con.execute(SQL_TABLE)
            rows = con.execute(
                f"INSERT INTO main.{TARGET} ({', '.join(columns)}) "
                f"SELECT {', '.join(expressions)} FROM {source_schema}.{SOURCE} "
                "WHERE storage_type = 'cookie' ORDER BY id"
            ).rowcount
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return rows


def _to_javascript_cookies(batch: pa.RecordBatch) -> pa.RecordBatch:
    operation = batch.column("operation")
    renamed = {
        "record_type": pc.case_when(
            pc.make_struct(*(pc.equal(operation, new) for new in RECORD_TYPES)),
            *RECORD_TYPES.values(),
        ),
        "name": batch.column("key"),
        "value": pc.coalesce(batch.column("new_value"), batch.column("old_value")),
    }
    return pa.RecordBatch.from_arrays(
        [
            renamed[name] if name in renamed else batch.column(name)
            for name in PARQUET_SCHEMA.names
        ],
        schema=PARQUET_SCHEMA,
    )


def rebuild_parquet(
    source: Path, output: Optional[Path] = None, overwrite: bool = False
) -> int:
    """``source`` and ``output`` are directories with one dataset per table.

    Returns the number of rows written.
    """
    if not (source / SOURCE).is_dir():
        raise RebuildError(f"{source} has no {SOURCE} dataset")
    root = output or source
    if root.exists() and not root.is_dir():
        raise RebuildError(
            f"{root} is a file; for Parquet the output has to be a directory"
        )
    target = root / TARGET
    if target.exists() and not overwrite:
        raise RebuildError(f"{target} already exists")
    root.mkdir(parents=True, exist_ok=True)
    rows = 0
    # Moved into place only when complete
    with tempfile.TemporaryDirectory(dir=root, prefix=f".{TARGET}-") as tmp:
        new = Path(tmp) / TARGET
        new.mkdir()
        batches = ds.dataset(source / SOURCE, format="parquet").to_batches(
            filter=pc.field("storage_type") == "cookie",
            # The defaults hold most of a dataset with large values in memory
            batch_size=1024,
            batch_readahead=0,
            fragment_readahead=0,
        )
        with pq.ParquetWriter(new / "0.parquet", PARQUET_SCHEMA) as writer:
            for batch in batches:
                if batch.num_rows:
                    writer.write_batch(_to_javascript_cookies(batch))
                    rows += batch.num_rows
        if target.exists():
            shutil.move(target, Path(tmp) / "old")
        shutil.move(new, target)
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m openwpm.utilities.rebuild_javascript_cookies",
        description=(
            f"Rebuild the {TARGET} table of earlier OpenWPM versions from "
            f"{SOURCE}, which is only read. All columns match what those versions "
            "recorded, except that `id` is numbered anew."
        ),
    )
    parser.add_argument(
        "source",
        type=Path,
        help=(
            "a crawl's SQLite database, or the directory that holds its Parquet "
            f"datasets ({SOURCE}/ and the other tables)"
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help=(
            "write to this SQLite database, or Parquet directory, instead of "
            "adding the table to SOURCE"
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            f"replace an existing {TARGET} table. In a database that an earlier "
            "OpenWPM version also wrote to, this deletes the cookies it recorded; "
            "use --output there"
        ),
    )
    args = parser.parse_args(argv)
    rebuild = rebuild_parquet if args.source.is_dir() else rebuild_sqlite
    try:
        rows = rebuild(args.source, args.output, args.overwrite)
    except (RebuildError, OSError, sqlite3.Error, pa.ArrowException) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"wrote {rows} rows to {TARGET} in {args.output or args.source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
