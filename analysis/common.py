"""Command line and output shared by the scripts."""

import argparse
from pathlib import Path

import pandas as pd

from openwpm.utilities.db_utils import legacy_symbol


def parser(doc: str | None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=doc, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--jobs", type=int, default=4, help="files to read in parallel (default: 4)"
    )
    return p


def comparing_parser(doc: str | None) -> argparse.ArgumentParser:
    p = parser(doc)
    p.add_argument("a", type=Path, metavar="A")
    p.add_argument("b", type=Path, metavar="B")
    p.add_argument(
        "--as-legacy",
        dest="rename",
        action="store_const",
        const=legacy_symbol,
        help="name the symbols of stealth_js_instrument as js_instrument would, to "
        "compare a crawl of one with a crawl of the other. The JS totals of "
        "analysis.compare still partly compare the lists of hooked functions",
    )
    return p


def interval(estimate: tuple[float, float, float], form: str = "+.3f") -> str:
    mean, low, high = (format(x, form).replace("+nan", "nan") for x in estimate)
    return f"{mean} [{low}, {high}]"


def markdown(table: pd.DataFrame, index: bool = True) -> str:
    """The columns "x", "x low" and "x high" become one, "x [95 %]"."""
    # A symbol can be "[AudioContext|OfflineAudioContext].sampleRate".
    cells = table.map(lambda x: x.replace("|", r"\|") if isinstance(x, str) else x)
    # object: otherwise one float column turns the integers of a row into floats.
    cells = cells.astype(object)
    for low in [c for c in cells if str(c).endswith(" low")]:
        name = low.removesuffix(" low")
        bounds = [name, low, f"{name} high"]
        cells[name] = [interval(row) for row in table[bounds].itertuples(index=False)]
        cells = cells.drop(columns=bounds[1:]).rename(columns={name: f"{name} [95 %]"})
    text: str = cells.to_markdown(index=index, floatfmt=".3f", intfmt=",")
    return text + "\n"
