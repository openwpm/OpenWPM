"""Error rates and power of the frozen decision, by simulation of part A.

    OMP_NUM_THREADS=1 python -I simulate.py [--reps 300] [--rows 0:5]

Responses: per visit noise is mostly small with rare large jumps (difference of
two visits: SD about 0.22, as between equal visits in earlier crawls); the hidden
effect varies between sites (SD about 0.27). Hosts: 10 fixed and 30 optional ones
per site. Every result goes through the functions of analyze.py.
"""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import analyze as A

DRAWS = 1000


@dataclass
class Scenario:
    name: str
    sites: int = 1500
    control: int = 400
    rounds: int = 2
    effect: float = 0.0  # log2 shift of hidden visits, all sites
    hosts: float = 0.0  # share of sites where hidden visits contact 3 hosts more
    refuse: float = 0.0  # share of sites that refuse visible visits
    how: str = "403"  # "403", "reset", "reset half"
    spoil: bool = False  # on refusing sites a hidden visit next to a visible one is refused too
    clusters: float = 0.0  # SD of a shared shock per vendor (30, 5 % of sites each) and round
    spread: float = 1.0


def noise(rng, shape, scale):
    jump = rng.random(shape) < 0.03
    return np.where(jump, rng.normal(0, 0.85 * scale, shape), rng.normal(0, 0.05 * scale, shape))


def site_properties(rng, c):
    n = c.sites
    hetero = np.where(rng.random(n) < 0.1, rng.normal(0, 0.85 * c.spread, n), 0.0)
    shock = np.zeros((n, c.rounds))
    for _ in range(30 if c.clusters else 0):
        shock[rng.random(n) < 0.05] += rng.normal(0, c.clusters, c.rounds)
    return {
        "base": rng.normal(5, 1, n),
        "shift": (c.effect + hetero)[:, None] + shock,
        "refuses": rng.random(n) < c.refuse,
        "extra": rng.random(n) < c.hosts,
    }


def group(rng, c, p, hidden, spoiled=False):
    """One group per site and round. hidden: which of the four members hide.
    Returns log2 responses, host sets, and which visits were failed."""
    n, r = c.sites, c.rounds
    hidden = np.array(hidden)
    y = p["base"][:, None, None] + noise(rng, (n, r, 4), c.spread) + rng.normal(0, 0.1, (n, r, 1))
    y = y + p["shift"][:, :, None] * hidden
    sets = np.zeros((n, r, 4, 43), bool)
    sets[..., :10] = True
    sets[..., 10:40] = rng.random((n, r, 4, 30)) < 0.9
    sets[..., 40:] = (p["extra"][:, None, None] & hidden[None, None, :])[..., None]
    refused = p["refuses"][:, None, None] & np.broadcast_to(~hidden, (n, r, 4))
    if spoiled:
        refused = np.broadcast_to(p["refuses"][:, None, None], (n, r, 4)).copy()
    if c.how == "reset half":
        chance = rng.random((n, r, 1)) < 0.5 if spoiled else rng.random((n, r, 4)) < 0.5
        refused = refused & chance
    y = np.where(refused, np.log2(3) if c.how == "403" else 0.0, y)
    sets[refused] = False
    sets[..., 0] = True
    failed = refused & (c.how != "403")
    return y, sets, failed, refused.astype(float)


def excess_of(sets):
    """analyze.split_excess, for all groups at once"""
    x = sets.astype(np.float32)
    both = x @ np.swapaxes(x, -1, -2)
    size = x.sum(axis=-1)
    union = size[..., :, None] + size[..., None, :] - both
    dist = 1 - both / np.maximum(union, 1)
    total = sum(dist[..., i, j] for i in range(4) for j in range(i + 1, 4))
    out = []
    for first, second in A.SPLITS:
        within = dist[(..., *first)] + dist[(..., *second)]
        out.append((total - within) / 4 - within / 2)
    return np.stack(out, axis=-1).astype(float)


def once(rng, c):
    p = site_properties(rng, c)
    y, sets, failed, refused = group(rng, c, p, [True, True, False, False], c.spoil)
    excess = excess_of(sets)
    controls, control_refused = [], []
    for hide in (True, False):
        cy, _, _, cr = group(rng, c, p, [hide] * 4)
        cy[c.control :] = np.nan
        cr = cr.copy()
        cr[c.control :] = np.nan
        controls.append(cy)
        control_refused.append(cr)

    a, b = A.primaries(y, excess, DRAWS)
    without = np.where(failed.any(axis=2)[:, :, None], np.nan, y)
    b_without = A.test(A.difference(without), DRAWS)
    b_unclipped = A.test(A.difference(y, None), DRAWS)
    disturbed = A.interference(y, *controls, DRAWS, [refused, *control_refused])["status"]
    v = A.verdicts(a, b, b_without, b_unclipped, False, disturbed)
    return [
        a["p_holm"] < A.ALPHA,
        b["p_holm"] < A.ALPHA,
        v["responses"].startswith("mean count equivalent") or v["responses"] == "different, below the margin",
        v["overall"].startswith("no change found"),
        disturbed == "shown",
    ]


M = A.MARGIN
SCENARIOS = [
    Scenario("no effect"),
    Scenario("vendors react in random directions, mean 0 over vendors", clusters=0.05),
    Scenario("shift at margin", effect=M),
    Scenario("shift at half margin", effect=M / 2),
    Scenario("shift 1 %", effect=float(np.log2(1.01))),
    Scenario("no effect, spread x1.5", spread=1.5),
    Scenario("no effect, 300 control sites", control=300),
    Scenario("shift at margin, spread x1.5", effect=M, spread=1.5),
    Scenario("3 extra hosts on 2 % of sites", hosts=0.02),
    Scenario("3 extra hosts on 10 % of sites", hosts=0.10),
    Scenario("3 % refuse visible, 403", refuse=0.03),
    Scenario("3 % refuse visible, reset", refuse=0.03, how="reset"),
    Scenario("3 % reset visible half the time", refuse=0.03, how="reset half"),
    Scenario("3 % reset, spoils the address", refuse=0.03, how="reset", spoil=True),
    Scenario("10 % reset, spoils the address", refuse=0.10, how="reset", spoil=True),
    Scenario("1 % reset, spoils the address", refuse=0.01, how="reset", spoil=True),
    Scenario("no effect, 1 round (minimum tier)", rounds=1),
    Scenario("shift at margin, 1 round", rounds=1, effect=M),
    Scenario("no effect, 750 sites", sites=750),
    Scenario("shift at margin, 750 sites", sites=750, effect=M),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--reps", type=int, default=300)
    parser.add_argument("--rows", default=":", help="slice of the scenarios, to run in parts")
    args = parser.parse_args()
    part = slice(*(int(x) if x else None for x in args.rows.split(":")))
    for i, c in list(enumerate(SCENARIOS))[part]:
        rng = np.random.default_rng([1, i])
        share = np.mean([once(rng, c) for _ in range(args.reps)], axis=0)
        print(f"| {c.name} | " + " | ".join(f"{x:.2f}" for x in share) + " |", flush=True)


if __name__ == "__main__":
    main()
