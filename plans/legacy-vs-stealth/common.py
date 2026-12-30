import os, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "crawl" / "data"
# Not to be read before the coordinator says that they are verified.
EMBARGO = {"RN-10k", "RM-10k", "SN-10k", "NN-1k", "ST-1k"}


def guard(run):
    if run in EMBARGO and run not in os.environ.get("VERIFIED_RUNS", "").split(","):
        sys.exit(f"{run} is embargoed: set VERIFIED_RUNS={run} once told that it is verified")
