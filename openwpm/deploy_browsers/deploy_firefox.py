import json
import logging
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from easyprocess import EasyProcessError
from multiprocess import Queue
from pyvirtualdisplay import Display
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from ..commands.profile_commands import copy_profile, load_profile
from ..config import BrowserParamsInternal, ConfigEncoder, ManagerParamsInternal
from ..errors import ConfigError
from ..utilities.platform_utils import get_firefox_binary_path
from . import configure_firefox
from .selenium_firefox import FirefoxLogInterceptor

DEFAULT_SCREEN_RES = (1366, 768)
logger = logging.getLogger("openwpm")


EXTENSION_PATH = Path(__file__).parents[2] / "Extension" / "openwpm.xpi"


def check_extension(callstack_instrument: bool) -> None:
    """Raises if the extension predates ``storage_instrument``, or the working
    ``callstack_instrument`` if that is used.

    It would record no cookies or call stacks, without an error.
    """
    with zipfile.ZipFile(EXTENSION_PATH) as xpi:
        manifest = json.loads(xpi.read("manifest.json"))
        files = xpi.namelist()
    missing = None
    if "storageInstrument" not in manifest.get("experiment_apis", {}):
        missing = "cookies"
    elif (
        callstack_instrument
        and "privileged/stackDump/OpenWPMStackDumpChild.jsm" in files
    ):
        missing = "call stacks"
    if missing:
        raise ConfigError(
            f"{EXTENSION_PATH} was built from an older version of OpenWPM and would "
            f"record no {missing}. Rebuild it with scripts/build-extension.sh."
        )


def deploy_firefox(
    status_queue: Queue,
    browser_params: BrowserParamsInternal,
    manager_params: ManagerParamsInternal,
    crash_recovery: bool,
) -> Tuple[webdriver.Firefox, Path, Optional[Display]]:
    """
    launches a firefox instance with parameters set by the input dictionary
    """
    firefox_binary_path = get_firefox_binary_path()

    browser_profile_path = Path(
        tempfile.mkdtemp(prefix="firefox_profile_", dir=browser_params.tmp_profile_dir)
    )
    status_queue.put(("STATUS", "Profile Created", browser_profile_path))

    # Use Options instead of FirefoxProfile to set preferences since the
    # Options method has no "frozen"/restricted options.
    # https://github.com/SeleniumHQ/selenium/issues/2106#issuecomment-320238039
    fo = Options()
    # Set a custom profile that is used in-place and is not deleted by geckodriver.
    # https://firefox-source-docs.mozilla.org/testing/geckodriver/CrashReports.html
    # Using FirefoxProfile breaks stateful crawling:
    # https://github.com/openwpm/OpenWPM/issues/423#issuecomment-521018093
    fo.add_argument("-profile")
    fo.add_argument(str(browser_profile_path))
    # The default also dismisses an open dialog, but fails the command that
    # finds it, and with it the visit.
    fo.unhandled_prompt_behavior = "dismiss"
    # Privileged access to the parent process is requested via a geckodriver
    # command-line flag rather than a Firefox argument here -- see the Service
    # construction below for why.
    assert browser_params.browser_id is not None
    if browser_params.seed_tar and not crash_recovery:
        logger.info(
            "BROWSER %i: Loading initial browser profile from: %s"
            % (browser_params.browser_id, browser_params.seed_tar)
        )
        load_profile(
            browser_profile_path,
            browser_params,
            browser_params.seed_tar,
        )
    elif browser_params.recovery_profile:
        copy_profile(
            browser_params.recovery_profile,
            browser_profile_path,
            browser_params.browser_id,
        )
    status_queue.put(("STATUS", "Profile Tar", None))

    display_mode = browser_params.display_mode
    display_pid = None
    display_port = None
    display = None
    if display_mode == "headless":
        fo.add_argument("--headless")
        fo.add_argument("--width={}".format(DEFAULT_SCREEN_RES[0]))
        fo.add_argument("--height={}".format(DEFAULT_SCREEN_RES[1]))
    if display_mode == "xvfb":
        try:
            display = Display(visible=False, size=DEFAULT_SCREEN_RES)
            display.start()
            display_pid, display_port = display.pid, display.display
        except EasyProcessError:
            raise RuntimeError("Xvfb could not be started. \
                Please ensure it's on your path. \
                See www.X.org for full details. \
                Commonly solved on ubuntu with `sudo apt install xvfb`")
    # Must do this for all display modes,
    # because status_queue is read off no matter what.
    status_queue.put(("STATUS", "Display", (display_pid, display_port)))

    # Write config file
    extension_config: Dict[str, Any] = dict()
    extension_config.update(browser_params.to_dict())
    extension_config["logger_address"] = manager_params.logger_address
    extension_config["storage_controller_address"] = (
        manager_params.storage_controller_address
    )
    extension_config["testing"] = manager_params.testing
    ext_config_file = browser_profile_path / "browser_params.json"
    with open(ext_config_file, "w") as f:
        json.dump(extension_config, f, cls=ConfigEncoder)
    logger.debug(
        "BROWSER %i: Saved extension config file to: %s"
        % (browser_params.browser_id, ext_config_file)
    )

    # TODO restore detailed logging
    # fo.set_preference("extensions.@openwpm.sdk.console.logLevel", "all")

    # Configure privacy settings
    configure_firefox.privacy(browser_params, fo)

    # Set various prefs to improve speed and eliminate traffic to Mozilla
    configure_firefox.optimize_prefs(fo)

    # Firefox 155 gates file:, jar: and moz-extension: subscript loads behind
    # an opt-in (mozJSSubScriptLoader's CheckAllowedURI). Our WebExtension
    # experiment APIs under Extension/bundled/privileged are loaded from a
    # jar:file: URL, so without this the API scripts never run: the extension
    # installs, its startup throws, and extension_port.txt is never written.
    # Mozilla tracks removing the need for this in bug 1976115.
    fo.set_preference("security.allow_unsafe_subscript_loads", True)

    # Intercept logging at the Selenium level and redirect it to the
    # main logger.
    webdriver_interceptor = FirefoxLogInterceptor(browser_params.browser_id)
    webdriver_interceptor.start()

    # Set custom prefs. These are set after all of the default prefs to allow
    # our defaults to be overwritten.
    for name, value in browser_params.prefs.items():
        logger.info(
            "BROWSER %i: Setting custom preference: %s = %s"
            % (browser_params.browser_id, name, value)
        )
        fo.set_preference(name, value)

    # Launch the webdriver
    status_queue.put(("STATUS", "Launch Attempted", None))

    fo.binary_location = firefox_binary_path
    geckodriver_path = subprocess.check_output(
        "which geckodriver", encoding="utf-8", shell=True
    ).strip()
    with webdriver_interceptor.log_output as log_output:
        driver = webdriver.Firefox(
            options=fo,
            service=Service(
                executable_path=geckodriver_path,
                log_output=log_output,
                # Allow WebDriver to access the parent process and privileged Gecko
                # APIs (e.g. switching to the chrome context). Firefox 138+ gates
                # this behind an explicit launch flag; without it commands such as
                # reading preferences via the chrome context fail with "System
                # access is required".
                # https://firefox-source-docs.mozilla.org/remote/Security.html
                #
                # This must be a geckodriver command-line flag. Passing Firefox's
                # -remote-allow-system-access through capabilities instead is
                # rejected by geckodriver 0.37.1+ ("Argument
                # --remote-allow-system-access can't be set via capabilities"),
                # because a remote client granting itself system access would be a
                # privilege escalation. Only the process launching geckodriver may
                # opt in, which is exactly what we are doing here.
                service_args=["--allow-system-access"],
            ),
        )

    # Install extension
    driver.install_addon(str(EXTENSION_PATH), temporary=True)
    logger.debug(
        "BROWSER %i: OpenWPM Firefox extension loaded" % browser_params.browser_id
    )

    # set window size
    driver.set_window_size(*DEFAULT_SCREEN_RES)

    # Get browser process pid
    if hasattr(driver, "service") and hasattr(driver.service, "process"):
        pid = driver.service.process.pid
    else:
        raise RuntimeError("Unable to identify Firefox process ID.")

    status_queue.put(("STATUS", "Browser Launched", int(pid)))

    return driver, browser_profile_path, display
