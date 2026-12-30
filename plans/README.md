# Study plans

Neither plan is registered anywhere.

## webdriver-comparison/

Does hiding `navigator.webdriver` alone change what websites send to a crawler?
The plan and its programs were fixed before the data of its crawl were looked at.
`PLAN.md` says "registered" and "registration" in places; the text is kept
unchanged so that its hash holds. It was not registered.

`lists.sha256` holds the hashes of the site and job lists named in section 10 of
the plan. The lists themselves are not published.

Tests: `OPENWPM_SCHEMA=<repository>/openwpm/storage/schema.sql python -m pytest analysis/`

## legacy-vs-stealth/

Does the newer build record anything less than v0.39.0, and how do the legacy and
stealth recorders differ? This plan was written after the reference and
noise-floor crawls had been read. `CHANGES.txt` lists what changed later,
including changes made after the first results had been read.

This copy was edited in paths and names only. The hashes in `FROZEN.txt` were not
published when they were made, and three files no longer match them:

| file | why |
|---|---|
| `common.py` | name of the data folder |
| `run_all.sh` | path of the Python interpreter |
| `PLAN.md` | one line added after the last hash, see item 18 of `CHANGES.txt` (not edited for publication) |

So `freeze.py --check`, the first step of `run_all.sh`, stops on this copy.
No crawl data, outputs or earlier versions are included, nor the later
exploratory scripts that `CHANGES.txt` refers to.

`master-src/` holds files copied from this repository, `utils-a9d9233/` a copy of
[openwpm-utils](https://github.com/openwpm/openwpm-utils) at commit `a9d9233`
(MPL-2.0).
