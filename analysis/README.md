# Analysing crawl data

Example scripts for data that OpenWPM recorded. Run them from the repository root in the
`openwpm` conda environment. A crawl is a SQLite file, a Parquet directory, or a directory
with several of either. `--help` explains the output.

Load a crawl after it has ended.

- `quality.py`: which visits failed, were retried or recorded nothing, and which to exclude.
  `python -m analysis.quality datadir/a.sqlite`
- `compare.py`: what two crawls of the same sites recorded differently.
  `python -m analysis.compare datadir/a.sqlite datadir/b.sqlite`
- `noise_floor.py`: which of these differences are larger than chance.
  `python -m analysis.noise_floor datadir/a.sqlite datadir/b.sqlite --floor datadir/a.sqlite datadir/a2.sqlite --floor datadir/b.sqlite datadir/b2.sqlite`
- The functions behind them are in [openwpm-utils](https://github.com/openwpm/openwpm-utils),
  for your own analysis. Its `read_table` leaves out failed visits and keeps one per site.

## Measure the noise floor

Two crawls never record the same, even with the same configuration: pages change between
visits. Without a same-against-same crawl you cannot tell a real difference from chance.

- Crawl both configurations twice (`a`, `a2`, `b`, `b2`) over the same period. If only `a`
  is repeated and `b` varies more, the differences look larger than they are.
- Read every difference between `a` and `b` against those of `a`, `a2` and `b`, `b2`.
- A difference beyond the floor can also mean that one configuration only varies more from
  visit to visit. The shift says whether it records more or less.
- Visit at least 20 sites, below that there are no intervals. Hundreds are better.
- Look at both views. Sites that worked in every crawl hide what a configuration loses by
  failing; counting failures as 0 shows it.
- Earlier work that did this: [Bugzilla 1461822](https://bugzilla.mozilla.org/show_bug.cgi?id=1461822), [Representativeness of Automated Web Crawls](https://doi.org/10.1145/3366423.3380104) (WWW '20).
