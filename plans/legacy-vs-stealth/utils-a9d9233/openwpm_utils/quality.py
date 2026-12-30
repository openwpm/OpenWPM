"""Which visits failed, were retried or recorded nothing."""

import pandas as pd

from openwpm_utils.crawl import COOKIE_TABLES, OUTCOMES, TABLES, Crawl, final_visits


def outcome_table(crawl: Crawl) -> pd.DataFrame:
    """Visits and sites per outcome."""
    counts = {
        "visits": crawl.visits.outcome.value_counts(),
        "sites": final_visits(crawl).outcome.value_counts(),
    }
    table = pd.DataFrame(counts).reindex(OUTCOMES).fillna(0).astype(int)
    return table.assign(**{"share of sites": table.sites / table.sites.sum()})


def checks(crawl: Crawl) -> pd.Series:
    """Counts of sites and visits to look at before trusting them."""
    visits, final = crawl.visits, final_visits(crawl)
    ok = final[final.outcome == "ok"]
    ok_visits = visits[visits.outcome == "ok"]
    attempts = visits.groupby("site_url").size()
    failed_once = visits.site_url[visits.outcome != "ok"]
    return pd.Series(
        {
            "sites visited more than once": (attempts > 1).sum(),
            "sites ok more than once": (ok_visits.site_url.value_counts() > 1).sum(),
            "sites ok, but not at every attempt": ok.index.isin(failed_once).sum(),
            "sites ok without HTTP requests": (ok.http_requests == 0).sum(),
            "sites ok with requests but no responses": (
                (ok.http_requests > 0) & (ok.http_responses == 0)
            ).sum(),
            "sites ok without JavaScript rows": (ok.javascript == 0).sum(),
            "sites ok with HTTP status >= 400": (ok.http_status >= 400).sum(),
            "visits incomplete only by incomplete_visits": visits.only_listed.sum(),
        }
    )


def coverage(crawl: Crawl) -> pd.DataFrame:
    """Per table, what the ok sites recorded and what belongs to no visit."""
    final = final_visits(crawl)
    ok = final.loc[
        final.outcome == "ok", [t for t in TABLES + COOKIE_TABLES if t in final]
    ]
    return pd.DataFrame(
        {
            "rows": ok.sum(),
            "sites with rows": (ok > 0).sum(),
            "share of ok sites": (ok > 0).mean(),
            "median rows per site": ok.median(),
            "rows of no visit": crawl.outside_visits,
        }
    ).loc[ok.columns]
