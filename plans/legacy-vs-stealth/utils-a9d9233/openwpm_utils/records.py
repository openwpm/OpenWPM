"""What the records of a visit say: parties, cookies, symbols, stacks."""

import re
from collections.abc import Callable
from functools import cache
from pathlib import Path

import pandas as pd
from tldextract import TLDExtract

from openwpm_utils.tables import read

SYMBOL = ["symbol", "operation"]

RenameSymbol = Callable[[str, str | None], str]
"""Gets the symbol and the receiver of a row and returns the symbol to use."""

# The suffix list shipped with tldextract: no download, same result every time.
_SUFFIXES = TLDExtract(
    cache_dir=None, suffix_list_urls=(), include_psl_private_domains=True
)
# The function name is empty for top-level code; the URL can contain an @ as well.
_FRAME = re.compile(
    r"^.*?@([a-z][a-z0-9.+-]*:.*?)(?: line \d+ > .*)?(?::\d+:\d+)?$", re.I
)


@cache
def _domain(host: str) -> str:
    """The registrable domain (eTLD+1), or the host itself if it has none."""
    return _SUFFIXES(host).top_domain_under_public_suffix or host


def third_parties(requests: pd.DataFrame) -> pd.DataFrame:
    """Requests to another registrable domain than that of the top-level page.

    Computed from the URLs because OpenWPM leaves the is_third_party_* columns empty.
    """
    host = r"^\w+://(?:[^/?#@]*@)?(\[[^\]]*\]|[^/:?#]+)"

    def domains(urls: pd.Series) -> pd.Series:
        hosts = urls.astype("str").str.extract(host)[0]
        return hosts.map(_domain, na_action="ignore")

    found = requests[["visit_id"]].assign(domain=domains(requests.url))
    page = domains(requests.top_level_url)
    return found[found.domain.notna() & page.notna() & (found.domain != page)]


def http_status(part: Path) -> pd.Series:
    """Status of the last main document of each visit_id."""
    main = read(
        part,
        "http_requests",
        ["visit_id", "request_id", "resource_type"],
        lambda c: c[c.resource_type == "main_frame"][["visit_id", "request_id"]],
    ).drop_duplicates()
    return (
        read(
            part,
            "http_responses",
            ["visit_id", "request_id", "response_status", "event_ordinal"],
            lambda c: c.merge(main, on=["visit_id", "request_id"]),
        )
        .sort_values("event_ordinal")
        .drop_duplicates("visit_id", keep="last")
        .set_index("visit_id")
        .response_status
    )


def cookies(part: Path) -> pd.Series:
    """Distinct cookies, by host, name and path, that each visit_id touched."""
    key = ["visit_id", "host", "name", "path"]
    new = read(
        part,
        "storage_changes",
        ["visit_id", "storage_type", "host", "key", "path"],
        lambda c: (
            c[c.storage_type == "cookie"]
            .rename(columns={"key": "name"})[key]
            .drop_duplicates()
        ),
    )
    old = read(part, "javascript_cookies", key, lambda c: c.drop_duplicates())
    return pd.concat([new, old]).drop_duplicates().groupby("visit_id").size()


def symbol_calls(part: Path, rename: RenameSymbol | None = None) -> pd.DataFrame:
    """Calls per visit_id, symbol and operation."""
    calls = read(
        part,
        "javascript",
        ["visit_id", *SYMBOL, "receiver"],
        lambda c: c.value_counts(dropna=False).reset_index(name="calls"),
    )
    if rename and len(calls):
        names = calls[["symbol", "receiver"]].drop_duplicates()
        names["renamed"] = [
            rename(symbol, receiver if isinstance(receiver, str) else None)
            if isinstance(symbol, str)
            else symbol
            for symbol, receiver in zip(names.symbol, names.receiver, strict=True)
        ]
        calls = calls.merge(names, on=["symbol", "receiver"])
        calls["symbol"] = calls.renamed
    return calls.groupby(["visit_id", *SYMBOL], dropna=False).calls.sum().reset_index()


def script_urls(call_stack: str | None) -> list[str]:
    """The script URL of each frame in the ``call_stack`` column of javascript.

    Innermost first: ``[0]`` made the call and ``[-1]`` started it.
    """
    frames = (_FRAME.match(line) for line in (call_stack or "").split("\n"))
    return [frame[1] for frame in frames if frame]
