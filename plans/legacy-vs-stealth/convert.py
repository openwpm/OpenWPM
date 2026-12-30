"""Write a v0.39.0 database from a crawl of the current master.

    PYTHONPATH=master-src python convert.py SOURCE.sqlite OUTPUT.sqlite

SOURCE is opened read only and immutable. OUTPUT must not exist.
An interrupted run leaves OUTPUT.partial, which the next one overwrites.

- javascript.symbol: db_utils.legacy_symbol(symbol, receiver); receiver is dropped.
- javascript_cookies: the expressions of openwpm.utilities.rebuild_javascript_cookies.
- window.navigator.sendBeacon calls, which stealth does not record, are derived from the
  POST requests of resource_type 'beacon'. Derived rows have a NEGATIVE id (minus the id in
  http_requests); no recorded row has. Filled: incognito, browser_id, visit_id,
  extension_session_uuid, event_ordinal, window_id, tab_id, frame_id, document_url,
  top_level_url, symbol, operation, value (''), arguments, time_stamp. Of these,
  event_ordinal and time_stamp are the request's, not the call's, and arguments has the
  absolute URL and the body as sent. Lost, NULL: script_url, script_line, script_col,
  func_name, script_loc_eval, call_stack, page_scoped_event_ordinal. Calls that made no
  request (blocked, over the size limit) are lost.
"""
import base64, json, os, sqlite3, sys
from contextlib import closing
from pathlib import Path

from openwpm.utilities.db_utils import legacy_symbol
from openwpm.utilities.rebuild_javascript_cookies import PARQUET_SCHEMA, SOURCE, SQL_EXPRESSIONS

SCHEMA = Path(__file__).with_name("schema_v0.39.0.sql")
BEACON = "window.navigator.sendBeacon"


def beacon_arguments(url, post_body, post_body_raw):
    body = None
    if post_body_raw:
        try:
            body = b"".join(base64.b64decode(p[1]) for p in json.loads(post_body_raw)).decode()
        except (ValueError, TypeError, IndexError):
            body = None
    if body is None:
        body = post_body
    return json.dumps([url] if body is None else [url, body], ensure_ascii=False, separators=(",", ":"))


def derive_beacons(db, schema="src"):
    """Tuples for javascript, one per request: later hops and preflights are not calls."""
    seen, out = set(), []
    for r in db.execute(
        "SELECT id, incognito, browser_id, visit_id, extension_session_uuid, event_ordinal, window_id, tab_id, frame_id, "
        "loading_href, top_level_url, url, post_body, post_body_raw, time_stamp, request_id "
        f"FROM {schema}.http_requests WHERE resource_type='beacon' AND method='POST' ORDER BY event_ordinal, id"
    ):
        if (r[3], r[4], r[15]) in seen:
            continue
        seen.add((r[3], r[4], r[15]))
        out.append((-r[0], *r[1:11], BEACON, "call", "", beacon_arguments(*r[11:14]), r[14]))
    return out


BEACON_COLUMNS = ("id incognito browser_id visit_id extension_session_uuid event_ordinal window_id tab_id frame_id "
                  "document_url top_level_url symbol operation value arguments time_stamp").split()


def convert(source: Path, output: Path) -> dict:
    if output.exists():
        raise FileExistsError(output)
    tmp = output.with_name(output.name + ".partial")
    tmp.write_bytes(b"")
    with closing(sqlite3.connect(tmp, uri=True, isolation_level=None)) as db:
        db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;")
        db.executescript(SCHEMA.read_text())
        db.execute("ATTACH ? AS src", (f"{source.resolve().as_uri()}?mode=ro&immutable=1",))
        columns = lambda s, t: [r[1] for r in db.execute(f"PRAGMA {s}.table_info({t})")]  # noqa: E731
        have = {r[0] for r in db.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}
        tables = [r[0] for r in db.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        cache = {}

        def rename(symbol, receiver):
            k = (symbol, receiver)
            if k not in cache:
                cache[k] = symbol if symbol is None else legacy_symbol(symbol, receiver)
            return cache[k]

        db.create_function("legacy_symbol", 2, rename, deterministic=True)
        db.execute("BEGIN")
        rows = {}
        for t in tables:
            if t not in have:
                if t != "javascript_cookies" or SOURCE not in have:
                    rows[t] = 0
                    continue
                old = [c for c in PARQUET_SCHEMA.names if c != "instance_id"]
                sql = (f"INSERT INTO main.{t} ({', '.join(old)}) SELECT {', '.join(SQL_EXPRESSIONS.get(c, c) for c in old)} "
                       f"FROM src.{SOURCE} WHERE storage_type='cookie' ORDER BY id")
            else:
                src = columns("src", t)
                same = [c for c in columns("main", t) if c in src]
                missing = [c for c in columns("main", t) if c not in src]
                assert not missing, f"{t} lacks {missing}"
                value = lambda c: "legacy_symbol(symbol, receiver)" if (t, c) == ("javascript", "symbol") and "receiver" in src else f'"{c}"'  # noqa: E731,B023
                sql = f"INSERT INTO main.{t} ({', '.join(same)}) SELECT {', '.join(map(value, same))} FROM src.{t}"
            rows[t] = db.execute(sql).rowcount
        # Only where the instrument left it out.
        if "receiver" in columns("src", "javascript") and not db.execute(
            "SELECT 1 FROM main.javascript WHERE symbol=? LIMIT 1", (BEACON,)
        ).fetchone():
            derived = derive_beacons(db)
            db.executemany(f"INSERT INTO main.javascript ({', '.join(BEACON_COLUMNS)}) VALUES ({','.join('?' * len(BEACON_COLUMNS))})", derived)
            rows["derived sendBeacon"] = len(derived)
        db.execute("COMMIT")
    os.replace(tmp, output)
    return rows


if __name__ == "__main__":
    print(convert(Path(sys.argv[1]), Path(sys.argv[2])))
