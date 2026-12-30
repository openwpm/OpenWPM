#!/usr/bin/env bash
# The frozen analysis.   VERIFIED_RUNS="RN-10k SN-10k NN-1k" ./run_all.sh first|final|migrated
# first: RN-10k alone.  final: with SN-10k and NN-1k.  migrated: RM-10k alone.  Stops at the first error.
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/master-src"
P=${PYTHON:-python}
$P freeze.py --check
convert() { $P convert_run.py "$1" "$2"; $P extract.py "$1-$2"; }
RELEASE="RR-1k-A RR-1k-B RL-10k-A RN-10k-A"
[[ $1 == first || $1 == final || $1 == migrated ]]
if [[ $1 == migrated ]]; then
    export MIGRATED=1
    $P arms.py RR-1k-A=release RR-1k-B=release RL-10k-A=release RM-10k-A=release RM-10k-B=migrated
    $P extract.py RM-10k-A; convert RM-10k B
    $P compare.py RM-10k-A RM-10k-B --ref RL-10k-A --floor RR-1k-A RR-1k-B --out RM
    $P compare.py RM-10k-A RM-10k-B --ref RL-10k-A --only loss --answered --out RM-answered
    $P compare.py RL-10k-A RM-10k-A --only loss --out RL-RM-drift
    $P outcomes.py RM-10k-A RM-10k-B --out RM
    $P internal.py RM-10k-A RM-10k-B RL-10k-A RL-10k-B --out RM-internal
    $P stable.py --present RR-1k-A RR-1k-B RL-10k-A RM-10k-A --absent RM-10k-B --out RM-lost
    $P stable.py --present RR-1k-A RR-1k-B RL-10k-A RM-10k-A --absent RL-10k-B LL-1k-A LL-1k-B --out RM-control-legacy
    $P stable.py --present RR-1k-A RR-1k-B RL-10k-A --absent RM-10k-A --out RM-control-time
    $P coverage.py --old RL-10k-A RM-10k-A --new RM-10k-B --out RM-coverage
    $P overwritten.py RM-10k-A RM-10k-B RL-10k-B --out RM-overwritten
    $P unsupported.py RM-10k-A RM-10k-B
    exit
fi
if [[ $1 == first ]]; then
    $P arms.py RR-1k-A=release RR-1k-B=release RL-10k-A=release RN-10k-A=release RN-10k-B=next
    $P extract.py RN-10k-A; convert RN-10k B
    NEW="RN-10k-B"
    $P compare.py RN-10k-A RN-10k-B --ref RL-10k-A --floor RR-1k-A RR-1k-B --out RN
    $P compare.py RN-10k-A RN-10k-B --ref RL-10k-A --only loss --answered --out RN-answered
    $P compare.py RL-10k-A RN-10k-A --only loss --out RL-RN-drift
    $P outcomes.py RN-10k-A RN-10k-B --out RN
    $P internal.py RN-10k-A RN-10k-B RL-10k-A RL-10k-B --out RN-internal
else
    $P arms.py SN-10k-B=next NN-1k-A=next NN-1k-B=next
    convert SN-10k B; convert NN-1k A; convert NN-1k B
    NEW="RN-10k-B SN-10k-B NN-1k-A NN-1k-B"
    $P compare.py RN-10k-A RN-10k-B --ref RL-10k-A --floor RR-1k-A RR-1k-B NN-1k-A NN-1k-B --out RN-final
    $P compare.py RN-10k-B RN-10k-A --ref SN-10k-B --only loss --out NR-reverse
    $P compare.py NN-1k-A NN-1k-B --ref RL-10k-A --out NN
    $P compare.py RR-1k-A NN-1k-A --ref RL-10k-A --floor RR-1k-A RR-1k-B NN-1k-A NN-1k-B --out RR-NN
    $P compare.py RL-10k-A SN-10k-B --out RL-SN --only loss
    $P outcomes.py RR-1k-A NN-1k-A --out RR-NN
    $P internal.py RN-10k-A RN-10k-B SN-10k-B NN-1k-A NN-1k-B --out all-internal
fi
$P stable.py --present $RELEASE --absent $NEW --out "$1-lost"
$P stable.py --present $NEW --absent $RELEASE --out "$1-gained"
# Change over time alone: a release crawl held out, and the earlier legacy build in N's place.
$P stable.py --present RR-1k-A RR-1k-B RL-10k-A --absent RN-10k-A --out "$1-control-time"
$P stable.py --present $RELEASE --absent RL-10k-B LL-1k-A LL-1k-B --out "$1-control-legacy"
$P stable.py --present $RELEASE --absent SS-1k-A SS-1k-B SL-10k-A --out "$1-control-stealth"
$P coverage.py --old RL-10k-A RN-10k-A --new RN-10k-B $([[ $1 == final ]] && echo SN-10k-B) --out "$1-coverage"
$P overwritten.py RN-10k-A RN-10k-B RL-10k-B --out "$1-overwritten"
$P unsupported.py RN-10k-A RN-10k-B
