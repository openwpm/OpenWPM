import gzip
import itertools
import json
import logging
import os
import random
import sys
import time
import traceback
from collections import Counter
from glob import glob
from hashlib import md5
from typing import Callable, List, Optional

from PIL import Image
from selenium.common.exceptions import (
    MoveTargetOutOfBoundsException,
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver import Firefox
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from ..config import BrowserParamsInternal, ManagerParams
from ..errors import CommandExecutionError, InstrumentBlockedError
from ..socket_interface import ClientSocket
from ..types import VisitId
from .types import BaseCommand
from .utils.webdriver_utils import (
    execute_in_all_frames,
    execute_script_with_retry,
    get_intra_links,
    is_displayed,
    scroll_down,
    wait_until_loaded,
)

# Constants for bot mitigation
NUM_MOUSE_MOVES = 10  # Times to randomly move the mouse
RANDOM_SLEEP_LOW = 1  # low (in sec) for random sleep between page loads
RANDOM_SLEEP_HIGH = 7  # high (in sec) for random sleep between page loads
JS_INSTRUMENT_STATUS_TIMEOUT = 10  # seconds
SETTLE_ANSWER_TIMEOUT = 10  # seconds after the limit given to the extension
# Seconds after the closing of the pages. Nothing shows whether a running service
# worker still has work to do.
SERVICE_WORKER_GRACE = 5
logger = logging.getLogger("openwpm")

# Returns the origins of the service workers that run. Unlike getAllDOMProcesses,
# requestProcInfo lists a process until it has exited.
_LIST_SERVICE_WORKERS = """
return ChromeUtils.requestProcInfo().then(({ children }) =>
  children.filter(p => p.type === "webServiceWorker").map(p => p.origin)
);
"""

# Returns those that still run. terminateWorker() returns null, not the promise it
# documents, so their processes have to show it.
_END_SERVICE_WORKERS = """
const registrations = Cc["@mozilla.org/serviceworkers/manager;1"]
  .getService(Ci.nsIServiceWorkerManager)
  .getAllRegistrations();
for (let i = 0; i < registrations.length; i++) {
  const registration = registrations.queryElementAt(
    i, Ci.nsIServiceWorkerRegistrationInfo
  );
  for (const state of ["evaluating", "installing", "waiting", "active"]) {
    registration[`${state}Worker`]?.terminateWorker();
  }
}
""" + _LIST_SERVICE_WORKERS


def bot_mitigation(webdriver):
    """Performs three optional commands for bot-detection mitigation when getting a site"""

    # bot mitigation 1: move the randomly around a number of times
    window_size = webdriver.get_window_size()
    num_moves = 0
    num_fails = 0
    while num_moves < NUM_MOUSE_MOVES + 1 and num_fails < NUM_MOUSE_MOVES:
        try:
            if num_moves == 0:  # move to the center of the screen
                x = int(round(window_size["height"] / 2))
                y = int(round(window_size["width"] / 2))
            else:  # move a random amount in some direction
                move_max = random.randint(0, 500)
                x = random.randint(-move_max, move_max)
                y = random.randint(-move_max, move_max)
            action = ActionChains(webdriver)
            action.move_by_offset(x, y)
            action.perform()
            num_moves += 1
        except MoveTargetOutOfBoundsException:
            num_fails += 1
            pass

    # bot mitigation 2: scroll in random intervals down page
    scroll_down(webdriver)

    # bot mitigation 3: randomly wait so page visits happen with irregularity
    time.sleep(random.randrange(RANDOM_SLEEP_LOW, RANDOM_SLEEP_HIGH))


def _switch_to_window(webdriver: Firefox, window: str) -> None:
    try:
        webdriver.switch_to.window(window)
    except NoSuchWindowException:
        # An open print preview hides the tab of its page.
        with webdriver.context(webdriver.CONTEXT_CHROME):
            webdriver.execute_script("""
                for (const { gBrowser } of Services.wm.getEnumerator("navigator:browser")) {
                  for (const { linkedBrowser } of gBrowser.tabs) {
                    gBrowser.getTabDialogBox(linkedBrowser).abortAllDialogs();
                  }
                }
                """)
        webdriver.switch_to.window(window)


def _ignore_step(step: str) -> None:
    pass


def close_other_windows(webdriver, log_step: Callable[[str], None] = _ignore_step):
    """
    close all open pop-up windows and tabs other than the current one
    """
    log_step("list windows")
    main_handle = webdriver.current_window_handle
    windows = webdriver.window_handles
    if len(windows) > 1:
        for i, window in enumerate(windows, 1):
            if window != main_handle:
                log_step(f"close window {i} of {len(windows)}")
                try:
                    _switch_to_window(webdriver, window)
                    webdriver.close()
                except NoSuchWindowException:
                    if window in webdriver.window_handles:
                        raise
                    # It has closed itself.
        log_step("return to the first window")
        _switch_to_window(webdriver, main_handle)


def tab_restart_browser(webdriver, log_step: Callable[[str], None] = _ignore_step):
    """kills the current tab and creates a new one to stop traffic"""
    close_other_windows(webdriver, log_step)

    log_step("read the URL")
    if webdriver.current_url.lower() == "about:blank":
        return

    # Create a fresh tab via the WebDriver protocol, which is not subject
    # to content-level popup blocking.
    log_step("open a new tab")
    webdriver.switch_to.new_window("tab")
    close_other_windows(webdriver, log_step)


def set_unused_process_grace(
    webdriver: Firefox, browser_params: BrowserParamsInternal, ms: int
) -> None:
    """Set how long Firefox keeps a content process that has lost its last page

    Firefox ends page scripts at their next interrupt check once their process
    is to shut down. An instrumented call reaches one where a native does not,
    so a pagehide handler would lose the call's record and all that follows.
    """
    if browser_params.js_instrument or browser_params.stealth_js_instrument:
        with webdriver.context(webdriver.CONTEXT_CHROME):
            # The default branch is not saved in the profile, which outlives a
            # crash, and a value from browser_params.prefs overrides it.
            webdriver.execute_script(
                "Services.prefs.getDefaultBranch('').setIntPref("
                "'dom.ipc.processReuse.unusedGraceMs', arguments[0]);",
                ms,
            )


_settle_requests = itertools.count(1)


def wait_until_settled(
    extension_socket: ClientSocket, visit_id: VisitId, limit: float
) -> List[str]:
    """Wait until the extension has all records of the visit's closed pages

    Returns what is still open after `limit` seconds. A TimeoutError means that
    the extension does not answer, whatever the pages do.
    """
    request = next(_settle_requests)
    extension_socket.send(
        {
            "action": "Settle",
            "request": request,
            "visit_id": visit_id,
            "timeout": int(limit * 1000),
        }
    )
    deadline = time.monotonic() + limit + SETTLE_ANSWER_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        answer = extension_socket.receive(remaining)
        # An earlier request may have given up before its answer came.
        if answer["request"] == request:
            still_open: List[str] = answer["open"]
            return still_open
    raise TimeoutError("The extension did not answer")


class GetCommand(BaseCommand):
    """goes to <url> using the given <webdriver> instance"""

    def __init__(self, url, sleep):
        self.url = url
        self.sleep = sleep

    def __repr__(self):
        return "GetCommand({},{})".format(self.url, self.sleep)

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParams,
        extension_socket: ClientSocket,
    ) -> None:
        tab_restart_browser(webdriver)

        if extension_socket is not None:
            extension_socket.send(self.visit_id)

        # Execute a get through selenium
        try:
            webdriver.get(self.url)
        except TimeoutException:
            pass

        # Sleep after get returns
        time.sleep(self.sleep)

        # Close modal dialog if exists
        try:
            WebDriverWait(webdriver, 0.5).until(EC.alert_is_present())
            alert = webdriver.switch_to.alert
            alert.dismiss()
            time.sleep(1)
        except (TimeoutException, WebDriverException):
            pass

        close_other_windows(webdriver)

        blocked = _check_js_instrumentation_status(
            self, browser_params, extension_socket
        )

        if browser_params.bot_mitigation:
            bot_mitigation(webdriver)

        if blocked:
            raise blocked


def _check_js_instrumentation_status(
    command: BaseCommand,
    browser_params: BrowserParamsInternal,
    extension_socket: ClientSocket,
) -> Optional[InstrumentBlockedError]:
    """Raises if the instrument is broken, returns an error if the page blocked it"""
    if not browser_params.js_instrument or extension_socket is None:
        return None
    assert browser_params.profile_path is not None
    path = browser_params.profile_path / "js_instrument_status.json"
    path.unlink(missing_ok=True)
    extension_socket.send(
        {"action": "JSInstrumentStatus", "visit_id": command.visit_id}
    )
    deadline = time.monotonic() + JS_INSTRUMENT_STATUS_TIMEOUT
    status = None
    # Never take an answer left over from another visit.
    while status is None or status["visit_id"] != command.visit_id:
        if time.monotonic() > deadline:
            raise CommandExecutionError(
                "JS instrumentation status unknown: the extension did not answer",
                command,
            )
        time.sleep(0.01)
        if path.exists():
            status = json.loads(path.read_text())
    path.unlink()

    failure = status["failure"]
    if failure is None:
        return None
    message = f"JS instrumentation failed for {failure['message']}"
    if failure["blocked"]:
        return InstrumentBlockedError(message, command)
    raise CommandExecutionError(message, command)


class BrowseCommand(BaseCommand):
    def __init__(self, url, num_links, sleep):
        self.url = url
        self.num_links = num_links
        self.sleep = sleep

    def __repr__(self):
        return "BrowseCommand({},{},{})".format(self.url, self.num_links, self.sleep)

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        """Calls get_website before visiting <num_links> present on the page.

        Note: the site_url in the site_visits table for the links visited will
        be the site_url of the original page and NOT the url of the links visited.
        """
        # First get the site
        get_command = GetCommand(self.url, self.sleep)
        get_command.set_visit_browser_id(self.visit_id, self.browser_id)
        blocked = None
        try:
            get_command.execute(
                webdriver,
                browser_params,
                manager_params,
                extension_socket,
            )
        except InstrumentBlockedError as e:
            blocked = e

        # Only once, or a link that leaves the site could change it
        loaded_url = webdriver.current_url

        # Then visit a few subpages
        for _ in range(self.num_links):
            links = [
                x
                for x in get_intra_links(webdriver, loaded_url)
                if is_displayed(x) is True
            ]
            if not links:
                break
            r = int(random.random() * len(links))
            # Once clicked, the element may be stale
            href = links[r].get_attribute("href")
            logger.info(
                "BROWSER %i: visiting internal link %s"
                % (browser_params.browser_id, href)
            )

            try:
                links[r].click()
                wait_until_loaded(webdriver, 300)
                time.sleep(max(1, self.sleep))
                blocked = blocked or _check_js_instrumentation_status(
                    self, browser_params, extension_socket
                )
                if browser_params.bot_mitigation:
                    bot_mitigation(webdriver)
                webdriver.back()
                wait_until_loaded(webdriver, 300)
            except CommandExecutionError:
                raise
            except Exception as e:
                logger.error(
                    "BROWSER %i: Error visiting internal link %s",
                    browser_params.browser_id,
                    href,
                    exc_info=e,
                )
                # Navigate back to the original URL so subsequent
                # iterations can still find intra-links
                try:
                    webdriver.get(self.url)
                    wait_until_loaded(webdriver, 300)
                except Exception:
                    break

        if blocked:
            raise blocked


class SaveScreenshotCommand(BaseCommand):
    def __init__(self, suffix):
        self.suffix = suffix

    def __repr__(self):
        return "SaveScreenshotCommand({})".format(self.suffix)

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        if self.suffix != "":
            self.suffix = "-" + self.suffix

        urlhash = md5(webdriver.current_url.encode("utf-8")).hexdigest()
        outname = os.path.join(
            manager_params.screenshot_path,
            "%i-%s%s.png" % (self.visit_id, urlhash, self.suffix),
        )
        webdriver.save_screenshot(outname)


def _stitch_screenshot_parts(visit_id, browser_id, manager_params):
    # Read image parts and compute dimensions of output image
    total_height = -1
    max_scroll = -1
    max_width = -1
    images = dict()
    parts = list()
    for f in glob(
        os.path.join(
            manager_params.screenshot_path, "parts", "%i*-part-*.png" % visit_id
        )
    ):
        # Load image from disk and parse params out of filename
        img_obj = Image.open(f)
        width, height = img_obj.size
        parts.append((f, width, height))
        outname, _, index, curr_scroll = os.path.basename(f).rsplit("-", 3)
        curr_scroll = int(curr_scroll.split(".")[0])
        index = int(index)

        # Update output image size
        if curr_scroll > max_scroll:
            max_scroll = curr_scroll
            total_height = max_scroll + height

        if width > max_width:
            max_width = width

        # Save image parameters
        img = {}
        img["object"] = img_obj
        img["scroll"] = curr_scroll
        images[index] = img

    # Output filename same for all parts, so we can just use last filename
    outname = outname + ".png"
    outname = os.path.join(manager_params.screenshot_path, outname)
    output = Image.new("RGB", (max_width, total_height))

    # Compute dimensions for output image
    for i in range(max(images.keys()) + 1):
        img = images[i]
        output.paste(im=img["object"], box=(0, img["scroll"]))
        img["object"].close()
    try:
        output.save(outname)
    except SystemError:
        logger.error(
            "BROWSER %i: SystemError while trying to save screenshot %s. \n"
            "Slices of image %s \n Final size %s, %s."
            % (
                browser_id,
                outname,
                "\n".join([str(x) for x in parts]),
                max_width,
                total_height,
            )
        )
        pass


class ScreenshotFullPageCommand(BaseCommand):
    def __init__(self, suffix):
        self.suffix = suffix

    def __repr__(self):
        return "ScreenshotFullPageCommand({})".format(self.suffix)

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        self.outdir = os.path.join(manager_params.screenshot_path, "parts")
        if not os.path.isdir(self.outdir):
            os.mkdir(self.outdir)
        if self.suffix != "":
            self.suffix = "-" + self.suffix
        urlhash = md5(webdriver.current_url.encode("utf-8")).hexdigest()
        outname = os.path.join(
            self.outdir,
            "%i-%s%s-part-%%i-%%i.png" % (self.visit_id, urlhash, self.suffix),
        )

        try:
            part = 0
            max_height = execute_script_with_retry(
                webdriver, "return document.body.scrollHeight;"
            )
            inner_height = execute_script_with_retry(
                webdriver, "return window.innerHeight;"
            )
            curr_scrollY = execute_script_with_retry(
                webdriver, "return window.scrollY;"
            )
            prev_scrollY = -1
            webdriver.save_screenshot(outname % (part, curr_scrollY))
            while (
                curr_scrollY + inner_height
            ) < max_height and curr_scrollY != prev_scrollY:
                # Scroll down to bottom of previous viewport
                try:
                    webdriver.execute_script("window.scrollBy(0, window.innerHeight)")
                except WebDriverException:
                    logger.info(
                        "BROWSER %i: WebDriverException while scrolling, "
                        "screenshot may be misaligned!" % self.browser_id
                    )
                    pass

                # Update control variables
                part += 1
                prev_scrollY = curr_scrollY
                curr_scrollY = execute_script_with_retry(
                    webdriver, "return window.scrollY;"
                )

                # Save screenshot
                webdriver.save_screenshot(outname % (part, curr_scrollY))
        except WebDriverException:
            excp = traceback.format_exception(*sys.exc_info())
            logger.error(
                "BROWSER %i: Exception while taking full page screenshot \n %s"
                % (self.browser_id, "".join(excp))
            )
            return

        _stitch_screenshot_parts(self.visit_id, self.browser_id, manager_params)


class DumpPageSourceCommand(BaseCommand):
    def __init__(self, suffix):
        self.suffix = suffix

    def __repr__(self):
        return "DumpPageSourceCommand({})".format(self.suffix)

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        if self.suffix != "":
            self.suffix = "-" + self.suffix

        outname = md5(webdriver.current_url.encode("utf-8")).hexdigest()
        outfile = os.path.join(
            manager_params.source_dump_path,
            "%i-%s%s.html" % (self.visit_id, outname, self.suffix),
        )

        with open(outfile, "wb") as f:
            f.write(webdriver.page_source.encode("utf8"))
            f.write(b"\n")


class RecursiveDumpPageSourceCommand(BaseCommand):
    def __init__(self, suffix):
        self.suffix = suffix

    def __repr__(self):
        return "RecursiveDumpPageSourceCommand({})".format(self.suffix)

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        """Dump a compressed html tree for the current page visit"""
        if self.suffix != "":
            self.suffix = "-" + self.suffix

        outname = md5(webdriver.current_url.encode("utf-8")).hexdigest()
        outfile = os.path.join(
            manager_params.source_dump_path,
            "%i-%s%s.json.gz" % (self.visit_id, outname, self.suffix),
        )

        def collect_source(webdriver, frame_stack, rv={}):
            is_top_frame = len(frame_stack) == 1

            # Gather frame information
            doc_url = webdriver.execute_script("return window.document.URL;")
            if is_top_frame:
                page_source = rv
            else:
                page_source = dict()
            page_source["doc_url"] = doc_url
            source = webdriver.page_source
            if type(source) != str:
                source = str(source, "utf-8")
            page_source["source"] = source
            page_source["iframes"] = dict()

            # Store frame info in correct area of return value
            if is_top_frame:
                return
            out_dict = rv["iframes"]
            for frame in frame_stack[1:-1]:
                out_dict = out_dict[frame.id]["iframes"]
            out_dict[frame_stack[-1].id] = page_source

        page_source = dict()
        execute_in_all_frames(webdriver, collect_source, {"rv": page_source})

        with gzip.GzipFile(outfile, "wb") as f:
            f.write(json.dumps(page_source).encode("utf-8"))


def _step_logger(
    command: BaseCommand, browser_params: BrowserParamsInternal
) -> Callable[[str], None]:
    start = time.monotonic()

    def log_step(step: str) -> None:
        # Before the step, so that the log of a timeout ends with its cause.
        logger.debug(
            "BROWSER %i: End of visit %i, %s after %.1f s: %s",
            browser_params.browser_id,
            command.visit_id,
            type(command).__name__,
            time.monotonic() - start,
            step,
        )

    return log_step


def _hides_service_workers(browser_params: BrowserParamsInternal) -> bool:
    """Without Fission they run unseen in the processes of pages"""
    return browser_params.prefs.get("fission.autostart") is False


class _SettlingCommand(BaseCommand):
    has_missed_answer = False  # of the extension, at any of its waits


def _settle(
    command: _SettlingCommand,
    browser_params: BrowserParamsInternal,
    extension_socket: ClientSocket,
    limit: float,
    may_restart: bool = True,
) -> None:
    start = time.monotonic()
    data = command._event_data = command._event_data or {"settle_ms": 0}
    # Only the last wait counts, also if it gets no answer
    data["still_open"] = {"close": {}}
    try:
        still_open = wait_until_settled(extension_socket, command.visit_id, limit)
    except TimeoutError:
        # A page can keep the extension this busy. If it is alive, it finalizes the
        # visit after all that came before.
        logger.warning(
            "BROWSER %i: Visit %i goes on without an answer from the extension",
            command.browser_id,
            command.visit_id,
        )
        command.has_missed_answer = command.restart_browser = True
        return
    finally:
        data["settle_ms"] += int((time.monotonic() - start) * 1000)
    data["still_open"] = {"close": dict(Counter(still_open))}
    if still_open:
        logger.info(
            "BROWSER %i: Visit %i goes on after %.0f s with something still open: %s",
            command.browser_id,
            command.visit_id,
            limit,
            dict(Counter(still_open)),
        )
    # The next visit could get this process, and a busy one loads no page. Without
    # Fission, a service worker can be what keeps it. Not or-ed: if the process has
    # ended by the second wait, no restart is needed.
    command.restart_browser = command.has_missed_answer or (
        "content process" in still_open
        and may_restart
        and not _hides_service_workers(browser_params)
    )


class CloseWindowsCommand(_SettlingCommand):
    """Closes the pages of a visit, appended to every CommandSequence

    Waits until they have settled, at most `sleep` seconds after each closing.
    """

    def __init__(self, sleep):
        self.sleep = sleep

    def __repr__(self):
        return f"CloseWindowsCommand({self.sleep})"

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        log_step = _step_logger(self, browser_params)
        log_step("set process grace")
        # Not during the visit: a page that returns to its site would wait for
        # the pagehide handler it left there, for ever if that is endless.
        set_unused_process_grace(webdriver, browser_params, 1000)
        tab_restart_browser(webdriver, log_step)
        log_step("wait for the pages to settle")
        self._settle_pages(webdriver, browser_params, extension_socket, log_step)
        log_step("look for late windows")
        if len(webdriver.window_handles) > 1:
            # A pagehide handler opened them after its own window was closed
            close_other_windows(webdriver, log_step)
            log_step("wait for the late pages to settle")
            self._settle_pages(webdriver, browser_params, extension_socket, log_step)
            log_step("look for late windows again")
            if len(webdriver.window_handles) > 1:
                logger.warning(
                    "BROWSER %i: Pages keep opening windows at the end of visit %i",
                    browser_params.browser_id,
                    self.visit_id,
                )
                self.restart_browser = True
        log_step("reset process grace")
        set_unused_process_grace(webdriver, browser_params, 0)

    def _settle_pages(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        extension_socket: ClientSocket,
        log_step: Callable[[str], None],
    ) -> None:
        closed = time.monotonic()
        grace = min(SERVICE_WORKER_GRACE, self.sleep)
        # Sooner, the process of a page has not ended yet.
        may_restart = self.sleep >= SERVICE_WORKER_GRACE
        _settle(self, browser_params, extension_socket, self.sleep, may_restart)
        is_hidden = _hides_service_workers(browser_params)
        had_workers = False
        with webdriver.context(webdriver.CONTEXT_CHROME):
            while time.monotonic() - closed < grace and (
                is_hidden or webdriver.execute_script(_LIST_SERVICE_WORKERS)
            ):
                if not had_workers:
                    log_step("leave the service workers time")
                    had_workers = True
                time.sleep(0.1)
        if had_workers:
            log_step("wait for the records of the service workers")
            limit = max(0, self.sleep - (time.monotonic() - closed))
            _settle(self, browser_params, extension_socket, limit, may_restart)


class EndServiceWorkersCommand(_SettlingCommand):
    """Ends the service workers of a visit, appended to every CommandSequence

    Registrations stay, except of a worker that is still installing. Firefox
    offers no way to end a worker that was unregistered while it runs, but ends it
    within 60 s of its last event from a window. Without Fission, workers run in
    the processes of pages, and this cannot see whether they have ended.
    """

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"EndServiceWorkersCommand({self.timeout})"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParams,
        extension_socket: ClientSocket,
    ) -> None:
        log_step = _step_logger(self, browser_params)
        start = time.monotonic()
        with webdriver.context(webdriver.CONTEXT_CHROME):
            log_step("end service workers")
            # Before they are ended: they can exit faster than they are listed.
            had_workers = bool(webdriver.execute_script(_LIST_SERVICE_WORKERS))
            running = webdriver.execute_script(_END_SERVICE_WORKERS)
            logged = None
            while running and time.monotonic() - start < self.timeout:
                if running != logged:
                    log_step(f"wait for service workers of {running}")
                    logged = running
                time.sleep(0.05)
                # Again, as a message on its way can restart a registered one.
                running = webdriver.execute_script(_END_SERVICE_WORKERS)
        waited = time.monotonic() - start
        is_hidden = _hides_service_workers(browser_params)
        if (had_workers or logged or is_hidden) and not running:
            # Firefox reports their last requests after they have ended.
            log_step("wait for the last records of the service workers")
            _settle(self, browser_params, extension_socket, limit=5)
        if running:
            data = self._event_data = self._event_data or {}
            data.setdefault("still_open", {})["service_workers"] = running
            logger.warning(
                "BROWSER %i: Service workers of %s still run %.0f s after visit %i",
                browser_params.browser_id,
                running,
                waited,
                self.visit_id,
            )
            self.restart_browser = True
        elif logged and waited > 2:
            logger.info(
                "BROWSER %i: Visit %i waited %.0f s for the service workers of %s",
                browser_params.browser_id,
                self.visit_id,
                waited,
                logged,
            )


class FinalizeCommand(BaseCommand):
    """This command is automatically appended to the end of a CommandSequence

    It's apperance means there won't be any more commands for this
    visit_id
    """

    def __repr__(self):
        return "FinalizeCommand()"

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        """Informs the extension that a visit is done"""
        _step_logger(self, browser_params)("send Finalize")
        msg = {"action": "Finalize", "visit_id": self.visit_id}
        extension_socket.send(msg)


class InitializeCommand(BaseCommand):
    """The command is automatically prepended to the beginning of a CommandSequence

    It initializes state both in the extensions as well in as the
    StorageController
    """

    def __repr__(self):
        return "InitializeCommand()"

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        msg = {"action": "Initialize", "visit_id": self.visit_id}
        extension_socket.send(msg)
