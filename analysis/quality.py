"""Check the quality of a crawl before looking at any result.

    python -m analysis.quality datadir/crawl-data.sqlite

CRAWL is a SQLite file, a Parquet directory, or a directory with several of either.

Exclude from an analysis:
  - visits that are not ok. A failed visit can still have rows, up to the moment
    it failed, and they look like a small page:
      blocked     the page's Content Security Policy stopped js_instrument
      timeout, neterror, error
                  status of the first command that failed
      incomplete  not finalized, or listed in incomplete_visits
  - all but one visit per site. Failed sites are retried, so counting visits
    counts them several times. Used here: the first ok visit, else the last.
  - rows of no visit. Most have visit_id -1: they arrived between two visits.
Look at before trusting them:
  - ok visits without HTTP requests, or without any response to them: recording
    failed, whatever the status says
  - ok visits without JavaScript rows: a page can be like that, many cannot
  - ok visits whose main document has an HTTP status of 400 or more: often a bot
    check or an error page instead of the site
  - visits incomplete only by incomplete_visits: every command succeeded. OpenWPM up
    to v0.39.0 wrongly listed some complete visits there
Excluded sites are not a random sample. Always report how many there are.
"""

from pathlib import Path

from openwpm_utils import load
from openwpm_utils.quality import checks, coverage, outcome_table

from analysis.common import markdown, parser


def main() -> None:
    p = parser(__doc__)
    p.add_argument("crawls", nargs="+", type=Path, metavar="CRAWL")
    args = p.parse_args()
    for path in args.crawls:
        crawl = load(path, jobs=args.jobs)
        print(f"# {path}\n\n## Outcomes\n")
        print(markdown(outcome_table(crawl)))
        print("## Checks\n")
        print(markdown(checks(crawl).to_frame("count")))
        print("## Coverage: one ok visit per site\n")
        print(markdown(coverage(crawl)))


if __name__ == "__main__":
    main()
