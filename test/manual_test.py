import atexit
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from queue import SimpleQueue

import click
import IPython
from selenium.webdriver import Firefox
from selenium.webdriver.support.ui import WebDriverWait

from openwpm import js_instrumentation as jsi
from openwpm.config import (
    BrowserParamsInternal,
    ManagerParamsInternal,
    validate_browser_params,
)
from openwpm.deploy_browsers.deploy_firefox import deploy_firefox
from openwpm.types import BrowserId
from openwpm.utilities.platform_utils import get_firefox_binary_path

from .conftest import EXTENSION_DIR, xpi
from .utilities import start_server

# import commonly used modules and utilities so they can be easily accessed
# in the interactive session
from openwpm.commands.utils import webdriver_utils as wd_util  # noqa: F401 isort:skip
import domain_utils as du  # noqa: F401 isort:skip
from selenium.common.exceptions import *  # noqa: F403 isort:skip
from selenium.webdriver.common.keys import Keys  # noqa: F401 isort:skip

EXTENSION_ID = "openwpm@mozilla.org"


def get_browser_params(
    load_browser_params: bool, browser_params_file: str | None
) -> BrowserParamsInternal:
    if browser_params_file is not None:
        params = BrowserParamsInternal.from_json(Path(browser_params_file).read_text())
    elif load_browser_params:
        params = BrowserParamsInternal()
    else:
        params = BrowserParamsInternal(
            http_instrument=True, js_instrument=True, navigation_instrument=True
        )
    validate_browser_params(params)
    # Without socket addresses, the extension writes the records of browser 0
    # to the browser console.
    params.browser_id = BrowserId(0)
    params.cleaned_js_instrument_settings = jsi.clean_js_instrumentation_settings(
        params.js_instrument_settings
    )
    if (
        params.stealth_js_instrument
        and params.stealth_js_instrument_settings is not None
    ):
        params.cleaned_stealth_js_instrument_settings = (
            jsi.clean_stealth_js_instrumentation_settings(
                params.stealth_js_instrument_settings
            )
        )
    return params


def start_webdriver(
    with_extension: bool = True,
    load_browser_params: bool = True,
    browser_params_file: str | None = None,
) -> Firefox:
    """Open a webdriver instance and a server for the test pages

    This is meant to be imported and run manually from a python or
    ipython shell. A webdriver instance is returned and both the webdriver
    and server will automatically clean up when the shell is exited.

    Parameters
    ----------
    with_extension : boolean
        Set to True to also load OpenWPM extension instrumentation
    load_browser_params : boolean
        Set to True to load the default params from
        openwpm/config.py::BrowserParams instead of also enabling the
        HTTP, JavaScript and navigation instruments
    browser_params_file : string
        Specify the browser_params.json to load instead.

    Returns
    -------
    webdriver
        A selenium webdriver instance.
    """
    if with_extension:
        xpi()
    server, thread, urls = start_server()
    driver, profile_path, display = deploy_firefox(
        SimpleQueue(),
        get_browser_params(load_browser_params, browser_params_file),
        ManagerParamsInternal(testing=True),
        crash_recovery=False,
    )

    def cleanup() -> None:
        print("Cleanup before shutdown...")
        driver.quit()
        if display is not None:
            display.stop()
        print("...webdriver closed")
        shutil.rmtree(profile_path, ignore_errors=True)
        print("...browser profile removed")
        server.shutdown()
        thread.join()
        print("...server shutdown")

    atexit.register(cleanup)

    started = profile_path / "OPENWPM_STARTUP_SUCCESS.txt"
    WebDriverWait(driver, 30).until(
        lambda _: started.exists(), "The extension did not start"
    )
    if not with_extension:
        driver.uninstall_addon(EXTENSION_ID)
    driver.get(urls.base)
    return driver


def start_webext() -> None:
    server, thread, urls = start_server()
    command = ["npm", "start", "--"]
    command += ["--start-url", urls.base, "--firefox", get_firefox_binary_path()]
    # On Ctrl+C, web-ext can leave part of its profile: it stops deleting, without
    # an error, if Firefox removes the profile's lock file at the same time.
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir,
        subprocess.Popen(
            command, cwd=EXTENSION_DIR, env=os.environ | {"TMPDIR": tmpdir}
        ) as web_ext,
    ):
        try:
            exit_code = web_ext.wait()
        except KeyboardInterrupt:
            print("Keyboard Interrupt detected, shutting down...")
            web_ext.wait()  # Ctrl+C reached it too, and it closes the browser
            exit_code = 0
    print("\nClosing server thread...")
    server.shutdown()
    thread.join()
    sys.exit(exit_code)


@click.command()
@click.option(
    "--selenium",
    help="""
    Run a selenium webdriver instance, and drop into an IPython shell""",
    is_flag=True,
    default=False,
)
@click.option(
    "--no-extension",
    help="""
    Remove the openwpm webextension before the first page is loaded.
    It must have been built.
    Only applies if --selenium is being used.""",
    is_flag=True,
    default=False,
)
@click.option(
    "--browser-params",
    help="""
    Load the default params from openwpm/config.py::BrowserParams
    instead of also enabling the HTTP, JavaScript and navigation
    instruments. Only applies if --selenium is being used.""",
    is_flag=True,
    default=False,
)
@click.option(
    "--browser-params-file",
    help="""
    Load this browser_params.json instead. Pass an absolute path or a
    path relative to the test directory.""",
)
def main(
    selenium: bool,
    no_extension: bool,
    browser_params: bool,
    browser_params_file: str | None,
) -> None:
    if selenium:
        logging.basicConfig(level=logging.INFO)
        driver = start_webdriver(  # noqa: F841
            with_extension=not no_extension,
            load_browser_params=browser_params,
            browser_params_file=browser_params_file,
        )
        print(
            "\nDropping into ipython shell....\n"
            "  * Interact with the webdriver instance using `driver`\n"
            "  * The webdriver and server will close automatically\n"
            "  * Use `exit` to quit the ipython shell\n"
            "  * Ctrl+C while a command runs also ends the browser\n"
        )
        logger = logging.getLogger("openwpm")  # noqa: F841
        IPython.embed()
    else:
        start_webext()


if __name__ == "__main__":
    main()
