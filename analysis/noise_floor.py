"""Tell a real difference between two crawls from chance.

    python -m analysis.noise_floor datadir/a.sqlite datadir/b.sqlite \\
        --floor datadir/a.sqlite datadir/a2.sqlite \\
        --floor datadir/b.sqlite datadir/b2.sqlite

Pages change between two visits, so two crawls differ even if they are configured alike.
The size of that difference is the noise floor, and it has to be measured: crawl both
configurations twice, over the same period and in random order per site, and give --floor
once for each. With a floor for A only, a B that varies more makes the excess too large.

Distance: how far apart two crawls are on a site, whatever the direction. For counts
|log2((y + 1) / (x + 1))|, for outcomes 0 or 1, for symbols 1 - Jaccard index of the
two sets. JS measures cover the (symbol, operation) pairs that every crawl recorded on
some site. "excess" is the distance A-B minus the mean distance of the floors, with a
95 % interval from a bootstrap over sites. If the interval includes 0, this data does
not show a difference beyond chance. An excess above 0 can also mean that one
configuration only varies more from visit to visit. Whether it records more or less is
what the shift says.

Shift: the mean signed difference, second crawl minus first. A shift means something
if it is clearly larger than the shifts of the floors, which should be about 0.

The tables have many intervals, and about one in 20 misses 0 by chance alone. It is
more with few sites, up to one in 7 with 20 and one in 10 with 50, or if only a few
sites differ at all. Below 20 sites there is no interval, only nan.
"""

from pathlib import Path

import pandas as pd
from openwpm_utils import Comparison, Crawl, load

from analysis.common import comparing_parser, markdown


def report(a: Crawl, b: Crawl, floors: list[tuple[Crawl, Crawl]]) -> None:
    if len(floors) == 1:
        print(
            "WARNING: only one floor. If the other configuration varies more, the "
            "excess is too large. Crawl both configurations twice.\n"
        )

    def section(title: str, distance: pd.DataFrame, shift: pd.DataFrame) -> None:
        print(f"## {title}\n\nDistance\n")
        print(markdown(distance))
        print("Shift\n")
        print(markdown(shift))

    everywhere = Comparison(a, b, floors)
    outcomes = everywhere.outcome_changes().columns
    distance, shift = everywhere.noise()
    section(
        f"Outcomes, as shares of {len(everywhere.sites):,} sites visited in every crawl",
        distance.loc[outcomes],
        shift.loc[outcomes],
    )
    # A symbol that only one configuration can record is no news here, and would hide
    # smaller differences. analysis.compare lists those.
    views = {
        "Sites ok in every crawl": everywhere.ok,
        "All sites, failures counted as 0": everywhere.sites,
    }
    for title, view in views.items():
        title = f"{title}: {len(view):,}"
        if view.empty:
            print(f"## {title}\n")
            continue
        distance, shift = Comparison(a, b, floors, view).noise()
        section(title, distance.drop(outcomes), shift.drop(outcomes))


def main() -> None:
    p = comparing_parser(__doc__)
    p.add_argument(
        "--floor",
        nargs=2,
        type=Path,
        action="append",
        required=True,
        metavar=("X", "Y"),
        help="two crawls of the same configuration; can be repeated",
    )
    args = p.parse_args()
    paths = {args.a, args.b, *(path for pair in args.floor for path in pair)}
    crawls = {path: load(path, args.rename, args.jobs) for path in paths}
    print(f"# A = {args.a}, B = {args.b}\n")
    for i, (x, y) in enumerate(args.floor, 1):
        print(f"floor {i} = {x}, {y}\n")
    report(
        crawls[args.a], crawls[args.b], [(crawls[x], crawls[y]) for x, y in args.floor]
    )


if __name__ == "__main__":
    main()
