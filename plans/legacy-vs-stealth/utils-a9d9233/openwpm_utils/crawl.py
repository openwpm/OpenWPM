"""Load a whole crawl: what became of each visit and what it recorded."""

import warnings
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import partial
from multiprocessing import get_context
from pathlib import Path

import numpy as np
import pandas as pd

from openwpm_utils.records import (
    RenameSymbol,
    cookies,
    http_status,
    symbol_calls,
    third_parties,
)
from openwpm_utils.tables import count_rows, find_parts, read, table_columns

OUTCOMES = ["ok", "blocked", "timeout", "neterror", "error", "incomplete"]
TABLES = [
    "http_requests",
    "http_responses",
    "http_redirects",
    "dns_responses",
    "navigations",
    "javascript",
]
# Crawls have the first; those made before it existed have the second.
COOKIE_TABLES = ["storage_changes", "javascript_cookies"]
RECORDED = [
    *TABLES,
    *COOKIE_TABLES,
    "third-party requests",
    "third-party domains",
    "cookies",
    "JS symbols",
]


@dataclass(frozen=True)
class Crawl:
    parts: list[Path]
    """The SQLite files and Parquet directories it consists of."""
    visits: pd.DataFrame
    """One row per visit_id: site_url, outcome, http_status and what was recorded."""
    symbols: pd.DataFrame
    """Calls per visit_id, symbol and operation."""
    outside_visits: pd.Series
    """Rows per table of no visit: visit_id is -1 (between two visits) or unknown."""


def outcomes(
    visit_ids: pd.Index, history: pd.DataFrame, complete: pd.Series
) -> pd.Series:
    """What became of each visit_id, from crawl_history and the complete visit_ids.

    ok          every command succeeded and the visit was finalized
    blocked     the page's Content Security Policy stopped js_instrument
    timeout, neterror, error
                status of the first command that failed; error if it is unknown
    incomplete  no command failed, but the visit was not finalized or is listed in
                incomplete_visits: records may be missing
    """
    failed = history[history.command_status != "ok"].drop_duplicates("visit_id")
    blocked = failed.error.astype("str").str.contains(
        "InstrumentBlockedError|blocked by CSP"
    )
    status = (
        failed.command_status.where(failed.command_status.isin(OUTCOMES), "error")
        .mask(blocked, "blocked")
        .set_axis(failed.visit_id)
    )
    default = np.where(visit_ids.isin(complete), "ok", "incomplete")
    return status.reindex(visit_ids).fillna(pd.Series(default, index=visit_ids))


def _load_part(part: Path, rename_symbol: RenameSymbol | None) -> Crawl | None:
    columns = table_columns(part, "site_visits")
    if not columns:
        return None
    visits = read(part, "site_visits", ["visit_id", "site_url"]).set_index("visit_id")
    history = read(
        part,
        "crawl_history",
        ["visit_id", "command", "command_status", "error", "retry_number", "dtg"],
    )
    # Until v0.11 browser_id was called crawl_id, until v0.13 a command was its class.
    commands = history.command.astype("str")
    if "crawl_id" in columns or commands.str.startswith("<class ").any():
        message = f"{part} is from OpenWPM before v0.14, which is not supported"
        for version in read(part, "task", ["openwpm_version"]).openwpm_version.unique():
            name = version.decode() if isinstance(version, bytes) else version
            message += f". Recorded version: {name}"
        raise ValueError(message)
    # NULL unless the crawl script sets it. Below, NaN means a visit without commands.
    history["retry_number"] = pd.to_numeric(history.retry_number).fillna(0)
    listed = read(part, "incomplete_visits", ["visit_id"]).visit_id
    last_command = history.drop_duplicates("visit_id", keep="last")
    visits = visits.join(last_command.set_index("visit_id")[["retry_number", "dtg"]])
    done = history.visit_id[
        (history.command == "FinalizeCommand") & (history.command_status == "ok")
    ]
    visits["outcome"] = outcomes(visits.index, history, done[~done.isin(listed)])
    visits["only_listed"] = (visits.outcome == "incomplete") & visits.index.isin(done)
    visits["http_status"] = http_status(part)

    third = read(
        part, "http_requests", ["visit_id", "url", "top_level_url"], third_parties
    ).groupby("visit_id")
    symbols = symbol_calls(part, rename_symbol)
    # A Parquet crawl has no directory for a table without records.
    tables = TABLES + [t for t in COOKIE_TABLES if table_columns(part, t)]
    rows = {table: count_rows(part, table) for table in tables}
    counts = {
        **rows,
        "third-party requests": third.size(),
        "third-party domains": third.domain.nunique(),
        "cookies": cookies(part),
        "JS symbols": symbols.groupby("visit_id").size(),
    }
    visits = visits.assign(
        **{name: n.reindex(visits.index, fill_value=0) for name, n in counts.items()}
    )
    outside = {t: n[~n.index.isin(visits.index)].sum() for t, n in rows.items()}
    return Crawl(
        [part],
        visits,
        symbols[symbols.visit_id.isin(visits.index)],
        pd.Series(outside).astype(int),
    )


def load(
    path: str | Path, rename_symbol: RenameSymbol | None = None, jobs: int = 1
) -> Crawl:
    """Load a SQLite file, a Parquet directory, or a directory with several of them.

    Every OpenWPM process writes its own file, and a site can be retried in another
    process than before, so nothing about a site can be decided per file. visit_id
    is a random 53-bit number and safe to use across files; row ids and task_id
    start at 1 in each SQLite file and are not.

    ``jobs`` > 1 reads that many files in parallel. A script then has to call this
    under ``if __name__ == "__main__":``, and ``rename_symbol`` has to be a named
    function of a module.
    """
    parts = find_parts(Path(path))
    load_part = partial(_load_part, rename_symbol=rename_symbol)
    if min(jobs, len(parts)) == 1:
        loaded = [load_part(part) for part in parts]
    else:
        with ProcessPoolExecutor(min(jobs, len(parts)), get_context("spawn")) as pool:
            loaded = list(pool.map(load_part, parts))
    for part, crawl in zip(parts, loaded, strict=True):
        if crawl is None:
            warnings.warn(
                f"{part} has no site_visits table: it is not a crawl, or its process "
                "never started crawling",
                stacklevel=2,
            )
    with_tables = [crawl for crawl in loaded if crawl is not None]
    crawls = [crawl for crawl in with_tables if len(crawl.visits)]
    if not crawls:
        raise ValueError(f"no visits in {path}")
    visits = pd.concat([crawl.visits for crawl in crawls])
    # The column of a file without responses has no numeric type.
    visits["http_status"] = pd.to_numeric(visits.http_status)
    outside = pd.concat([c.outside_visits for c in with_tables], axis=1).sum(axis=1)
    if not set(COOKIE_TABLES) & set(visits):
        # Parquet without any storage record. Missing, it would not be compared.
        visits[COOKIE_TABLES[0]] = 0
        outside[COOKIE_TABLES[0]] = outside.get(COOKIE_TABLES[0], 0)
    recorded = [name for name in RECORDED if name in visits]
    visits[recorded] = visits[recorded].fillna(0).astype(int)
    if visits.index.has_duplicates:
        raise ValueError(f"visits occur twice in {path}: is there a merged copy?")
    # Dates order the attempts at a site only if all of them have one.
    undated = visits.dtg.isna() & visits.retry_number.notna()
    visits["dtg"] = visits.dtg.mask(undated.groupby(visits.site_url).transform("any"))
    repeated = visits[visits.duplicated(["site_url", "retry_number"], keep=False)]
    if (repeated.dtg.isna() & repeated.retry_number.notna()).any():
        warnings.warn(
            f"{path} has sites that were crawled several times, but not all dates: "
            "final_visits cannot tell which visit was the first",
            stacklevel=2,
        )
    return Crawl(
        [part for crawl in crawls for part in crawl.parts],
        visits,
        pd.concat([crawl.symbols for crawl in crawls], ignore_index=True),
        outside.astype(int),
    )


def final_visits(crawl: Crawl) -> pd.DataFrame:
    """One visit per site_url: the first that was ok, else the last attempt.

    Counting every attempt would give the sites that fail more weight.
    """
    # Parquet has no dtg; there, retry_number decides, then visit_id, which is random.
    # A visit killed during its first command has neither: any other attempt says more.
    ordered = crawl.visits.reset_index().sort_values(
        ["dtg", "retry_number", "visit_id"], na_position="first"
    )
    ok = ordered[ordered.outcome == "ok"].drop_duplicates("site_url")
    failed = ordered[~ordered.site_url.isin(ok.site_url)]
    last = failed.drop_duplicates("site_url", keep="last")
    return pd.concat([ok, last]).set_index("site_url").sort_index()


def read_table(crawl: Crawl, table: str, columns: list[str]) -> pd.DataFrame:
    """Rows of any table, with site_url, from the final visits that are ok."""
    names = list(dict.fromkeys(["visit_id", *columns]))
    known = set().union(*(table_columns(part, table) for part in crawl.parts))
    if unknown := [name for name in names if name not in known]:
        raise ValueError(
            f"{table} does not exist or lacks the columns {unknown}. "
            "Parquet crawls do not have the tables without records."
        )
    final = final_visits(crawl).reset_index().set_index("visit_id")
    sites = final.site_url[final.outcome == "ok"]

    def of_these_visits(chunk: pd.DataFrame) -> pd.DataFrame:
        site_url = chunk.visit_id.map(sites)
        return chunk.assign(site_url=site_url).dropna(subset=["site_url"])

    rows = [read(part, table, names, of_these_visits) for part in crawl.parts]
    # As in read: empty parts would change the column types.
    return pd.concat([r for r in rows if len(r)] or rows[:1], ignore_index=True)
