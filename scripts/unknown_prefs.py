"""List the default prefs of OpenWPM that a Firefox ships no default for.

That usually means Firefox no longer reads them, so check its source for a
successor or removal. A default can also outlive its reader, which this misses.

Usage: python scripts/unknown_prefs.py FIREFOX_BINARY
"""

import shutil
import sys
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openwpm.config import BrowserParams
from openwpm.deploy_browsers.configure_firefox import (
    OPTIMIZE_PREFS,
    privacy_prefs,
)

# Read with an inline fallback, so Firefox ships no default for them. Nothing
# warns if their reader goes.
READ_WITHOUT_DEFAULT = {
    "app.update.disabledForTesting",
    "browser.pagethumbnails.capturing_disabled",
    "browser.safebrowsing.update.enabled",
    "browser.search.region",
}


def without_default(binary: str, names: list[str]) -> list[str]:
    options = Options()
    options.binary_location = binary
    options.add_argument("-headless")
    # Marionette would give some of the prefs we check a default of its own
    options.set_preference("remote.prefs.recommended", False)
    service = Service(
        executable_path=shutil.which("geckodriver"),
        service_args=["--allow-system-access"],
    )
    with webdriver.Firefox(options=options, service=service) as driver:
        with driver.context(driver.CONTEXT_CHROME):
            unknown: list[str] = driver.execute_script(
                "return arguments[0].filter("
                "name => !Services.prefs.prefHasDefaultValue(name));",
                names,
            )
    return unknown


def main() -> None:
    names = [*privacy_prefs(BrowserParams(donottrack=True)), *OPTIMIZE_PREFS]
    unknown = [
        name
        for name in without_default(sys.argv[1], names)
        if name not in READ_WITHOUT_DEFAULT
    ]
    if not unknown:
        print("Firefox has no unknown default prefs.")
        return
    print(
        "WARNING: Firefox has no default on this platform for these prefs:",
        file=sys.stderr,
    )
    for name in unknown:
        print(f"  {name}", file=sys.stderr)


if __name__ == "__main__":
    main()
