"""Hashes of the plan and code:  python freeze.py  writes FROZEN.txt;  --check compares."""
import datetime as dt, hashlib, platform, sqlite3, sys
from importlib.metadata import distribution
from common import HERE
FILES = sorted([*(p.name for p in HERE.glob("*.py")), "PLAN.md", "run_all.sh", "margins.json", "surface.json", "schema_v0.39.0.sql",
                "master-src/openwpm/utilities/rebuild_javascript_cookies.py", "master-src/openwpm/utilities/db_utils.py",
                "master-src/openwpm/__init__.py", "master-src/openwpm/utilities/__init__.py", *(str(p.relative_to(HERE)) for p in HERE.glob("utils-a9d9233/openwpm_utils/*.py"))])
now = [f"{hashlib.sha256((HERE / f).read_bytes()).hexdigest()}  {f}" for f in FILES]
# The conda environment is shared: a line that differs stops the run, and CHANGES.txt cannot excuse it.
ENV = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version, **{p: distribution(p).version for p in ("numpy", "pandas", "pyarrow", "tldextract", "tabulate", "plyvel")},
       "suffix-list": hashlib.sha256(distribution("tldextract").locate_file("tldextract/.tld_set_snapshot").read_bytes()).hexdigest()}
now += [f"{v}  env:{k}" for k, v in ENV.items()]
total = hashlib.sha256("\n".join(now).encode()).hexdigest()
if "--check" in sys.argv:
    old = [l for l in (HERE / "FROZEN.txt").read_text().splitlines() if "  " in l]
    bad = sorted({l.split("  ")[1] for l in set(old) ^ set(now)})
    log = (HERE / "CHANGES.txt").read_text() if (HERE / "CHANGES.txt").exists() else ""
    miss = [f for f in bad if not (HERE / f).exists() or hashlib.sha256((HERE / f).read_bytes()).hexdigest() not in log]
    print("frozen code unchanged" if not bad else f"changed since the freeze: {bad}")
    sys.exit(f"not recorded in CHANGES.txt: {miss}" if miss else 0)
t = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
(HERE / "FROZEN.txt").write_text(f"{t}\nall: {total}\n" + "\n".join(now) + "\n"); print(t, total)
