"""Requirement-driven tests for the stealth JavaScript instrumentation.

Each test maps to a numbered requirement in
``docs/developers/Stealth-Requirements.rst``, which in turn ``literalinclude``s
many of these test bodies — so the spec and the tests cross-reference each
other. Detectability requirements (D*) assert the stealth instrument is
undetectable where the legacy instrument is detectable; disruptability
requirements (X*) assert a hostile page cannot drop or forge records under
stealth where it can under legacy. The detection/disruption mechanisms each
vector exploits are described in ``docs/developers/Stealth-Instrumentation.rst``,
and why the legacy instrument is kept alongside stealth in
``docs/developers/Stealth-and-Legacy-JS-Instruments.rst``.

Based on Krumnow, Jonker & Karsch, "Analysing and strengthening OpenWPM's
reliability" (arXiv:2205.08890, 2022).

These tests:
- PASS when ``stealth_js_instrument=True`` (stealth extension active)
- demonstrate detection/disruption when ``js_instrument=True`` (legacy)
"""

import base64
import copy
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import time
import typing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import pytest
from selenium.webdriver import Firefox
from selenium.webdriver.support.expected_conditions import title_is
from selenium.webdriver.support.ui import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParams, ManagerParams, ManagerParamsInternal
from openwpm.errors import ConfigError
from openwpm.js_instrumentation import clean_stealth_js_instrumentation_settings
from openwpm.socket_interface import ClientSocket
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_providers import TableName
from openwpm.task_manager import TaskManager
from openwpm.utilities import db_utils, js_settings_migrator
from openwpm.utilities.js_settings_migrator import (
    UntranslatedEntry,
    _drop_unwrapped_members,
    _launch_browser,
    legacy_settings_to_stealth,
)
from openwpm.utilities.platform_utils import get_firefox_binary_path

from .utilities import ServerUrls

# Custom table the detection page's self-report JSON is routed into. Commands run
# in a subprocess and the StorageController runs in yet another process, so the
# on-disk crawl SQLite DB is the only reliable cross-process channel for the
# self-report. Following the proven custom-table idiom
# (``test/test_custom_function_command.py::test_custom_function``): the test
# CREATEs this table in the crawl DB before the crawl, the command sends rows over
# the storage socket, and the test reads them back AFTER ``manager.close()``. The
# table is created per-crawl in the test's temp DB, so it never touches the
# production schema.sql / parquet_schema.py.
DETECTION_RESULTS_TABLE = TableName("stealth_detection_results")

# Probe-page paths (relative to ``server.base``). The full URL is built per-test
# from the dynamic-port ``server`` fixture via ``_page_url`` so the suite can run
# against an OS-assigned port (see test/utilities.py::ServerUrls).
DETECTION_PAGE = "/stealth_detection.html"
SUPPRESS_PAGE = "/stealth_disruption_suppress.html"
FORGE_PAGE = "/stealth_disruption_forge.html"
ATTRIBUTION_PAGE = "/stealth_attribution.html"
FUNCTION_NAMES_PAGE = "/stealth_function_names.html"
COOKIE_PAGE = "/stealth_cookie.html"
# Calls window.fetch (a WebIDL [Global] member, own on the window INSTANCE not on
# Window.prototype), so the migrator's instance-own resolution can be proven to
# instrument it end to end. See TestStealthMigratedFetchCapture.
FETCH_PAGE = "/stealth_fetch.html"
IFRAME_PAGE = "/stealth_disruption_iframe.html"
# Differential probe compared verbatim against an uninstrumented run.
NATIVE_PARITY_PAGE = "/stealth_native_parity.html"
# Reads a fixed canvas image back twice through the instrumented toDataURL.
CANVAS_READBACK_PAGE = "/stealth_canvas_readback.html"
OFFSCREEN_CANVAS_PAGE = "/stealth_offscreen_canvas.html"
# Page-initiated calls that a stealth crawl must record exactly once.
RECORD_INTEGRITY_PAGE = "/stealth_record_integrity.html"
POPUP_PAGE = "/stealth_popup.html"
RECEIVER_PAGE = "/stealth_receiver.html"
RECEIVER_ACCESSORS_PAGE = "/stealth_receiver_accessors.html"
ACCESSOR_PARITY_PAGE = "/stealth_accessor_parity.html"
FRAME_OWNERSHIP_PAGE = "/stealth_frame_ownership.html"
FIRST_LOAD_PAGE = "/stealth_first_load.html"
DEAD_REALM_PAGE = "/stealth_dead_realm.html"
TAB_CLOSED_PAGE = "/stealth_tab_closed.html"
ERROR_FRAME_PAGE = "/stealth_error_frame.html"
IMAGE_FRAME_PAGE = "/stealth_image_frame.html"
FRAME_POSITIONS_PAGE = "/stealth_frame_positions.html"
PDF_FRAME_PAGE = "/stealth_pdf_frame.html"
SANDBOXED_FRAME_PAGE = "/stealth_sandboxed_frame.html"
WINDOW_NAME_PAGE = "/stealth_window_name.html"
HOST_OBJECTS_PAGE = "/stealth_host_objects.html"
WEBGL_PAGE = "/stealth_webgl.html"
AUDIO_READBACK_PAGE = "/stealth_audio_readback.html"
WORKLET_PAGE = "/stealth_worklet.html"
SERVICE_WORKER_PAGE = "/stealth_service_worker.html"
WORKER_CREATION_PAGE = "/stealth_worker_creation.html"
WORKER_CAP_PAGE = "/stealth_worker_creation_many.html"
WORKER_BACK_PAGE = "/stealth_worker_creation_back.html"
WORKER_SETTINGS_PAGE = "/stealth_worker_creation_settings.html"
AUDIO_PROPERTIES_PAGE = "/stealth_audio_properties.html"
FONT_PROBE_PAGE = "/stealth_font_probe.html"
# Provokes errors THROUGH instrumented methods (a native DOMException, a built-in
# TypeError, a page custom Error subclass, and an async rejection) and
# self-reports each observed error's identity and shape, so a stealth run can be
# diffed against an uninstrumented run for drift. See TestStealthErrorDrift.
ERROR_DRIFT_PAGE = "/stealth_error_drift.html"
# Reads screen.width and screen.height.
SCREEN_PAGE = "/stealth_screen.html"
NON_EXISTING_PROPS_PAGE = "/stealth_non_existing_props.html"
# Calls an instrumented method (EventTarget.addEventListener) with a function as
# an argument, so the recorded ``arguments`` can be checked for whether the
# function was serialized as its source string or as the placeholder "FUNCTION".
FUNCTION_ARG_PAGE = "/stealth_function_arg.html"
# Exercises a broad slice of the instrumented surface (navigator, screen,
# document, window, Storage, canvas, audio nodes/contexts, RTC) so the symbol
# strings emitted by legacy and stealth can be diffed for drop-in parity.
SYMBOL_PROBE_PAGE = "/stealth_symbol_probe.html"
# Touches navigator AND a slice of its nested interface objects (permissions,
# geolocation, mediaCapabilities, …) so a recursive legacy config and the flat
# stealth config the sweep generates from it can be diffed for surface parity.
SWEEP_PARITY_PAGE = "/stealth_sweep_parity.html"
# Calls EventTarget.prototype.addEventListener on two different receiver
# interfaces (HTMLDivElement and XMLHttpRequest), each tampering with its own
# `constructor`, to exercise interface-attributed shared-prototype capture: the
# targeted interface must be recorded under the static symbol
# "EventTarget.addEventListener" with the receiver interface in the dedicated
# `receiver` column, while the non-targeted interface is filtered out
# instrument-side.
SHARED_PROTOTYPE_PAGE = "/stealth_shared_prototype.html"
# Calls THREE inherited methods of EventTarget.prototype (addEventListener,
# removeEventListener, dispatchEvent) on one targeted receiver (HTMLDivElement).
# All three share ONE prototype object; a config instrumenting all three must
# capture every one, not only the first.
SHARED_PROTOTYPE_MULTI_PAGE = "/stealth_shared_prototype_multi.html"
# Calls toString() on navigator (interface Navigator, IN receiverInterfaces) AND
# on a <div> (HTMLDivElement, NOT in receiverInterfaces), exercising the opt-in
# capture_universal_prototype_members sweep at RUNTIME: the Navigator call must be
# recorded as "Object.toString" with receiver "Navigator", the div call dropped by
# the instrument's filter, and the crawl must complete despite wrapping
# Object.prototype.toString.
UNIVERSAL_TOSTRING_PAGE = "/stealth_universal_toString_probe.html"
# Stealth never recurses, so there is no stealth recursive probe page.


def _page_url(server: ServerUrls, page: str) -> str:
    """Build a full probe-page URL from the dynamic test server base."""
    return server.base + page


# --------------------------------------------------------------------------- #
# Config helpers
# --------------------------------------------------------------------------- #
def _stealth_params(data_dir: Path) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params = ManagerParams(num_browsers=1)
    browser_params = [BrowserParams()]
    manager_params.data_directory = data_dir
    manager_params.log_path = data_dir / "openwpm.log"
    manager_params.testing = True
    browser_params[0].display_mode = "headless"
    browser_params[0].stealth_js_instrument = True
    browser_params[0].js_instrument = False
    return manager_params, browser_params


def _legacy_params(data_dir: Path) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params = ManagerParams(num_browsers=1)
    browser_params = [BrowserParams()]
    manager_params.data_directory = data_dir
    manager_params.log_path = data_dir / "openwpm.log"
    manager_params.testing = True
    browser_params[0].display_mode = "headless"
    browser_params[0].stealth_js_instrument = False
    browser_params[0].js_instrument = True
    return manager_params, browser_params


def _uninstrumented_params(
    data_dir: Path,
) -> Tuple[ManagerParams, List[BrowserParams]]:
    """Neither instrument enabled — the page runs in a pristine Firefox.

    The ground truth the differential stealth tests compare against.
    """
    manager_params = ManagerParams(num_browsers=1)
    browser_params = [BrowserParams()]
    manager_params.data_directory = data_dir
    manager_params.log_path = data_dir / "openwpm.log"
    manager_params.testing = True
    browser_params[0].display_mode = "headless"
    browser_params[0].stealth_js_instrument = False
    browser_params[0].js_instrument = False
    return manager_params, browser_params


# A stealth surface that instruments HTMLCanvasElement with logCallStack=True so
# the attribution test can assert a NON-EMPTY call_stack. The bundled default
# leaves logCallStack False for canvas, so capturing a stack here doubles as
# proof the per-object logCallStack flag is honoured. Navigator keeps the
# webdriver->false override so the instrument stays undetectable.
ATTRIBUTION_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": "HTMLCanvasElement",
        "instrumentedName": "HTMLCanvasElement",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": [],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": True,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    },
    {
        "object": "Navigator",
        "instrumentedName": "Navigator",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": [],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [{"key": "webdriver", "value": False}],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    },
]


def _attribution_stealth_params(
    data_dir: Path,
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _stealth_params(data_dir)
    browser_params[0].stealth_js_instrument_settings = ATTRIBUTION_STEALTH_SETTINGS
    return manager_params, browser_params


def _default_surface_with_call_results() -> List[Dict]:
    """The bundled settings.ts, as built, with logCallResults set."""
    script = (
        "process.stdout.write(JSON.stringify("
        "require('./build/main/stealth/settings.js').jsInstrumentationSettings))"
    )
    extension = Path(__file__).parents[1] / "Extension"
    settings = json.loads(
        subprocess.check_output(["node", "-e", script], cwd=extension)
    )
    for entry in settings:
        entry["logSettings"]["logCallResults"] = True
    return settings


# --------------------------------------------------------------------------- #
# Crawl helpers
# --------------------------------------------------------------------------- #
class ReadDetectionResults(BaseCommand):
    """Scrape the detection page's ``data-results`` JSON and send it to storage.

    Commands execute in a subprocess and the StorageController runs in yet
    another process, so the result is passed back through the on-disk crawl
    SQLite DB. Following ``test_custom_function``, this opens its OWN
    ``ClientSocket`` directly to the storage controller (NOT ``extension_socket``,
    which talks to the extension's port and would mangle a raw record), sends a
    client name, then sends ``(table_name, {...,"visit_id":..., "browser_id":...})``.
    The StorageController INSERTs it into the ``stealth_detection_results`` custom
    table, and the test reads it back from the DB after ``manager.close()``.
    """

    def __repr__(self) -> str:
        return "ReadDetectionResults"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        WebDriverWait(webdriver, 10).until(
            lambda d: d.find_element("id", "results").get_attribute("data-results")
        )
        results_json = webdriver.execute_script(
            "return document.getElementById('results').getAttribute('data-results');"
        )
        sock = ClientSocket()
        assert manager_params.storage_controller_address is not None
        sock.connect(*manager_params.storage_controller_address)
        sock.send("stealth_detection")
        sock.send(
            (
                DETECTION_RESULTS_TABLE,
                {
                    "browser_id": self.browser_id,
                    "visit_id": self.visit_id,
                    "results": results_json or "{}",
                },
            )
        )
        sock.close()


def _create_detection_results_table(db_path: Path) -> None:
    """Create the custom detection-results table in the crawl DB.

    Must run BEFORE the manager launches: the SQLiteStorageProvider INSERTs into
    a table named in the incoming record and does not create it, so the table has
    to exist on disk first (mirrors ``test_custom_function``).
    """
    db = sqlite3.connect(db_path)
    cur = db.cursor()
    cur.execute(
        "CREATE TABLE IF NOT EXISTS %s ("
        "  browser_id INTEGER, visit_id INTEGER, results TEXT);"
        % DETECTION_RESULTS_TABLE
    )
    db.commit()
    cur.close()
    db.close()


def _read_detection_results(db_path: Path) -> Dict:
    """Read back and decode the detection JSON from the on-disk crawl DB.

    Called AFTER ``manager.close()``, which joins the StorageController
    subprocess once it has finalized the visit and flushed its cache to the
    SQLite file. A detection run visits a single page, so there is at most one
    row; absence means the self-report never reached storage.
    """
    rows = db_utils.query_db(
        db_path,
        f"SELECT results FROM {DETECTION_RESULTS_TABLE} ORDER BY rowid;",
        as_tuple=True,
    )
    if not rows:
        return {}
    return json.loads(rows[-1][0])


class ExposeWindowNuking(BaseCommand):
    """Give pages whose URL contains ``marker`` two test-only globals:
    ``innerWindowIdForTest(win)`` and ``isNukedForTest(id)``, true once
    Firefox has cut the privileged wrappers into that inner window.

    ``inner-window-nuked`` is notified in the runnable that cuts them, so a
    page task that sees it true runs after the cut.
    """

    PROCESS_SCRIPT = """
        const nuked = new Set();
        Services.obs.addObserver((id) => {
            nuked.add(id.QueryInterface(Components.interfaces.nsISupportsPRUint64).data);
        }, "inner-window-nuked");
        Services.obs.addObserver((win) => {
            if (!String(win.document?.documentURI).includes(MARKER)) {
                return;
            }
            const exp = (f, name) => Components.utils.exportFunction(f, win, { defineAs: name });
            exp((w) => w.windowGlobalChild.innerWindowId, "innerWindowIdForTest");
            exp((id) => nuked.has(id), "isNukedForTest");
        }, "content-document-global-created");
    """

    def __init__(self, marker: str) -> None:
        self.marker = marker

    def __repr__(self) -> str:
        return "ExposeWindowNuking"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        script = "const MARKER = %s;%s" % (json.dumps(self.marker), self.PROCESS_SCRIPT)
        with webdriver.context(webdriver.CONTEXT_CHROME):
            webdriver.execute_script(
                "Services.ppmm.loadProcessScript(arguments[0], true);",
                "data:," + quote(script),
            )


class CallFromFilenameOnlyScript(BaseCommand):
    """Call ``toDataURL`` in the page from a script whose filename is not a URL.
    Privileged, because every script a page can create has a URL."""

    FRAME_SCRIPT = """
        const sandbox = Components.utils.Sandbox(content, {
            sandboxPrototype: content, wantXrays: false,
        });
        Components.utils.evalInSandbox(
            "function fn() { document.createElement('canvas').toDataURL(); } fn();",
            sandbox, "latest", FILENAME, 12);
    """

    def __init__(self, filename: str) -> None:
        self.filename = filename

    def __repr__(self) -> str:
        return "CallFromFilenameOnlyScript"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        script = "{const FILENAME = %s;%s}" % (
            json.dumps(self.filename),
            self.FRAME_SCRIPT,
        )
        with webdriver.context(webdriver.CONTEXT_CHROME):
            webdriver.execute_script(
                "gBrowser.selectedBrowser.messageManager"
                ".loadFrameScript(arguments[0], false);",
                "data:," + quote(script),
            )
        time.sleep(2)


class CallInForgottenWindow(BaseCommand):
    """Call ``toDataURL`` in the page while the parent process does not know its
    window and tab, as for a late record of a window that is gone."""

    FORGET = """
        const { WebNavigationFrames } = ChromeUtils.importESModule(
            "resource://gre/modules/WebNavigationFrames.sys.mjs");
        const { BrowsingContext, WindowGlobalParent } =
            Cu.getGlobalForObject(WebNavigationFrames);
        BrowsingContext.get = () => null;
        WindowGlobalParent.getByInnerWindowId = () => null;
    """

    CALL = """
        const script = document.createElement("script");
        script.textContent = "document.createElement('canvas').toDataURL()";
        document.head.append(script);
    """

    def __repr__(self) -> str:
        return "CallInForgottenWindow"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        with webdriver.context(webdriver.CONTEXT_CHROME):
            webdriver.execute_script(self.FORGET)
        webdriver.execute_script(self.CALL)
        time.sleep(1)


def _collect_results(
    params: Tuple[ManagerParams, List[BrowserParams]],
    url: str,
    setup: Optional[BaseCommand] = None,
) -> Dict:
    """Run a self-reporting probe page once and return its result dict.

    The probe page publishes a JSON self-check on ``#results``;
    ``ReadDetectionResults`` ships it into the ``stealth_detection_results``
    custom table over the storage socket, and we read it back from the on-disk
    crawl DB after shutdown.
    """
    manager_params, browser_params = params
    db_path = manager_params.data_directory / "crawl-data.sqlite"
    _create_detection_results_table(db_path)
    manager = TaskManager(
        manager_params, browser_params, SQLiteStorageProvider(db_path), None
    )
    cs = CommandSequence(url)
    if setup is not None:
        cs.append_command(setup)
    cs.get(sleep=2)
    cs.append_command(ReadDetectionResults())
    manager.execute_command_sequence(cs)
    manager.close()
    return _read_detection_results(db_path)


def _collect_detection(
    params: Tuple[ManagerParams, List[BrowserParams]],
    url: str,
) -> Dict:
    """Run the detection page once and return its result dict."""
    return _collect_results(params, url)


def _run_page(params: Tuple[ManagerParams, List[BrowserParams]], url: str) -> Path:
    """Visit ``url`` and return the sqlite db path for inspection."""
    manager_params, browser_params = params
    db_path = manager_params.data_directory / "crawl-data.sqlite"
    manager = TaskManager(
        manager_params, browser_params, SQLiteStorageProvider(db_path), None
    )
    cs = CommandSequence(url)
    cs.get(sleep=2)
    manager.execute_command_sequence(cs)
    manager.close()
    return db_path


# --------------------------------------------------------------------------- #
# Detectability requirements (D*), specified in
# ``docs/developers/Stealth-Requirements.rst``.
#
# ``legacy_detectable``: True where a recorded legacy run trips the vector, so
# ``test_legacy_detectable`` asserts it as a control; None where legacy passes,
# its result depends on the environment or configuration, or it does not touch
# the probed member, so only the stealth direction is asserted. Never False.
# --------------------------------------------------------------------------- #
class DetectabilityRequirement(typing.NamedTuple):
    """One D* detection vector: id, self-report key, and legacy control flag.

    ``legacy_detectable`` is intentionally ``Optional[bool]`` (three-state, see
    the block comment above): ``True`` asserts a legacy control, ``None`` skips
    it. It is never ``False``.
    """

    req_id: str
    result_key: str
    legacy_detectable: Optional[bool]


DETECTABILITY_REQUIREMENTS: List[DetectabilityRequirement] = [
    DetectabilityRequirement("D1-webdriver-flag", "webdriver_flag", True),
    DetectabilityRequirement("D2-native-fn-canvas", "canvas_functions_native", True),
    DetectabilityRequirement("D2-native-fn-storage", "storage_functions_native", True),
    DetectabilityRequirement("D2-native-fn-rtc", "rtc_native", True),
    DetectabilityRequirement("D3-native-getter-navigator", "navigator_native", None),
    DetectabilityRequirement("D4-no-global-leaks", "no_global_leaks", None),
    DetectabilityRequirement("D5-constructors-present", "constructors_present", True),
    DetectabilityRequirement("D6-bind-integrity", "bind_integrity", None),
    DetectabilityRequirement("D7-clean-error-stacks", "clean_error_stacks", None),
    DetectabilityRequirement(
        "D8-no-prototype-pollution", "no_extra_prototype_properties", True
    ),
    # D8b: instrumented functions must report the same arity (.length) as the
    # native function they replace. Legacy copies the native ``length`` onto its
    # wrapper. Stealth codegens a forwarder that
    # NATIVELY declares the same number of params, so the exported wrapper's own
    # .length matches native (makeArityForwarder in instrument.ts).
    DetectabilityRequirement("D8b-native-fn-arity", "function_arity_native", None),
    # D8c: instrumented ACCESSORS must report the same function .name as the
    # native accessor they replace ("get userAgent" / "get name" / ...). A naive
    # computed-accessor wrapper is named the bare property, and exportFunction's
    # defineAs sets the bare name too, so `.get.name === "name"` (vs native
    # "get name") is a one-line detector latent on every wrapped accessor. Stealth
    # exports the accessor under its spec-prefixed native name ("get <prop>" /
    # "set <prop>") via exportFunction's `defineAs` (injectFunction in
    # instrument.ts).
    # legacy_detectable=None: which accessors legacy actually wraps is
    # environment/config-dependent (cf. D3 navigator_native), so this row asserts
    # only the stealth direction; the legacy .name detection is covered explicitly
    # by TestStealthWindowName.test_legacy_window_name_is_detectable.
    DetectabilityRequirement("D8c-native-accessor-name", "accessor_name_native", None),
    # D9: the stealth instrument's prototype-walk helpers
    # (getPrototypeByDepth / getPropertyNamesPerDepth / findPropertyInChain on
    # Object.prototype, getPropertyDescriptor on Object) live in the
    # instrument's sandbox compartment, NOT on the page's Object. A page probing
    # its own Object must not observe them.
    DetectabilityRequirement(
        "D9-no-instrument-helpers", "no_instrument_helpers_leaked", None
    ),
    # D10: the members a page-scope layer would hook to learn of new frames
    # (appendChild, document.write, window.open, the iframe contentWindow
    # getter) stay native. Each is probed four ways: exact same-realm toString,
    # arity (.length), .name, and the exact toString as printed by other
    # same-origin realms (an appended about:blank iframe and one inserted with
    # Element.after and reached through window[n]). legacy_detectable=None for
    # all rows: legacy does not hook this surface either.
    DetectabilityRequirement(
        "D10-fp-appendChild-native", "fp_appendChild_native", None
    ),
    DetectabilityRequirement("D10-fp-appendChild-arity", "fp_appendChild_arity", None),
    DetectabilityRequirement("D10-fp-appendChild-name", "fp_appendChild_name", None),
    DetectabilityRequirement(
        "D10-fp-appendChild-xrealm", "fp_appendChild_xrealm_native", None
    ),
    DetectabilityRequirement("D10-fp-docwrite-native", "fp_docwrite_native", None),
    DetectabilityRequirement("D10-fp-docwrite-arity", "fp_docwrite_arity", None),
    DetectabilityRequirement("D10-fp-docwrite-name", "fp_docwrite_name", None),
    DetectabilityRequirement(
        "D10-fp-docwrite-xrealm", "fp_docwrite_xrealm_native", None
    ),
    DetectabilityRequirement(
        "D10-fp-window-open-native", "fp_window_open_native", None
    ),
    DetectabilityRequirement("D10-fp-window-open-arity", "fp_window_open_arity", None),
    DetectabilityRequirement("D10-fp-window-open-name", "fp_window_open_name", None),
    DetectabilityRequirement(
        "D10-fp-window-open-xrealm", "fp_window_open_xrealm_native", None
    ),
    DetectabilityRequirement(
        "D10-fp-contentwindow-getter-native", "fp_contentwindow_getter_native", None
    ),
    DetectabilityRequirement(
        "D10-fp-contentwindow-getter-arity", "fp_contentwindow_getter_arity", None
    ),
    DetectabilityRequirement(
        "D10-fp-contentwindow-getter-name", "fp_contentwindow_getter_name", None
    ),
    DetectabilityRequirement(
        "D10-fp-contentwindow-getter-xrealm", "fp_contentwindow_xrealm_native", None
    ),
    # D11: Function.prototype.toString is the untouched native, checked by
    # stringifying it with itself. legacy_detectable=None: legacy does not touch
    # it either.
    DetectabilityRequirement(
        "D11-tostring-recursive-native", "tostring_recursive_native", None
    ),
    # D12: a custom instrumentation surface must not become a detection hook.
    # It reaches the instrument through sharedData and the instrument's
    # sandbox, never the page's window.
    # ``test_custom_settings_stay_undetectable`` exercises this row with a custom
    # surface actually configured. legacy_detectable=None: legacy injects its
    # config differently; this asserts only the stealth direction.
    DetectabilityRequirement(
        "D12-no-stealth-settings-leak", "no_stealth_settings_leak", None
    ),
]

_LEGACY_DETECTABLE = [r for r in DETECTABILITY_REQUIREMENTS if r.legacy_detectable]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthDetectability:
    """D* — the stealth instrument must be indistinguishable from a normal Firefox.

    Spec: the "Detectability requirements" section (D1-D9 table) of
    ``docs/developers/Stealth-Requirements.rst``, which ``literalinclude``s
    ``test_stealth_undetectable`` and ``test_legacy_detectable``. The mechanism
    each vector exploits is detailed under "Detectability (a property of the
    legacy instrument)" in ``docs/developers/Stealth-Instrumentation.rst``.
    """

    @pytest.fixture(
        scope="class", params=[False, True], ids=["default", "call_results"]
    )
    def stealth_results(
        self,
        request: pytest.FixtureRequest,
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
    ) -> Dict:
        data_dir = tmp_path_factory.mktemp("stealth_detect")
        params = _stealth_params(data_dir)
        if request.param:
            params[1][
                0
            ].stealth_js_instrument_settings = _default_surface_with_call_results()
        results = _collect_detection(params, _page_url(server, DETECTION_PAGE))
        assert results, "no stealth detection results collected"
        return results

    @pytest.fixture(scope="class")
    def legacy_results(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Dict:
        data_dir = tmp_path_factory.mktemp("legacy_detect")
        results = _collect_detection(
            _legacy_params(data_dir), _page_url(server, DETECTION_PAGE)
        )
        assert results, "no legacy detection results collected"
        return results

    def test_detectors_report_planted_tells(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """For the detectors that no instrument trips."""
        results = _collect_detection(
            _uninstrumented_params(tmp_path),
            _page_url(server, DETECTION_PAGE) + "?plant",
        )
        for key in (
            "no_global_leaks",
            "no_instrument_helpers_leaked",
            "function_arity_native",
        ):
            assert results[key] is False, key
            assert key + "_error" not in results, key

    @pytest.mark.parametrize(
        "req_id,key",
        [(r.req_id, r.result_key) for r in DETECTABILITY_REQUIREMENTS],
        ids=[r.req_id for r in DETECTABILITY_REQUIREMENTS],
    )
    def test_stealth_undetectable(
        self, stealth_results: Dict, req_id: str, key: str
    ) -> None:
        """Stealth must pass every detection vector (appear native)."""
        assert stealth_results.get(key) is True, (
            f"{req_id}: stealth is detectable via '{key}' "
            f"(page error: {stealth_results.get(key + '_error')})"
        )

    @pytest.mark.parametrize(
        "req_id,key",
        [(r.req_id, r.result_key) for r in _LEGACY_DETECTABLE],
        ids=[r.req_id for r in _LEGACY_DETECTABLE],
    )
    def test_legacy_detectable(
        self, legacy_results: Dict, req_id: str, key: str
    ) -> None:
        """Control: legacy must TRIP the reliable detection vectors.

        Proves the detection page actually works for each vector, so a stealth
        pass is meaningful rather than a no-op.
        """
        assert legacy_results.get(key) is not True, (
            f"{req_id}: legacy was NOT detected via '{key}' — the detection "
            f"page may be ineffective for this vector, weakening the stealth claim"
        )

    def test_stealth_records_js_calls(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Stealth must still actually capture JS API calls to the database."""
        data_dir = tmp_path_factory.mktemp("stealth_records")
        db_path = _run_page(
            _stealth_params(data_dir), _page_url(server, DETECTION_PAGE)
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT DISTINCT symbol, operation FROM javascript",
            as_tuple=True,
        )
        # The page calls canvas.getContext and reads window.localStorage.
        for expected in (
            ("HTMLCanvasElement.getContext", "call"),
            ("window.localStorage", "get"),
        ):
            assert expected in rows, f"{expected} not recorded; got {rows}"


# Sections of NATIVE_PARITY_PAGE; each key it reports is "<section>.<probe>".
NATIVE_PARITY_SECTIONS = [
    "hooks",
    "ctor",
    "construct",
    "errors",
    "serialization",
    "xrealm",
    "realm",
    "framehooks",
    "keyorder",
    pytest.param(
        "keyorder_hot",
        marks=pytest.mark.xfail(
            strict=True, reason="known tell: hot read of an accessor's name"
        ),
    ),
    "listeners",
]


# Firefox lists a window's lazily defined interface objects by
# Object.getOwnPropertyNames in the order they were first resolved, and creating
# a prototype or an instance resolves the interface for good (deleting it
# removes the name). Instrumenting a prototype therefore resolves its interface
# before any page script runs. These are the names a stealth crawl with the
# default surface resolves early. See "Known residual tells" in
# docs/developers/Stealth-Instrumentation.rst.
RESOLVED_BEFORE_PAGE_SCRIPT = {
    # The default surface (settings.ts) and the interfaces it inherits from.
    "AudioNode",
    "AudioBuffer",
    "DynamicsCompressorNode",
    "BiquadFilterNode",
    "AudioDestinationNode",
    "ScriptProcessorNode",
    "AudioWorkletNode",
    "Worklet",
    "GainNode",
    "AnalyserNode",
    "AudioScheduledSourceNode",
    "OscillatorNode",
    "BaseAudioContext",
    "OfflineAudioContext",
    "AudioContext",
    "RTCPeerConnection",
    "FontFaceSet",
    "FontFace",
    "ServiceWorkerContainer",
    "Element",
    "HTMLElement",
    "HTMLCanvasElement",
    "Storage",
    "Navigator",
    "CanvasRenderingContext2D",
    "WebGLRenderingContext",
    "WebGL2RenderingContext",
    "OffscreenCanvas",
    "OffscreenCanvasRenderingContext2D",
    "Screen",
}


@pytest.mark.usefixtures("xpi", "server")
class TestStealthNativeParity:
    """Differential detection: a probe page must observe identical values in a
    pristine Firefox and under the stealth instrument's bundled default surface.

    Unlike the D* rows, which encode one detector each, every observation the
    probe page makes is compared verbatim against the uninstrumented baseline.
    """

    @pytest.fixture(
        scope="class", params=[False, True], ids=["default", "call_results"]
    )
    def observations(
        self,
        request: pytest.FixtureRequest,
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
    ) -> Tuple[Dict, Dict]:
        url = _page_url(server, NATIVE_PARITY_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("parity_clean")), url
        )
        params = _stealth_params(tmp_path_factory.mktemp("parity_stealth"))
        if request.param:
            params[1][
                0
            ].stealth_js_instrument_settings = _default_surface_with_call_results()
        stealth = _collect_results(params, url)
        assert clean and stealth, "the parity probe did not report"
        return clean, stealth

    @pytest.mark.parametrize("section", NATIVE_PARITY_SECTIONS)
    def test_section_matches_uninstrumented(
        self, observations: Tuple[Dict, Dict], section: str
    ) -> None:
        clean, stealth = observations
        keys = sorted(
            k for k in clean.keys() | stealth.keys() if k.startswith(section + ".")
        )
        assert keys, f"the probe reported nothing for section {section!r}"
        diffs = {
            k: {"clean": clean.get(k), "stealth": stealth.get(k)}
            for k in keys
            if clean.get(k) != stealth.get(k)
        }
        assert not diffs, json.dumps(diffs, indent=1)

    def test_global_names_differ_only_by_early_resolved_interfaces(
        self, observations: Tuple[Dict, Dict]
    ) -> None:
        clean, stealth = (o["globals.at_first_script"].split(",") for o in observations)
        assert sorted(clean) == sorted(stealth)

        def without_early(names: List[str]) -> List[str]:
            return [n for n in names if n not in RESOLVED_BEFORE_PAGE_SCRIPT]

        assert without_early(clean) == without_early(stealth)


def _png_chunk_types(data_url: str) -> List[str]:
    prefix = "data:image/png;base64,"
    assert data_url.startswith(prefix), data_url[:40]
    png = base64.b64decode(data_url[len(prefix) :])
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    types, pos = [], 8
    while pos < len(png):
        length = int.from_bytes(png[pos : pos + 4], "big")
        types.append(png[pos + 4 : pos + 8].decode("latin-1"))
        pos += 12 + length  # length | type | data | crc
    return types


@pytest.mark.usefixtures("xpi", "server")
class TestStealthCanvasReadback:
    """Firefox's fingerprinting protection adds a ``deBG`` chunk after IDAT to
    a page's PNG readback, deterministic per session, site and image. A readback
    made with the extension's principal lacks it, which a page can detect."""

    def test_readback_runs_with_the_page_principal(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        data_dir = tmp_path_factory.mktemp("canvas_readback")
        results = _collect_results(
            _stealth_params(data_dir), _page_url(server, CANVAS_READBACK_PAGE)
        )
        recorded = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT COUNT(*) FROM javascript WHERE "
            "symbol = 'HTMLCanvasElement.toDataURL' AND func_name = 'canvas_readback'",
        )
        assert recorded[0][0] == 2, "the readbacks did not go through the instrument"
        assert results["first"] == results["second"]
        for data_url in (results["first"], results["second"]):
            types = _png_chunk_types(data_url)
            assert "deBG" in types[types.index("IDAT") + 1 :], (
                f"no deBG chunk after IDAT in {types}: either Firefox's "
                "fingerprinting protection is off, or the readback ran with "
                "the extension's principal"
            )


@pytest.mark.usefixtures("xpi", "server")
class TestStealthOffscreenCanvas:
    """The default surface records canvas use on ``OffscreenCanvas``, unnoticed."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, OFFSCREEN_CANVAS_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("offscreen_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("offscreen_stealth")
        stealth = _collect_results(_stealth_params(data_dir), url)
        assert clean and stealth
        # The PNG differs between sessions, see TestStealthCanvasReadback.
        pngs = [r.pop(key) for r in (clean, stealth) for key in ("first", "second")]
        assert stealth == clean
        assert pngs[2] == pngs[3]
        chunks = [_png_chunk_types(png) for png in pngs]
        assert "deBG" in chunks[0]
        assert chunks[2] == chunks[0]

        rows = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT symbol, operation, receiver FROM javascript "
            "WHERE symbol LIKE 'OffscreenCanvas%' ORDER BY id",
            as_tuple=True,
        )
        canvas, context = "OffscreenCanvas", "OffscreenCanvasRenderingContext2D"
        assert rows == [
            (f"{interface}.{member}", operation, interface)
            for interface, member, operation in (
                (canvas, "width", "set"),
                (canvas, "width", "get"),
                (canvas, "getContext", "call"),
                (context, "fillStyle", "set"),
                (context, "fillRect", "call"),
                (context, "font", "set"),
                (context, "fillText", "call"),
                (context, "measureText", "call"),
                (context, "getImageData", "call"),
                (canvas, "convertToBlob", "call"),
                (canvas, "convertToBlob", "call"),
                (canvas, "transferToImageBitmap", "call"),
                # On the canvas of transferControlToOffscreen.
                (canvas, "getContext", "call"),
                (context, "fillText", "call"),
                # The rejected call.
                (canvas, "convertToBlob", "call"),
            )
        ]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthRecordIntegrity:
    """Every instrumented call page script makes is recorded exactly once."""

    @pytest.fixture(scope="class")
    def db_path(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Path:
        return _run_page(
            _stealth_params(tmp_path_factory.mktemp("integrity")),
            _page_url(server, RECORD_INTEGRITY_PAGE),
        )

    @staticmethod
    def _todataurl_rows(db_path: Path, func_name: str) -> List[Any]:
        return db_utils.query_db(
            db_path,
            "SELECT document_url FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL' AND func_name = ?",
            (func_name,),
            as_tuple=True,
        )

    def test_call_made_while_the_instrument_reads_arguments(
        self, db_path: Path
    ) -> None:
        """A page getter run by the native getContext calls toDataURL."""
        assert len(self._todataurl_rows(db_path, "integrity_reentrant_caller")) == 1

    def test_dynamic_iframe_call_recorded_once(self, db_path: Path) -> None:
        """The about:blank child is instrumented when its window is created and
        keeps its members when its document loads; one row."""
        assert len(self._todataurl_rows(db_path, "integrity_iframe_caller")) == 1

    @pytest.mark.parametrize(
        "func_name,symbol",
        [
            ("integrity_coerced_user_agent", "window.navigator.userAgent"),
            ("integrity_coerced_cookie", "window.document.cookie"),
            ("integrity_coerced_canvas", "HTMLCanvasElement.toDataURL"),
            ("integrity_coerced_screen", "window.screen.height"),
        ],
    )
    def test_call_made_by_a_native_during_argument_conversion(
        self, db_path: Path, func_name: str, symbol: str
    ) -> None:
        """Storage.setItem converts its argument by calling the instrumented
        getter or method the page installed as its toString / @@toPrimitive."""
        rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ? AND func_name = ?",
            (symbol, func_name),
        )
        assert rows[0][0] == 1

    def test_member_called_again_by_the_native(self, db_path: Path) -> None:
        """In a child frame, setItem is reached once by the page and once by
        the native converting its argument."""
        rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = 'Storage.setItem' "
            "AND func_name = 'integrity_nested_same_member'",
        )
        assert rows[0][0] == 2

    def test_reused_window_call_recorded_once(self, db_path: Path) -> None:
        """A srcdoc document reuses the window its parent instrumented."""
        assert len(self._todataurl_rows(db_path, "integrity_srcdoc_caller")) == 1

    @staticmethod
    def _rows(db_path: Path, func_name: str, symbol: str) -> List[Any]:
        return db_utils.query_db(
            db_path,
            "SELECT operation, arguments FROM javascript "
            "WHERE func_name LIKE ? AND symbol = ? ORDER BY id",
            (func_name + "%", symbol),
            as_tuple=True,
        )

    @pytest.mark.parametrize(
        "func_name,symbol,arguments",
        [
            (
                "integrity_hidden_setitem",
                "Storage.setItem",
                '["integrity_hidden","secret"]',
            ),
            (
                "integrity_hidden_filltext",
                "CanvasRenderingContext2D.fillText",
                '["INTEGRITY_HIDDEN_TEXT",1,2]',
            ),
        ],
    )
    def test_call_hidden_behind_a_deleted_member(
        self, db_path: Path, func_name: str, symbol: str, arguments: str
    ) -> None:
        """The page deletes the installed member and has a native call a bound
        copy of it while converting an argument."""
        rows = self._rows(db_path, func_name, symbol)
        assert ("call", arguments) in rows, rows
        assert len(rows) == 2, rows

    def test_get_hidden_behind_a_deleted_accessor(self, db_path: Path) -> None:
        """The cookie setter converts the document by calling the deleted
        cookie getter, installed as the document's toString."""
        rows = self._rows(db_path, "integrity_hidden_cookie", "window.document.cookie")
        assert sorted(op for op, _ in rows) == ["get", "set"], rows

    @pytest.mark.parametrize(
        "func_name,symbol,arguments",
        [
            (
                "integrity_symbol_arg",
                "HTMLCanvasElement.toDataURL",
                '["image/png","Symbol(s)"]',
            ),
            (
                "integrity_bigint_arg",
                "HTMLCanvasElement.toDataURL",
                '["image/png","1n"]',
            ),
            ("integrity_revoked_proxy_arg", "Storage.setItem", None),
            (
                "integrity_proxy_arg",
                "Storage.getItem",
                '["integrity_proxy","\\"[object Proxy]\\"","\\"[object Proxy]\\""]',
            ),
            ("integrity_cyclic_arg", "Storage.setItem", None),
        ],
    )
    def test_call_with_an_uncloneable_argument(
        self, db_path: Path, func_name: str, symbol: str, arguments: Optional[str]
    ) -> None:
        """An argument that structured cloning or JSON cannot carry does not
        cost the record."""
        rows = self._rows(db_path, func_name, symbol)
        assert len(rows) == 1, rows
        if arguments is not None:
            assert rows[0][1] == arguments

    def test_oversized_argument_is_truncated(self, db_path: Path) -> None:
        """The page chooses how much an argument costs to record."""
        rows = self._rows(db_path, "integrity_oversized_arg", "Storage.getItem")
        assert len(rows) == 1, rows
        assert rows[0][1].endswith('\\"TRUNCATED\\"]"]'), rows[0][1][-80:]
        assert len(rows[0][1]) < 2000

    def test_primitive_after_a_truncated_argument_is_kept(self, db_path: Path) -> None:
        """A large argument spends the value budget; later primitives are still
        recorded."""
        rows = self._rows(db_path, "integrity_budget_spent_arg", "Storage.getItem")
        assert len(rows) == 1, rows
        assert rows[0][1].endswith(',7,"after"]'), rows[0][1][-80:]

    def test_long_string_argument_is_truncated(self, db_path: Path) -> None:
        rows = self._rows(db_path, "integrity_long_string_arg", "Storage.getItem")
        assert len(rows) == 1, rows
        assert rows[0][1].endswith('TRUNCATED"]'), rows[0][1][-80:]
        assert len(rows[0][1]) < 100_000

    def test_typed_array_argument_is_previewed(self, db_path: Path) -> None:
        """Recording a 10 MB typed array reads a capped prefix of it."""
        rows = self._rows(db_path, "integrity_typed_array_arg", "Storage.getItem")
        assert len(rows) == 2, rows
        assert rows[0][1].endswith('\\"TRUNCATED\\"}"]'), rows[0][1][-80:]
        assert len(rows[0][1]) < 2000
        elapsed_ms = json.loads(rows[1][1])[1]
        assert float(elapsed_ms) < 100, elapsed_ms

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "SpiderMonkey names the page variable only when the caller frame is "
            "innermost (DecompileExpressionFromStack); any JS wrapper adds a "
            "frame. See docs: Known residual tells."
        ),
    )
    def test_conversion_error_message(self, db_path: Path) -> None:
        """A failed argument conversion reads as in an uninstrumented Firefox.

        Fails today (stealth reads "can't convert Proxy to string"); an
        unexpected pass means the residual tell is gone and the docs need
        updating.
        """
        rows = self._rows(db_path, "integrity_proxy_message", "Storage.getItem")
        assert rows == [
            ("call", '["integrity_px_message","can\'t convert px to string"]')
        ], rows

    @pytest.mark.parametrize(
        "argument,script",
        [
            ("integrity_tracker_mozext", "stealth_attribution_tracker.js?tag=mozext"),
            (
                "integrity_tracker_resource",
                "stealth_attribution_tracker.js?tag=resource",
            ),
            ("integrity_named", "stealth_record_integrity.html"),
        ],
    )
    def test_extension_scheme_in_page_frame_keeps_attribution(
        self, db_path: Path, argument: str, script: str
    ) -> None:
        """A page cannot drop its own frames by naming an extension scheme in
        its script URL or function name."""
        rows = db_utils.query_db(
            db_path,
            "SELECT script_url FROM javascript "
            "WHERE symbol = 'Storage.getItem' AND arguments = ?",
            (f'["{argument}"]',),
            as_tuple=True,
        )
        assert len(rows) == 1, rows
        assert script in rows[0][0], rows

    def test_send_beacon_not_instrumented(self, db_path: Path) -> None:
        rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol LIKE '%sendBeacon'",
        )
        assert rows[0][0] == 0

    def test_inherited_html_element_members_not_instrumented(
        self, db_path: Path
    ) -> None:
        """The default canvas entry covers HTMLCanvasElement's own members only,
        not hot HTMLElement accessors such as ``hidden``."""
        rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol LIKE '%.hidden'",
        )
        assert rows[0][0] == 0

    def test_cap_and_ordinal_are_per_document(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """As under legacy, each document has its own 500 records per script
        and symbol and its own ordinal, also one that reuses the window of its
        frame's initial about:blank."""
        db_path = _run_page(
            _stealth_params(tmp_path_factory.mktemp("cap")),
            _page_url(server, "/stealth_cap.html"),
        )
        ordinals: Dict[str, List[int]] = {}
        for url, ordinal in db_utils.query_db(
            db_path,
            "SELECT document_url, page_scoped_event_ordinal FROM javascript "
            "WHERE symbol = 'window.navigator.userAgent' "
            "AND script_url LIKE '%/stealth_cap_shared.js'",
            as_tuple=True,
        ):
            ordinals.setdefault(url.rsplit("/", 1)[-1], []).append(ordinal)
        counts = {document: len(o) for document, o in ordinals.items()}
        assert counts == {
            "stealth_cap.html": 500,
            "about:blank": 300,
            "stealth_cap_child.html": 300,
        }, counts
        assert sorted(ordinals["stealth_cap_child.html"]) == list(range(300))


@pytest.mark.usefixtures("xpi", "server")
class TestStealthOverflowErrors:
    """An instrumented call that fails near the stack limit throws an error of
    the page's realm, never one of the instrument's sandboxes."""

    def test_no_foreign_error_reaches_the_page(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        results = _collect_results(
            _stealth_params(tmp_path_factory.mktemp("overflow")),
            _page_url(server, "/stealth_overflow.html"),
        )
        assert results["caught"] > 0, results
        assert results["foreign"] == 0, results


@pytest.mark.usefixtures("xpi", "server")
class TestStealthPopup:
    """An about:blank popup keeps working, and keeps being recorded, after its
    opener has navigated away (with and without the bfcache)."""

    POPUP_SYMBOLS = {
        "window.navigator.userAgent",
        "window.navigator.webdriver",
        "window.document.cookie",
        "Storage.getItem",
        "HTMLCanvasElement.toDataURL",
        "window.screen.width",
    }

    @staticmethod
    def _sample(
        params: Tuple[ManagerParams, List[BrowserParams]], url: str
    ) -> Tuple[Dict, Path]:
        params[1][0].prefs["dom.disable_open_during_load"] = False
        return _collect_results(params, url), (
            params[0].data_directory / "crawl-data.sqlite"
        )

    @pytest.mark.parametrize("query", ["", "?nobf"], ids=["bfcache", "no_bfcache"])
    def test_popup_outlives_its_opener(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
        query: str,
    ) -> None:
        url = _page_url(server, POPUP_PAGE) + query
        clean, _ = self._sample(
            _uninstrumented_params(tmp_path_factory.mktemp("popup_clean")), url
        )
        stealth, db_path = self._sample(
            _stealth_params(tmp_path_factory.mktemp("popup_stealth")), url
        )
        assert clean and not any(v.startswith("THROW") for v in clean.values())
        assert stealth == {**clean, "webdriver": "false"}
        symbols = {
            symbol
            for (symbol,) in db_utils.query_db(
                db_path,
                "SELECT DISTINCT symbol FROM javascript "
                # document.write gave the popup's document its opener's URL.
                "WHERE func_name LIKE 'popup_sample%' AND frame_id = 0",
                as_tuple=True,
            )
        }
        assert self.POPUP_SYMBOLS <= symbols, symbols


@pytest.mark.usefixtures("xpi", "server")
class TestStealthFrameOwnership:
    """A frame keeps working after the frame that reached it is removed, keeps
    its members when a same-origin document reuses its window, and is
    instrumented in blob:, data: and opaque-origin documents."""

    OWN_DOCUMENTS = {
        "blob_after": "blob:",
        "data_frame": "data:",
        "sandboxed_srcdoc": "about:srcdoc",
        "blob_popup": "blob:",
        "reuse": "/stealth_frame_ownership_child.html?reuse",
    }

    @pytest.fixture(scope="class")
    def observations(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Tuple[Dict, Dict, Path]:
        url = _page_url(server, FRAME_OWNERSHIP_PAGE)
        runs = []
        for name, make in (
            ("clean", _uninstrumented_params),
            ("stealth", _stealth_params),
        ):
            params = make(tmp_path_factory.mktemp("ownership_" + name))
            params[1][0].prefs["dom.disable_open_during_load"] = False
            runs.append((_collect_results(params, url), params[0].data_directory))
        (clean, _), (stealth, data_dir) = runs
        assert clean and stealth, "the ownership probe did not report"
        return clean, stealth, data_dir / "crawl-data.sqlite"

    def test_page_observes_an_uninstrumented_firefox(
        self, observations: Tuple[Dict, Dict, Path]
    ) -> None:
        clean, stealth, _ = observations
        webdriver = {k for k in clean if k.startswith("webdriver.")}
        assert webdriver and all(clean[k] == "true" for k in webdriver)
        assert stealth == {**clean, **{k: "false" for k in webdriver}}

    @pytest.mark.parametrize("tag,document", OWN_DOCUMENTS.items())
    def test_recorded_under_its_own_document(
        self, observations: Tuple[Dict, Dict, Path], tag: str, document: str
    ) -> None:
        rows = db_utils.query_db(
            observations[2],
            "SELECT document_url FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL' AND arguments = ?",
            (f'["image/png","ownership_{tag}"]',),
            as_tuple=True,
        )
        assert len(rows) == 1, rows
        url = rows[0][0]
        assert url.startswith(document) or url.endswith(document), url


@pytest.mark.usefixtures("xpi", "server")
class TestStealthDeadRealm:
    """Members taken from a frame or popup behave like Firefox's own after that
    window is removed, navigated away or closed, and their calls are recorded
    under the document they belong to."""

    DOCUMENTS = {
        "blank_removed": "about:blank",
        "blank_removed_now": "about:blank",
        "loaded_removed": "/stealth_frame_ownership_child.html?dead_loaded",
        "unread": "/shared/test_image.png?dead_unread_pushed",
        "navigated": "/stealth_frame_ownership_child.html?dead_nav_a",
        "navigated_xsite": "/stealth_frame_ownership_child.html?dead_xnav_a",
        "popup_closed": "/stealth_frame_ownership_child.html?dead_popup",
    }

    @pytest.fixture(scope="class")
    def observations(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Tuple[Dict, Dict, Path]:
        url = _page_url(server, DEAD_REALM_PAGE)
        runs = []
        for name, make in (
            ("clean", _uninstrumented_params),
            ("stealth", _stealth_params),
        ):
            params = make(tmp_path_factory.mktemp("dead_realm_" + name))
            params[1][0].prefs["dom.disable_open_during_load"] = False
            results = _collect_results(params, url, ExposeWindowNuking(DEAD_REALM_PAGE))
            runs.append((results, params[0].data_directory))
        (clean, _), (stealth, data_dir) = runs
        assert clean and stealth, "the dead-realm probe did not report"
        return clean, stealth, data_dir / "crawl-data.sqlite"

    def test_page_observes_an_uninstrumented_firefox(
        self, observations: Tuple[Dict, Dict, Path]
    ) -> None:
        clean, stealth, _ = observations
        assert stealth == clean

    @pytest.mark.parametrize("tag,document", DOCUMENTS.items())
    def test_recorded_under_its_own_document(
        self, observations: Tuple[Dict, Dict, Path], tag: str, document: str
    ) -> None:
        rows = db_utils.query_db(
            observations[2],
            "SELECT document_url, tab_id, top_level_url FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL' AND arguments = ?",
            (f'["image/png","dead_{tag}"]',),
            as_tuple=True,
        )
        assert len(rows) == 1, rows
        url, tab_id, top_level_url = rows[0]
        assert url == document or url.endswith(document), url
        if tag != "popup_closed":
            assert top_level_url.endswith(DEAD_REALM_PAGE)
            top_tabs = db_utils.query_db(
                observations[2],
                "SELECT DISTINCT tab_id FROM javascript WHERE document_url LIKE ?",
                ("%" + DEAD_REALM_PAGE,),
                as_tuple=True,
            )
            assert top_tabs == [(tab_id,)], (top_tabs, tab_id)

    @pytest.mark.parametrize("marker", ["dead_xsite_pagehide", "dead_xsite_at_load"])
    def test_recorded_after_a_cross_site_navigation(
        self, observations: Tuple[Dict, Dict, Path], marker: str
    ) -> None:
        """The old document's process no longer hosts its frame: its pagehide
        and later calls on its members are still recorded, in the live tab."""
        rows = db_utils.query_db(
            observations[2],
            "SELECT document_url, tab_id FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL' AND arguments = ?",
            (f'["image/png","{marker}"]',),
            as_tuple=True,
        )
        assert len(rows) == 1, rows
        url, tab_id = rows[0]
        assert url.endswith("?dead_xnav_a"), url
        top_tabs = db_utils.query_db(
            observations[2],
            "SELECT DISTINCT tab_id FROM javascript WHERE document_url LIKE ?",
            ("%" + DEAD_REALM_PAGE,),
            as_tuple=True,
        )
        assert top_tabs == [(tab_id,)], (top_tabs, tab_id)


@pytest.mark.usefixtures("xpi", "server")
def test_stealth_top_level_url_after_a_cross_site_navigation(
    tmp_path: Path, server: ServerUrls
) -> None:
    """The page and its frame record calls while the tab leaves for another site."""
    url = f"{server.base}/js_instrument/record_while_leaving.html"
    params = _stealth_params(tmp_path)
    provider = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
    with TaskManager(*params, provider, None) as manager:
        manager.get(url + "?leave", sleep=3)
    rows = db_utils.query_db(
        tmp_path / "crawl-data.sqlite",
        "SELECT DISTINCT frame_id != 0, top_level_url FROM javascript "
        "WHERE document_url LIKE '%/record_while_leaving.html%'",
        as_tuple=True,
    )
    assert set(rows) == {(0, url + "?pushed"), (1, url + "?pushed")}


@pytest.mark.usefixtures("xpi", "server")
class TestStealthHostObjects:
    """The contents of host objects such as PluginArray are recorded
    without running page code."""

    @pytest.fixture(scope="class")
    def run(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Tuple[Dict, Dict[str, Tuple[str, str]]]:
        params = _stealth_params(tmp_path_factory.mktemp("host_objects"))
        results = _collect_results(params, _page_url(server, HOST_OBJECTS_PAGE))
        rows = db_utils.query_db(
            params[0].data_directory / "crawl-data.sqlite",
            "SELECT func_name, value, arguments FROM javascript "
            "WHERE func_name LIKE 'host_%'",
            as_tuple=True,
        )
        assert len({r[0] for r in rows}) == len(rows) == 7, rows
        return results, {name: (value, args) for name, value, args in rows}

    def test_no_page_code_runs(self, run: Tuple[Dict, Dict]) -> None:
        assert run[0]["control"] == ["sdp", "item", "href"]
        assert run[0]["ran"] == []

    def test_url(self, run: Tuple[Dict, Dict]) -> None:
        args = json.loads(run[1]["host_url"][1])
        assert [json.loads(arg) for arg in args[1:]] == [
            {"href": "https://example.com/a/x.js?q#f"},
            {"href": "https://example.com/sub"},
        ]

    def test_trusted_script_url(self, run: Tuple[Dict, Dict]) -> None:
        args = json.loads(run[1]["host_trusted"][1])
        assert json.loads(args[1]) == {"href": "trusted.js"}

    def test_session_description(self, run: Tuple[Dict, Dict]) -> None:
        results, rows = run
        recorded = json.loads(rows["host_description"][0])
        assert recorded["type"] == results["type"] == "offer"
        # Candidates may have been gathered since the page's own read.
        assert recorded["sdp"].splitlines()[:2] == results["sdp"].splitlines()[:2]
        assert "m=application" in recorded["sdp"]

    def test_plugins(self, run: Tuple[Dict, Dict]) -> None:
        results, rows = run
        assert results["plugins"]
        assert json.loads(rows["host_plugins"][0]) == results["plugins"]

    def test_exhausted_budget_is_marked(self, run: Tuple[Dict, Dict]) -> None:
        """An empty or short list would claim the browser has fewer plugins."""
        results, rows = run
        for func, complete in (("host_no_budget", 0), ("host_low_budget", 1)):
            plugins = json.loads(json.loads(rows[func][1])[2])
            assert plugins == results["plugins"][:complete] + ["TRUNCATED"], func

    def test_invented_brand(self, run: Tuple[Dict, Dict]) -> None:
        args = json.loads(run[1]["host_invented"][1])
        assert args == ["image/png", '"[object PluginArray]"']


@pytest.mark.usefixtures("xpi", "server")
class TestStealthClosedTab:
    """Calls made after their tab closed keep its attribution."""

    @pytest.fixture(scope="class")
    def rows(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Dict[str, Tuple]:
        params = _stealth_params(tmp_path_factory.mktemp("tab_closed"))
        params[1][0].prefs["dom.disable_open_during_load"] = False
        assert _collect_results(params, _page_url(server, TAB_CLOSED_PAGE))
        rows = db_utils.query_db(
            params[0].data_directory / "crawl-data.sqlite",
            "SELECT arguments, window_id, tab_id, frame_id, top_level_url "
            "FROM javascript WHERE symbol = 'HTMLCanvasElement.toDataURL'",
            as_tuple=True,
        )
        return {json.loads(row[0])[1]: tuple(row[1:]) for row in rows}

    @pytest.mark.parametrize("realm", ["popup", "frame"])
    def test_attribution_survives(self, rows: Dict[str, Tuple], realm: str) -> None:
        before = rows[f"ownership_closed_{realm}"]
        window_id, tab_id, frame_id, top_level_url = before
        assert window_id and tab_id
        assert (frame_id != 0) == (realm == "frame")
        assert top_level_url.endswith("?closed_popup")
        assert rows[f"after_{realm}"] == before

    @pytest.mark.parametrize("label", ["pagehide", "after_silent"])
    def test_first_record_while_or_after_closing(
        self, rows: Dict[str, Tuple], label: str
    ) -> None:
        window_id, tab_id, frame_id, top_level_url = rows[label]
        assert window_id and tab_id
        assert tab_id != rows["after_popup"][1]
        assert (frame_id, top_level_url) == (0, "about:blank")
        frame = rows[f"{label}_frame"]
        assert frame[2] != 0
        assert frame[:2] + frame[3:] == (window_id, tab_id, top_level_url)


@pytest.mark.usefixtures("xpi", "server")
def test_stealth_columns_of_an_unknown_window_are_null(
    tmp_path: Path, server: ServerUrls
) -> None:
    db_path = tmp_path / "crawl-data.sqlite"
    with TaskManager(
        *_stealth_params(tmp_path), SQLiteStorageProvider(db_path), None
    ) as manager:
        # Without records of its own, by which the window would be known
        cs = CommandSequence(_page_url(server, "/recursive_iframes/child1b.html"))
        cs.get()
        cs.append_command(CallInForgottenWindow())
        manager.execute_command_sequence(cs)
    assert db_utils.query_db(
        db_path,
        "SELECT symbol, frame_id, tab_id, window_id, incognito FROM javascript",
        as_tuple=True,
    ) == [("HTMLCanvasElement.toDataURL", None, None, None, None)]


class TestStealthBrowserPages:
    """Firefox's own error pages and PDF viewer are not site activity."""

    @pytest.mark.parametrize("page", [ERROR_FRAME_PAGE, PDF_FRAME_PAGE])
    def test_frame_is_not_recorded(
        self, tmp_path: Path, server: ServerUrls, page: str
    ) -> None:
        db_path = _run_page(_stealth_params(tmp_path), _page_url(server, page))
        urls = {
            url
            for (url,) in db_utils.query_db(
                db_path, "SELECT document_url FROM javascript", as_tuple=True
            )
        }
        assert urls == {_page_url(server, page)}

    def test_failed_visit_records_nothing(self, tmp_path: Path) -> None:
        db_path = _run_page(_stealth_params(tmp_path), "http://openwpm-test.invalid/")
        statuses = db_utils.query_db(
            db_path,
            "SELECT command_status FROM crawl_history WHERE command = 'GetCommand'",
            as_tuple=True,
        )
        assert statuses == [("neterror",)]
        assert not db_utils.query_db(
            db_path, "SELECT document_url, script_url FROM javascript", as_tuple=True
        )

    def test_https_only_error_is_not_instrumented(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """Its script uses nothing the default surface records, hence the log."""
        params = _stealth_params(tmp_path)
        params[1][0].prefs.update(
            {
                "dom.security.https_only_mode": True,
                "network.dns.localDomains": "insecure.test",
                "extensions.openwpm.stealthVerbose": True,
            }
        )
        _run_page(params, f"http://insecure.test:{server.port}/test_pages{COOKIE_PAGE}")
        log = params[0].log_path.read_text()
        assert re.search(r"realm observed .*url=about:httpsonlyerror", log)
        assert "realm instrumented url=about:httpsonlyerror" not in log


class DescribeHostileErrors(BaseCommand):
    """Have the privileged code describe what a page can throw.

    Called directly: no page is known to get its own object thrown into the
    instrument.
    """

    def __init__(self, out: Path) -> None:
        self.out = out

    def __repr__(self) -> str:
        return "DescribeHostileErrors"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        with webdriver.context(webdriver.CONTEXT_CHROME):
            result = webdriver.execute_script(r"""
                const { describeError, reportError } = ChromeUtils.importESModule(
                  "resource://openwpm/privileged/stealthInstrument/OpenWPMStealthChild.sys.mjs");
                const page = Cu.Sandbox("https://hostile.example");
                const thrown = Cu.evalInSandbox(`
                  var ran = [];
                  const run = (name) => function () { ran.push(name); return name; };
                  const hostile = (object) => {
                    for (const key of ["name", "message", "stack", "constructor", Symbol.toStringTag])
                      Object.defineProperty(object, key, { get: run("get " + String(key)) });
                    for (const key of ["toString", "toSource", "valueOf", "toJSON", Symbol.toPrimitive])
                      Object.defineProperty(object, key, { value: run(String(key)) });
                    return object;
                  };
                  const traps = new Proxy({}, {
                    get: (_, trap) => (...args) => { ran.push(trap); return Reflect[trap](...args); },
                  });
                  class Subclass extends Error {}
                  hostile(Subclass.prototype);
                  ({
                    plain: new TypeError("plain"),
                    long: new Error("x".repeat(1e6)),
                    getters: hostile(new Error("hidden")),
                    subclass: new Subclass("subclass"),
                    proxy: new Proxy(new Error("proxy"), traps),
                    object: hostile({}),
                    function: hostile(function () {}),
                    symbol: Symbol("s"),
                    undefined,
                  })`, page);
                const texts = {};
                for (const key of Object.keys(thrown.wrappedJSObject)) {
                  // As the instrument can hold it: waived or not.
                  const waived = thrown.wrappedJSObject[key];
                  const describe = (error) => Object.values(describeError(error)).join("|");
                  texts[key] = describe(waived);
                  if (describe(Cu.unwaiveXrays(waived)) !== texts[key]) {
                    texts[key] = "differs without the waiver";
                  }
                }
                const ran = [...page.ran];
                String(thrown.wrappedJSObject.object);
                const gone = Cu.Sandbox("https://hostile.example");
                const dead = Cu.evalInSandbox("new Error('dead')", gone);
                Cu.nukeSandbox(gone);
                reportError(0, "of a dead object", dead);
                return { texts, ran, control: page.ran.slice(ran.length).join() };
                """)
        self.out.write_text(json.dumps(result))


@pytest.mark.usefixtures("xpi", "server")
class TestStealthErrorReports:
    """The instrument's errors reach openwpm.log; the default surface logs none
    about members a document cannot have."""

    def test_insecure_context(self, tmp_path: Path, server: ServerUrls) -> None:
        """AudioWorkletNode exists in secure contexts only."""
        params = _stealth_params(tmp_path)
        params[1][0].prefs["network.dns.localDomains"] = "insecure.test"
        db_path = _run_page(
            params, f"http://insecure.test:{server.port}/test_pages{COOKIE_PAGE}"
        )
        assert db_utils.get_javascript_entries(db_path)
        assert "was undefined" not in params[0].log_path.read_text()

    def test_missing_object_is_reported_in_a_secure_context(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        params = _stealth_params(tmp_path)
        entry = {**ATTRIBUTION_STEALTH_SETTINGS[0], "object": "NoSuchInterface"}
        params[1][0].stealth_js_instrument_settings = [entry]
        _run_page(params, _page_url(server, COOKIE_PAGE))
        assert "Object NoSuchInterface was undefined" in params[0].log_path.read_text()

    @staticmethod
    def _reports(params: Tuple[ManagerParams, List[BrowserParams]]) -> List[str]:
        log = params[0].log_path.read_text()
        return [line for line in log.splitlines() if "OpenWPM stealth: " in line]

    def test_repeated_error_is_reported_once(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """Though its stack ends in another page frame for each of 25 frames."""
        params = _stealth_params(tmp_path)
        entry = {**ATTRIBUTION_STEALTH_SETTINGS[0], "object": "NoSuchInterface"}
        params[1][0].stealth_js_instrument_settings = [entry]
        _run_page(params, _page_url(server, FRAME_POSITIONS_PAGE))
        (report,) = self._reports(params)
        assert "Object NoSuchInterface was undefined" in report
        assert "realm.js" in report

    def test_reports_are_limited(self, tmp_path: Path, server: ServerUrls) -> None:
        """Per tab, so the page's frame adds none."""
        params = _stealth_params(tmp_path)
        params[1][0].stealth_js_instrument_settings = [
            {
                **ATTRIBUTION_STEALTH_SETTINGS[0],
                "object": "NoSuchInterface",
                "instrumentedName": f"{i}" + "x" * 5000,
            }
            for i in range(30)
        ]
        _run_page(params, _page_url(server, IMAGE_FRAME_PAGE))
        reports = self._reports(params)
        assert len(reports) == 21
        assert "no further errors" in reports[-1]
        assert max(map(len, reports)) < 1300

    def test_describing_an_error_runs_no_page_code(self, tmp_path: Path) -> None:
        params = _stealth_params(tmp_path)
        out = tmp_path / "described.json"
        manager = TaskManager(
            *params, SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"), None
        )
        cs = CommandSequence("about:blank")
        cs.append_command(DescribeHostileErrors(out))
        manager.execute_command_sequence(cs)
        manager.close()
        result = json.loads(out.read_text())
        assert result["ran"] == []
        assert result["control"] == "Symbol(Symbol.toPrimitive)"
        assert (
            "OpenWPM stealth: of a dead object: [unreadable error]"
            in params[0].log_path.read_text()
        )
        texts = result["texts"]
        assert texts.pop("plain").startswith("TypeError: plain|")
        assert len(texts.pop("long")) < 2100
        for name in ("getters", "subclass"):
            assert texts.pop(name).startswith("Error: ")
        assert texts == {
            "proxy": "[object Proxy]|",
            "object": "[object Object]|",
            "function": "[object Function]|",
            "symbol": "Symbol(s)|",
            "undefined": "undefined|",
        }

    def test_inaccessible_object_does_not_stop_later_entries(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """Reading localStorage throws a SecurityError in a sandboxed frame."""
        params = _stealth_params(tmp_path)
        params[1][0].prefs["network.dns.localDomains"] = "insecure.test"
        canvas = ATTRIBUTION_STEALTH_SETTINGS[0]
        params[1][0].stealth_js_instrument_settings = [
            {**canvas, "object": "localStorage", "instrumentedName": "localStorage"},
            canvas,
        ]
        db_path = _run_page(
            params,
            f"http://insecure.test:{server.port}/test_pages{SANDBOXED_FRAME_PAGE}",
        )
        assert _todataurl_count(db_path) == 1

    def test_image_document(self, tmp_path: Path, server: ServerUrls) -> None:
        """An image document has one more prototype than an HTML document."""
        params = _stealth_params(tmp_path)
        db_path = _run_page(params, _page_url(server, IMAGE_FRAME_PAGE))
        rows = db_utils.query_db(
            db_path,
            "SELECT document_url FROM javascript "
            "WHERE symbol = 'window.document.cookie'",
            as_tuple=True,
        )
        assert [url.rpartition("/")[2] for (url,) in rows] == ["test_image.png"]
        assert "instruments no member" not in params[0].log_path.read_text()


@pytest.mark.usefixtures("xpi", "server")
class TestStealthFirstLoad:
    """A popup's and a frame's initial about:blank, which no content script
    runs in, are instrumented before the opener's next statement, and keep
    their members when their same-origin document loads."""

    @pytest.fixture(scope="class")
    def observations(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Tuple[Dict, Dict, Path]:
        url = _page_url(server, FIRST_LOAD_PAGE)
        runs = []
        for name, make in (
            ("clean", _uninstrumented_params),
            ("stealth", _stealth_params),
        ):
            params = make(tmp_path_factory.mktemp("first_load_" + name))
            params[1][0].prefs["dom.disable_open_during_load"] = False
            runs.append((_collect_results(params, url), params[0].data_directory))
        (clean, _), (stealth, data_dir) = runs
        assert clean and stealth, "the first-load probe did not report"
        return clean, stealth, data_dir / "crawl-data.sqlite"

    def test_page_observes_an_uninstrumented_firefox(
        self, observations: Tuple[Dict, Dict, Path]
    ) -> None:
        clean, stealth, _ = observations
        webdriver = {k for k in clean if k.startswith("webdriver.")}
        assert webdriver and all(clean[k] == "true" for k in webdriver)
        assert clean["frame.same_getter"] == clean["popup.same_getter"] == "true"
        assert stealth == {**clean, **{k: "false" for k in webdriver}}

    @pytest.mark.parametrize(
        "marker,document",
        [
            ("first_load_popup", "about:blank"),
            ("first_load_frame", "about:blank"),
            ("ownership_first_load_popup", "child.html?first_load_popup"),
            ("ownership_first_load_frame", "child.html?first_load_frame"),
        ],
    )
    def test_recorded_under_its_own_document(
        self, observations: Tuple[Dict, Dict, Path], marker: str, document: str
    ) -> None:
        rows = db_utils.query_db(
            observations[2],
            "SELECT document_url FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL' AND arguments = ?",
            (f'["image/png","{marker}"]',),
            as_tuple=True,
        )
        assert len(rows) == 1 and rows[0][0].endswith(document), rows


# --------------------------------------------------------------------------- #
# Disruptability requirements (X*)
# --------------------------------------------------------------------------- #
def _todataurl_count(db_path: Path) -> int:
    rows = db_utils.query_db(
        db_path,
        "SELECT COUNT(*) FROM javascript WHERE symbol LIKE ?",
        ("%toDataURL%",),
    )
    return rows[0][0]


def _forged_count(db_path: Path) -> int:
    """Count rows bearing the symbol the forgery page tries to inject."""
    rows = db_utils.query_db(
        db_path,
        "SELECT COUNT(*) FROM javascript WHERE symbol = ?",
        ("FORGED.injectedByPage",),
    )
    return rows[0][0]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthDisruption:
    """X* — a hostile page must not be able to drop or forge records.

    Spec: the "Disruptability requirements" section (X1-X3) of
    ``docs/developers/Stealth-Requirements.rst`` (suppression / forgery /
    dynamic-iframe attribution) and the "Attribution requirement" (A1). Why the
    off-DOM channel does — and does not — buy tamper resistance is argued under
    "Disruptability: what the off-DOM channel does and does not buy" (the
    ``stealth-disruptability`` ref) in
    ``docs/developers/Stealth-Instrumentation.rst``.
    """

    def test_x1_legacy_channel_can_be_suppressed(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """X1 control: under legacy, neutering document.dispatchEvent drops records.

        Demonstrates the attack is real before asserting stealth resists it.
        """
        data_dir = tmp_path_factory.mktemp("x1_legacy")
        db_path = _run_page(_legacy_params(data_dir), _page_url(server, SUPPRESS_PAGE))
        assert _todataurl_count(db_path) == 0, (
            "X1: legacy still recorded toDataURL calls after the page neutered "
            "document.dispatchEvent — the suppression control is ineffective"
        )

    def test_x1_stealth_channel_resists_suppression(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """X1: under stealth, the same attack must NOT drop records."""
        data_dir = tmp_path_factory.mktemp("x1_stealth")
        db_path = _run_page(_stealth_params(data_dir), _page_url(server, SUPPRESS_PAGE))
        assert _todataurl_count(db_path) > 0, (
            "X1: stealth lost toDataURL records after the page neutered "
            "document.dispatchEvent — privileged messaging is not isolating delivery"
        )

    def test_x2_legacy_channel_can_be_forged(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """X2 control: under legacy, a page can inject a forged record.

        The page learns the secret DOM event id from a real dispatch and emits
        its own ``CustomEvent`` with that id, writing a fabricated row.
        """
        data_dir = tmp_path_factory.mktemp("x2_legacy")
        db_path = _run_page(_legacy_params(data_dir), _page_url(server, FORGE_PAGE))
        assert _forged_count(db_path) > 0, (
            "X2: legacy did NOT accept the forged record — the forgery control "
            "is ineffective, so a stealth pass would be meaningless"
        )

    def test_x2_stealth_channel_rejects_forgery(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """X2: under stealth, the same forgery must NOT enter the database."""
        data_dir = tmp_path_factory.mktemp("x2_stealth")
        db_path = _run_page(_stealth_params(data_dir), _page_url(server, FORGE_PAGE))
        assert _forged_count(db_path) == 0, (
            "X2: stealth accepted a forged record — a page-reachable channel "
            "into the dataset exists"
        )

    def test_attribution_stealth_records_page_script_and_clean_stack(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Stealth must attribute records to the page script with a clean stack.

        Guards the ``instrument.ts`` call_stack fix: the recorded toDataURL row
        must be attributed to this page's script (``script_url``) and its
        ``call_stack`` must contain only page frames, never ``moz-extension://``.

        Uses a custom ``stealth_js_instrument_settings`` that sets
        ``logCallStack: True`` for the canvas object. The bundled default leaves
        ``logCallStack`` False for ``HTMLCanvasElement``, so capturing a
        non-empty stack here ALSO proves the instrument honours the per-object
        ``logCallStack`` flag from settings (configurability) rather than
        hardcoding stack collection.
        """
        data_dir = tmp_path_factory.mktemp("attr_stealth")
        db_path = _run_page(
            _attribution_stealth_params(data_dir),
            _page_url(server, ATTRIBUTION_PAGE),
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT script_url, call_stack FROM javascript WHERE symbol LIKE ?",
            ("%toDataURL%",),
            as_tuple=True,
        )
        assert rows, "stealth recorded no toDataURL row for the attribution page"
        assert any(
            "stealth_attribution.html" in (script_url or "") for script_url, _ in rows
        ), "stealth did not attribute the toDataURL call to the page script"
        assert any((call_stack or "").strip() for _, call_stack in rows), (
            "stealth recorded an EMPTY call_stack despite logCallStack=True in "
            "the custom settings — the per-object logCallStack flag is ignored"
        )
        # The page's second toDataURL interleaves the instrument's frames.
        assert len(rows) == 3, rows
        for _, call_stack in rows:
            # The instrument's own frames are resource://openwpm/ (actor.ts).
            for scheme in ("moz-extension://", "resource://openwpm/"):
                assert scheme not in (call_stack or ""), (
                    f"stealth leaked a {scheme} frame into call_stack — "
                    "the recorded stack is polluted with extension frames"
                )

    def test_attribution_with_at_sign_in_function_name(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        url = _page_url(server, FUNCTION_NAMES_PAGE)
        rows = db_utils.query_db(
            _run_page(_stealth_params(tmp_path), url),
            "SELECT script_url, func_name FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL' ORDER BY id",
            as_tuple=True,
        )
        assert [script_url for script_url, _ in rows] == [url] * 3, rows
        for (_, name), key in zip(
            rows,
            (
                "./literal/@scope/pkg/i.js",
                "./assigned/@scope/pkg/i.js",
                "lodash@npm:4.17/index.js",
            ),
            strict=True,
        ):
            assert key in name

    def test_attribution_with_at_sign_in_filename_only_frame(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        params = _stealth_params(tmp_path)
        db_path = tmp_path / "crawl-data.sqlite"
        manager = TaskManager(*params, SQLiteStorageProvider(db_path), None)
        cs = CommandSequence(_page_url(server, SCREEN_PAGE))
        cs.get(sleep=2)
        cs.append_command(CallFromFilenameOnlyScript("bundle@data"))
        manager.execute_command_sequence(cs)
        manager.close()
        assert db_utils.query_db(
            db_path,
            "SELECT script_url, func_name, script_line FROM javascript "
            "WHERE symbol = 'HTMLCanvasElement.toDataURL'",
            as_tuple=True,
        ) == [("bundle@data", "fn", "12")]

    def test_attribution_legacy_records_page_script(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Reference: legacy also attributes the toDataURL call to the page."""
        data_dir = tmp_path_factory.mktemp("attr_legacy")
        db_path = _run_page(
            _legacy_params(data_dir), _page_url(server, ATTRIBUTION_PAGE)
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT script_url FROM javascript WHERE symbol LIKE ?",
            ("%toDataURL%",),
            as_tuple=True,
        )
        assert rows, "legacy recorded no toDataURL row for the attribution page"
        assert any(
            "stealth_attribution.html" in (script_url or "") for (script_url,) in rows
        ), "legacy did not attribute the toDataURL call to the page script"

    def test_x3_stealth_instruments_dynamic_iframe(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """X3: stealth records the in-iframe toDataURL once, under the frame.

        The page JS-creates an iframe navigating to a same-origin page and runs
        ``canvas.toDataURL`` in the frame's initial about:blank document, which
        gets no content script. The actor instruments every window global when
        it is created, so the row bears that document's URL and the frame's id.
        """
        data_dir = tmp_path_factory.mktemp("x3_stealth")
        db_path = _run_page(_stealth_params(data_dir), _page_url(server, IFRAME_PAGE))
        rows = db_utils.query_db(
            db_path,
            "SELECT document_url, frame_id FROM javascript WHERE symbol LIKE ?",
            ("%toDataURL%",),
            as_tuple=True,
        )
        assert len(rows) == 1, f"X3: expected one toDataURL row, got {rows}"
        assert rows[0][0] == "about:blank" and rows[0][1] != 0, rows

    def test_x3_legacy_misses_dynamic_iframe_call(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """X3 control: legacy does not record the in-iframe call.

        Legacy instruments a frame only through its own content script, which
        never runs in the initial about:blank document of a navigating frame.
        """
        data_dir = tmp_path_factory.mktemp("x3_legacy")
        db_path = _run_page(_legacy_params(data_dir), _page_url(server, IFRAME_PAGE))
        rows = db_utils.query_db(
            db_path,
            "SELECT document_url FROM javascript WHERE symbol LIKE ?",
            ("%toDataURL%",),
            as_tuple=True,
        )
        assert rows == [], (
            f"X3 control: legacy recorded the dynamic-iframe toDataURL ({rows}) "
            "— the stealth/legacy differential this test relies on no longer holds"
        )


# --------------------------------------------------------------------------- #
# Configurability (the stealth surface is runtime-configurable)
# --------------------------------------------------------------------------- #
# A custom stealth surface that instruments HTMLCanvasElement under a distinctive
# instrumentedName so the recorded symbol (``CustomCanvasMarker.toDataURL``) can
# ONLY appear if this config replaced the bundled default (which uses
# instrumentedName "HTMLCanvasElement"). The Navigator entry keeps the
# webdriver->false override so the instrument stays undetectable.
CUSTOM_INSTRUMENTED_NAME = "CustomCanvasMarker"
CUSTOM_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": "HTMLCanvasElement",
        "instrumentedName": CUSTOM_INSTRUMENTED_NAME,
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": [],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    },
    {
        "object": "Navigator",
        "instrumentedName": "Navigator",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": [],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [{"key": "webdriver", "value": False}],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    },
]


def _custom_stealth_params(
    data_dir: Path,
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _stealth_params(data_dir)
    browser_params[0].stealth_js_instrument_settings = CUSTOM_STEALTH_SETTINGS
    return manager_params, browser_params


@pytest.mark.usefixtures("xpi", "server")
class TestStealthConfigurability:
    """The stealth instrumentation surface is configurable at runtime.

    Spec: requirement C1, the "Configurability requirement" section of
    ``docs/developers/Stealth-Requirements.rst`` (which ``literalinclude``s
    ``test_custom_settings_take_effect`` and ``test_custom_settings_stay_undetectable``).
    How the surface is configured is described under "Configuring the instrumented
    surface" in ``docs/developers/Stealth-Instrumentation.rst``.
    """

    def test_custom_settings_take_effect(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """A custom surface replaces the bundled default.

        The distinctive instrumentedName proves the configured set was used:
        ``CustomCanvasMarker.toDataURL`` cannot appear under the default config.
        """
        data_dir = tmp_path_factory.mktemp("config_custom")
        db_path = _run_page(
            _custom_stealth_params(data_dir), _page_url(server, ATTRIBUTION_PAGE)
        )
        custom_rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ?",
            (f"{CUSTOM_INSTRUMENTED_NAME}.toDataURL",),
        )
        assert custom_rows[0][0] > 0, (
            "custom stealth_js_instrument_settings did not take effect: no "
            f"'{CUSTOM_INSTRUMENTED_NAME}.toDataURL' records were captured"
        )
        default_rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ?",
            ("HTMLCanvasElement.toDataURL",),
        )
        assert default_rows[0][0] == 0, (
            "the bundled default surface was still active alongside the custom "
            "one ('HTMLCanvasElement.toDataURL' present)"
        )

    def test_empty_settings_instrument_nothing(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """``[]`` is an empty surface, not a request for the bundled default."""
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("config_empty")
        )
        browser_params[0].stealth_js_instrument_settings = []
        db_path = _run_page(
            (manager_params, browser_params), _page_url(server, ATTRIBUTION_PAGE)
        )
        assert db_utils.get_javascript_entries(db_path) == []

    def test_entries_sharing_a_prototype_all_take_effect(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Two entries resolving to Screen.prototype each instrument their own
        member under their own label."""
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("config_same_prototype")
        )
        browser_params[0].stealth_js_instrument_settings = [
            {
                "object": "Screen",
                "instrumentedName": label,
                "depth": 0,
                "logSettings": _log_settings(propertiesToInstrument=[member]),
            }
            for label, member in (("window.screen", "width"), ("Screen", "height"))
        ]
        db_path = _run_page(
            (manager_params, browser_params), _page_url(server, SCREEN_PAGE)
        )
        rows = db_utils.query_db(
            db_path, "SELECT DISTINCT symbol FROM javascript", as_tuple=True
        )
        assert {r[0] for r in rows} == {"window.screen.width", "Screen.height"}

    def test_instance_rooted_entry_counts_depth_from_the_instance(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """For a global instance such as ``document``, ``depth`` counts from the
        instance on both the named-list and the instrument-everything path:
        ``Document.prototype.cookie`` is depth 2 either way."""
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("config_instance_depth")
        )
        browser_params[0].stealth_js_instrument_settings = [
            {
                "object": "document",
                "instrumentedName": "D",
                "depth": 2,
                "logSettings": _log_settings(),
            }
        ]
        db_path = _run_page(
            (manager_params, browser_params), _page_url(server, COOKIE_PAGE)
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT DISTINCT operation FROM javascript WHERE symbol = 'D.cookie'",
            as_tuple=True,
        )
        assert sorted(r[0] for r in rows) == ["get", "set"], rows

    @pytest.mark.parametrize("depth", [2, 3])
    def test_depth_past_the_prototype_chain_skips_only_its_entry(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls, depth: int
    ) -> None:
        """``Navigator.prototype`` has one prototype, so depth 2 is ``null``."""
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("config_depth_too_large")
        )
        names = [{"depth": depth, "propertyNames": ["platform"]}]
        browser_params[0].stealth_js_instrument_settings = [
            {
                "object": "Navigator",
                "instrumentedName": "Navigator",
                "logSettings": _log_settings(propertiesToInstrument=names),
            },
            {
                "object": "Screen",
                "instrumentedName": "Screen",
                "logSettings": _log_settings(propertiesToInstrument=["width"]),
            },
        ]
        db_path = _run_page(
            (manager_params, browser_params), _page_url(server, SCREEN_PAGE)
        )
        rows = db_utils.query_db(
            db_path, "SELECT DISTINCT symbol FROM javascript", as_tuple=True
        )
        assert rows == [("Screen.width",)]

    @pytest.mark.parametrize("name", ["origin", "innerWidth"])
    def test_entry_for_a_primitive_skips_only_itself(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls, name: str
    ) -> None:
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("config_primitive")
        )
        browser_params[0].stealth_js_instrument_settings = [
            {
                "object": object_name,
                "instrumentedName": object_name,
                "logSettings": _log_settings(propertiesToInstrument=[member]),
            }
            for object_name, member in ((name, "toString"), ("Screen", "width"))
        ]
        db_path = _run_page(
            (manager_params, browser_params), _page_url(server, SCREEN_PAGE)
        )
        rows = db_utils.query_db(
            db_path, "SELECT DISTINCT symbol FROM javascript", as_tuple=True
        )
        assert rows == [("Screen.width",)]

    def test_overwritten_method_is_refused(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """``overwrittenProperties`` replaces an accessor's value; on a method it
        would be ignored, so the member is refused rather than wrapped."""
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("config_overwritten_method")
        )
        browser_params[0].stealth_js_instrument_settings = [
            {
                "object": "Storage",
                "instrumentedName": "Storage",
                "depth": 0,
                "logSettings": _log_settings(
                    propertiesToInstrument=["setItem"],
                    overwrittenProperties=[{"key": "getItem", "value": "x"}],
                ),
            }
        ]
        db_path = _run_page(
            (manager_params, browser_params),
            _page_url(server, RECORD_INTEGRITY_PAGE),
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT DISTINCT symbol FROM javascript",
            as_tuple=True,
        )
        assert {r[0] for r in rows} == {"Storage.setItem"}, rows

    def test_constructor_members_are_left_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """A forwarder cannot be constructed, so a configured interface object
        is refused rather than broken."""
        url = _page_url(server, "/stealth_constructor.html")
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("ctor_clean")), url
        )
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("ctor_stealth")
        )
        browser_params[0].stealth_js_instrument_settings = [
            {
                "object": "window",
                "instrumentedName": "window",
                "depth": 0,
                "logSettings": _log_settings(
                    propertiesToInstrument=["Image", "OfflineAudioContext", "name"]
                ),
            }
        ]
        stealth = _collect_results((manager_params, browser_params), url)
        assert clean and stealth == clean

    def test_custom_settings_stay_undetectable(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """A custom surface must remain undetectable on every vector."""
        data_dir = tmp_path_factory.mktemp("config_undetect")
        results = _collect_detection(
            _custom_stealth_params(data_dir), _page_url(server, DETECTION_PAGE)
        )
        assert results, "no detection results collected for custom stealth config"
        for req in DETECTABILITY_REQUIREMENTS:
            assert results.get(req.result_key) is True, (
                f"{req.req_id}: custom stealth config is detectable via "
                f"'{req.result_key}' "
                f"(page error: {results.get(req.result_key + '_error')})"
            )


@pytest.mark.pyonly
def test_stealth_settings_report_every_violation() -> None:
    """One ConfigError lists every violation, in the order of where it is."""
    settings: List[Dict[str, Any]] = [
        {
            "object": "Navigator",
            "instrumentedName": "Navigator",
            "depth": -1,
            "logSettings": _log_settings(receiverInterfaces=[], madeUpField=True),
        },
        {"object": "Screen", "logSettings": _log_settings()},
    ]
    with pytest.raises(ConfigError) as info:
        clean_stealth_js_instrumentation_settings(settings)
    lines = [
        line
        for line in str(info.value).splitlines()
        if line.startswith("stealth_js_instrument_settings")
    ]
    assert [line.split(":")[0] for line in lines] == [
        "stealth_js_instrument_settings[0].depth",
        "stealth_js_instrument_settings[0].logSettings",
        "stealth_js_instrument_settings[0].logSettings.receiverInterfaces",
        "stealth_js_instrument_settings[1]",
    ]
    assert lines[1].endswith("unknown field 'madeUpField'")
    assert "instrumentedName" in lines[3]


@pytest.mark.pyonly
@pytest.mark.parametrize("obj", ["window.navigator", "window['Navigator'].prototype"])
def test_stealth_object_must_be_a_bare_global_name(obj: str) -> None:
    """A legacy object path would resolve to nothing on the page."""
    settings = [
        {"object": obj, "instrumentedName": "Navigator", "logSettings": _log_settings()}
    ]
    with pytest.raises(
        ConfigError,
        match=r"\[0\]\.object: .* is not a bare global name like 'Navigator'",
    ):
        clean_stealth_js_instrumentation_settings(settings)


# --------------------------------------------------------------------------- #
# Error-drift coverage.
#
# An exception raised while an instrumented method runs must reach the page as
# the identical object a pristine Firefox would deliver: same identity, class,
# own properties, ``lineNumber`` and ``stack``. The stealth wrapper does not
# catch it; the native runs in the page realm, so the error is a page object
# and exportFunction hands it back unchanged.
#
# These tests run the SAME probe page (``stealth_error_drift.html``)
# UNINSTRUMENTED and under STEALTH and compare the observations. The
# instrumented surface targets methods whose NATIVE call throws:
#   - ``CanvasRenderingContext2D.getImageData`` -> ``DOMException``
#     (IndexSizeError) for a zero-sized rect.
#   - ``Array.forEach`` -> synchronously invokes a page callback and re-raises
#     its throw, so the page can route a built-in ``TypeError`` or a custom Error
#     subclass THROUGH an instrumented native call.
#
# BROWSER-ONLY: every test here launches a real Firefox (no ``pyonly`` marker).
# --------------------------------------------------------------------------- #
# Methods whose NATIVE implementation throws. getImageData(0,0,0,0) raises a
# DOMException; Array.forEach re-raises whatever its callback throws.
ERROR_DRIFT_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": "CanvasRenderingContext2D",
        "instrumentedName": "CanvasRenderingContext2D",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": ["getImageData"],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    },
    {
        "object": "Array",
        "instrumentedName": "Array",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": ["forEach"],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    },
]


def _error_drift_stealth_params(
    data_dir: Path,
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _stealth_params(data_dir)
    browser_params[0].stealth_js_instrument_settings = ERROR_DRIFT_STEALTH_SETTINGS
    return manager_params, browser_params


@pytest.mark.usefixtures("xpi", "server")
class TestStealthErrorDrift:
    """An error thrown through an instrumented method must look native."""

    @pytest.fixture(scope="class")
    def uninstrumented(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Dict:
        """Ground truth: the error shapes a pristine Firefox observes."""
        data_dir = tmp_path_factory.mktemp("error_drift_native")
        results = _collect_results(
            _uninstrumented_params(data_dir), _page_url(server, ERROR_DRIFT_PAGE)
        )
        assert results, "no uninstrumented error-drift results collected"
        return results

    @pytest.fixture(scope="class")
    def stealth(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Dict:
        """The error shapes observed with the stealth instrument active."""
        data_dir = tmp_path_factory.mktemp("error_drift_stealth")
        results = _collect_results(
            _error_drift_stealth_params(data_dir),
            _page_url(server, ERROR_DRIFT_PAGE),
        )
        assert results, "no stealth error-drift results collected"
        return results

    def test_every_observation_matches_uninstrumented(
        self, uninstrumented: Dict, stealth: Dict
    ) -> None:
        """Identity, class, own keys, lineNumber and stack all match native."""
        diffs = {
            k: (uninstrumented.get(k), stealth.get(k))
            for k in uninstrumented.keys() | stealth.keys()
            if uninstrumented.get(k) != stealth.get(k)
        }
        assert not diffs, diffs
        for label in ("typeerror", "custom"):
            assert stealth.get(f"{label}_identity") is True

    def test_native_domexception_parity(
        self, uninstrumented: Dict, stealth: Dict
    ) -> None:
        """A native DOMException raised through an instrumented method is identical.

        ``getImageData(0,0,0,0)`` throws an ``IndexSizeError`` (a ``DOMException``).
        Its ``name`` / ``message`` / ``instanceof DOMException`` must match the
        uninstrumented page exactly, or a page could tell the call was wrapped.
        """
        assert uninstrumented.get("domexception_threw") is True, (
            "the probe's getImageData call did not throw uninstrumented — the "
            "DOMException control is ineffective"
        )
        assert stealth.get("domexception_threw") is True, (
            "getImageData did not throw under stealth — the instrumented wrapper "
            "swallowed the native DOMException"
        )
        for field in ("domexception_name", "domexception_message"):
            assert stealth.get(field) == uninstrumented.get(field), (
                f"stealth altered the DOMException's {field}: native="
                f"{uninstrumented.get(field)!r} stealth={stealth.get(field)!r}"
            )
        assert stealth.get("domexception_is_domexception") is True, (
            "the error is no longer an instanceof DOMException under stealth — a "
            "page can detect the instrument by the changed error type"
        )
        assert stealth.get("domexception_is_domexception") == uninstrumented.get(
            "domexception_is_domexception"
        )

    def test_builtin_typeerror_subclass_preserved(
        self, uninstrumented: Dict, stealth: Dict
    ) -> None:
        """A built-in TypeError routed through an instrumented method keeps its type.

        ``instanceof TypeError``, name and message must hold under stealth exactly
        as they do uninstrumented.
        """
        assert uninstrumented.get("typeerror_threw") is True
        assert stealth.get("typeerror_threw") is True
        assert stealth.get("typeerror_name") == uninstrumented.get("typeerror_name")
        assert stealth.get("typeerror_message") == uninstrumented.get(
            "typeerror_message"
        )
        assert stealth.get("typeerror_is_typeerror") is True, (
            "a built-in TypeError thrown through an instrumented method lost its "
            "subclass under stealth (no longer instanceof TypeError) — detectable "
            "drift from the uninstrumented page"
        )
        assert stealth.get("typeerror_is_typeerror") == uninstrumented.get(
            "typeerror_is_typeerror"
        )

    def test_custom_error_subclass_preserved(
        self, uninstrumented: Dict, stealth: Dict
    ) -> None:
        """A page's own Error subclass reaches the page as the same object."""
        assert uninstrumented.get("custom_is_pagecustom") is True, (
            "uninstrumented page did not preserve its own PageCustomError — the "
            "control is ineffective"
        )
        for field in ("identity", "is_pagecustom", "ctor", "name", "message"):
            assert stealth.get(f"custom_{field}") == uninstrumented.get(
                f"custom_{field}"
            ), field

    def test_async_rejection_reason_does_not_drift(
        self, uninstrumented: Dict, stealth: Dict
    ) -> None:
        """An async rejection surfaced from an instrumented call is unchanged.

        A ``Promise.reject(new TypeError(...))`` scheduled inside an instrumented
        ``forEach`` callback surfaces via ``unhandledrejection``. Its name /
        message / ``instanceof TypeError`` must match the uninstrumented page.
        """
        assert uninstrumented.get("rejection_observed") is True, (
            "the uninstrumented page observed no unhandled rejection — the async "
            "control is ineffective"
        )
        assert stealth.get("rejection_observed") is True, (
            "no unhandled rejection observed under stealth — the instrumented call "
            "swallowed or altered the async rejection"
        )
        assert stealth.get("rejection_name") == uninstrumented.get("rejection_name")
        assert stealth.get("rejection_message") == uninstrumented.get(
            "rejection_message"
        )
        assert stealth.get("rejection_is_typeerror") == uninstrumented.get(
            "rejection_is_typeerror"
        ), "the async rejection reason's type drifted under stealth"

    def test_instrumented_throw_stack_has_no_extension_frames(
        self, uninstrumented: Dict, stealth: Dict
    ) -> None:
        """A throw THROUGH an instrumented method leaks no extension frame.

        The exception is created while extension frames are on the stack; the
        page's view of ``e.stack`` must still contain only page frames.
        """
        for label in ("domexception", "typeerror", "custom"):
            assert uninstrumented.get(f"{label}_stack_has_extension") is False, (
                f"uninstrumented {label} throw reported an extension frame — the "
                "probe is miscalibrated"
            )
            assert stealth.get(f"{label}_threw") is True
            assert stealth.get(f"{label}_stack_has_extension") is False, (
                f"the {label} error's stack contains a moz-extension:// frame "
                "under stealth, leaking the instrument to the page"
            )


# --------------------------------------------------------------------------- #
# Default-surface coverage (the bundled stealth default captures cookies)
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("xpi", "server")
class TestStealthDefaultSurface:
    """The bundled stealth default captures the documented fingerprint surface.

    Spec: the "What changes when you switch" section of
    ``docs/developers/Stealth-and-Legacy-JS-Instruments.rst``, which enumerates
    the default ``window.document.cookie`` / ``window.document.referrer``
    entries.
    """

    def test_default_captures_document_cookie(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Under the stealth DEFAULT, document.cookie get/set is recorded.

        Legacy's ``collection_fingerprinting`` instruments
        ``window.document -> [cookie, referrer]``; the stealth default must match.
        The recorded symbol is the
        legacy-identical ``window.document.cookie`` (the stealth default labels
        the document entry ``window.document`` for drop-in parity). Asserts such
        a row lands in the ``javascript`` table without any custom settings.
        """
        data_dir = tmp_path_factory.mktemp("default_cookie")
        db_path = _run_page(_stealth_params(data_dir), _page_url(server, COOKIE_PAGE))
        rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ?",
            ("window.document.cookie",),
        )
        assert rows[0][0] > 0, (
            "the stealth default surface did not record window.document.cookie "
            "access — the 'cookie' property is missing from the default document "
            "entry, or its symbol label diverged from legacy"
        )

    def test_default_records_the_receiver(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """A member hooked on a shared prototype records the receiver's
        interface on calls, sets and gets, and every row has one."""
        db_path = _run_page(
            _stealth_params(tmp_path_factory.mktemp("default_receiver")),
            _page_url(server, RECEIVER_PAGE),
        )
        rows = set(
            db_utils.query_db(
                db_path,
                "SELECT symbol, operation, receiver FROM javascript",
                as_tuple=True,
            )
        )
        expected = {
            ("AudioNode.connect", "call", "GainNode"),
            ("AudioNode.channelCount", "set", "GainNode"),
            ("AudioScheduledSourceNode.start", "call", "ConstantSourceNode"),
            (
                "[AudioContext|OfflineAudioContext].sampleRate",
                "get",
                "OfflineAudioContext",
            ),
        }
        assert expected <= rows, sorted(rows)
        assert all(receiver for _, _, receiver in rows), sorted(rows)
        listeners = db_utils.query_db(
            db_path,
            "SELECT symbol, operation, receiver, arguments FROM javascript "
            "WHERE symbol LIKE '%addEventListener' ORDER BY id",
            as_tuple=True,
        )
        assert [(s, o, r, json.loads(a)) for s, o, r, a in listeners] == [
            ("EventTarget.addEventListener", "call", receiver, [event, "FUNCTION"])
            for receiver, event in (
                ("HTMLCanvasElement", "on_canvas"),
                ("OffscreenCanvas", "on_offscreen"),
                ("GainNode", "on_gain"),
                ("RTCPeerConnection", "on_peer"),
                ("AudioWorkletNode", "on_worklet"),
            )
        ]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthAudioReadback:
    """The default surface records reading ``AudioBuffer`` samples, unnoticed."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, AUDIO_READBACK_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("audio_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("audio_stealth")
        stealth = _collect_results(_stealth_params(data_dir), url)
        assert clean and stealth == clean
        assert clean["sum"] > 0 and clean["copied"] != [0, 0, 0, 0]

        rows = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT symbol, operation, receiver, arguments FROM javascript "
            "WHERE symbol LIKE 'AudioBuffer.%' ORDER BY id",
            as_tuple=True,
        )
        assert [row[:3] for row in rows] == [
            (f"AudioBuffer.{member}", "call", "AudioBuffer")
            for member in ("getChannelData", "getChannelData", "copyFromChannel")
        ]
        assert [json.loads(row[3])[0] for row in rows[:2]] == [0, 0]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthAudioProperties:
    """The default surface records the audio values fingerprinting reads."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, AUDIO_PROPERTIES_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("audio_props_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("audio_props_stealth")
        stealth = _collect_results(_stealth_params(data_dir), url)
        assert clean and stealth == clean

        rows = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT symbol, operation, receiver, value FROM javascript "
            "WHERE symbol LIKE 'DynamicsCompressorNode.%' "
            "OR symbol LIKE 'BiquadFilterNode.%' "
            "OR symbol LIKE 'AudioDestinationNode.%' ORDER BY id",
            as_tuple=True,
        )
        param = '"[object AudioParam]"'
        assert [tuple(row) for row in rows] == [
            (f"DynamicsCompressorNode.{member}", "get", "DynamicsCompressorNode", value)
            for member, value in (
                ("threshold", param),
                ("knee", param),
                ("ratio", param),
                ("reduction", str(clean["values"]["reduction"])),
                ("attack", param),
                ("release", param),
            )
        ] + [
            (
                "BiquadFilterNode.getFrequencyResponse",
                "call",
                "BiquadFilterNode",
                "",
            ),
            (
                "AudioDestinationNode.maxChannelCount",
                "get",
                "AudioDestinationNode",
                str(clean["values"]["maxChannelCount"]),
            ),
        ]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthFontProbe:
    """The default surface records probing fonts without measuring text."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, FONT_PROBE_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("font_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("font_stealth")
        stealth = _collect_results(_stealth_params(data_dir), url)
        assert clean and stealth == clean

        rows = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT symbol, operation, receiver, arguments, value FROM javascript "
            "WHERE symbol LIKE 'FontFace%' ORDER BY id",
            as_tuple=True,
        )
        # ``arguments`` is NULL for a call without any.
        assert [(s, o, r, json.loads(a or "[]")) for s, o, r, a, _ in rows] == [
            ("FontFaceSet.check", "call", "FontFaceSet", ['12px "Arial"']),
            ("FontFaceSet.check", "call", "FontFaceSet", ["12px probe", "abc"]),
            ("FontFaceSet.load", "call", "FontFaceSet", ['12px "Arial"']),
            ("FontFace.load", "call", "FontFace", []),
            ("FontFace.family", "get", "FontFace", []),
            ("FontFace.load", "call", "FontFace", []),
        ]
        assert [row[4] for row in rows if row[0] == "FontFace.family"] == ["probe"]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthServiceWorker:
    """The default surface records registering a service worker, unnoticed."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, SERVICE_WORKER_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("sw_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("sw_stealth")
        stealth = _collect_results(_stealth_params(data_dir), url)
        assert clean and stealth == clean
        assert clean["relative"].endswith("/test_pages/")
        assert "SecurityError" in clean["csp"]
        assert "TypeError" in clean["untrusted"]
        assert clean["trusted"].endswith("/test_pages/")

        rows = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT receiver, arguments, script_url FROM javascript "
            "WHERE symbol = 'ServiceWorkerContainer.register' ORDER BY id",
            as_tuple=True,
        )
        assert {script_url for _, _, script_url in rows} == {url}
        # ``arguments`` is NULL for a call without any.
        args = [json.loads(a or "[]") for _, a, _ in rows]
        script = "stealth_service_worker.js"
        absolute = url.replace(".html", ".js")
        assert args[0] == [script]
        assert args[1][0] == script + "?options"
        assert json.loads(args[1][1]) == {
            "scope": "scoped/",
            "type": "module",
            "updateViaCache": "none",
        }
        assert json.loads(args[2][0]) == {"href": absolute + "?url"}
        assert json.loads(args[-1][0]) == {"href": script + "?trusted"}
        assert [r for r, _, _ in rows].count("Object") == 1
        assert len(rows) == 14


class LeaveAndReturn(BaseCommand):
    """Restores the page from the back/forward cache."""

    def __repr__(self) -> str:
        return "LeaveAndReturn"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        WebDriverWait(webdriver, 10).until(title_is("ready"))
        webdriver.get("about:blank")
        webdriver.back()
        WebDriverWait(webdriver, 10).until(title_is("restored"))
        time.sleep(1)


@pytest.mark.usefixtures("xpi", "server")
class TestStealthWorkerCreation:
    """The default surface records creating dedicated workers, from outside
    the page."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, WORKER_CREATION_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("worker_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("worker_stealth")
        params = _stealth_params(data_dir)
        params[1][0].http_instrument = True
        stealth = _collect_results(params, url)
        assert clean and stealth == clean
        assert clean["classic"] == "?classic"
        assert clean["nested"] == "nested ?inner"
        assert clean["cross_site"] == "?xsite"
        assert clean["csp"] == "error event"

        db = data_dir / "crawl-data.sqlite"
        rows = db_utils.query_db(
            db,
            "SELECT operation, arguments, script_url, script_line, document_url, "
            "top_level_url, visit_id FROM javascript WHERE symbol = 'Worker' "
            "ORDER BY id",
            as_tuple=True,
        )
        assert {row[0] for row in rows} == {"call"}
        assert len({row[6] for row in rows}) == 1
        assert {row[5] for row in rows} == {url}
        by_url = {json.loads(row[1])[0]: row for row in rows}
        script = "stealth_worker_creation.js"
        blob = next(u for u in by_url if u.startswith("blob:"))
        assert sorted(by_url) == sorted(
            [blob]
            + [
                f"{script}?{query}"
                for query in (
                    "classic",
                    "module",
                    "subclass",
                    "nested",
                    "inner",
                    "xsite",
                    "csp",
                )
            ]
        )
        assert len(rows) == len(by_url)
        classic = by_url[f"{script}?classic"]
        assert json.loads(json.loads(classic[1])[1]) == {"name": "named"}
        assert (classic[2], classic[4]) == (url, url)
        assert int(classic[3]) > 0
        # A nested worker's caller runs on another thread.
        inner = by_url[f"{script}?inner"]
        assert (inner[2], inner[4]) == ("", url)
        frame = by_url[f"{script}?xsite"]
        assert "127.0.0.1" in frame[2] and frame[2] == frame[4]
        assert by_url[f"{script}?csp"][4].endswith("frame.html?csp")

        # Of SharedWorker, which gives no row.
        requests = db_utils.query_db(
            db,
            "SELECT visit_id FROM http_requests WHERE url LIKE ?",
            (f"%{script}?shared",),
            as_tuple=True,
        )
        assert [tuple(r) for r in requests] == [(rows[0][6],)]

    def test_no_row_on_return_to_the_page(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("worker_back")
        )
        db = manager_params.data_directory / "crawl-data.sqlite"
        manager = TaskManager(
            manager_params, browser_params, SQLiteStorageProvider(db), None
        )
        sequence = CommandSequence(_page_url(server, WORKER_BACK_PAGE))
        sequence.get()
        sequence.append_command(LeaveAndReturn())
        manager.execute_command_sequence(sequence)
        manager.close()

        history = db_utils.query_db(db, "SELECT command_status FROM crawl_history")
        assert {status for status, in history} == {"ok"}
        rows = db_utils.query_db(
            db, "SELECT arguments FROM javascript WHERE symbol = 'Worker'"
        )
        assert sorted(json.loads(args)[0] for args, in rows) == [
            "stealth_worker_creation.js?inner",
            "stealth_worker_creation.js?nested",
        ]

    def test_row_cap(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        db_path = _run_page(
            _stealth_params(tmp_path_factory.mktemp("worker_cap")),
            _page_url(server, WORKER_CAP_PAGE),
        )
        rows = db_utils.query_db(
            db_path, "SELECT COUNT(*) FROM javascript WHERE symbol = 'Worker'"
        )
        assert rows[0][0] == 500

    def test_custom_entries(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """The first entry listing ``constructor``, in either form, records
        creation; the rest of such an entry applies as usual."""

        def entry(name: str, **settings: object) -> Dict:
            return {
                "object": "Worker",
                "instrumentedName": name,
                "logSettings": _log_settings(**settings),
            }

        params = _stealth_params(tmp_path_factory.mktemp("worker_custom"))
        params[1][0].stealth_js_instrument_settings = [
            entry(
                "first",
                propertiesToInstrument=[{"depth": 0, "propertyNames": ["constructor"]}],
                nonExistingPropertiesToInstrument=["decoy"],
            ),
            entry(
                "second",
                propertiesToInstrument=["constructor"],
                overwrittenProperties=[{"key": "onerror", "value": "x"}],
            ),
        ]
        db_path = _run_page(params, _page_url(server, WORKER_SETTINGS_PAGE))
        rows = db_utils.query_db(
            db_path, "SELECT symbol, operation FROM javascript", as_tuple=True
        )
        assert sorted(tuple(row) for row in rows) == [
            ("first", "call"),
            ("first.decoy", "get"),
            ("second.onerror", "get"),
        ]

    def test_switched_off(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        params = _stealth_params(tmp_path_factory.mktemp("worker_off"))
        params[1][0].stealth_js_instrument_settings = [
            {
                "object": "Navigator",
                "instrumentedName": "window.navigator",
                "logSettings": _log_settings(propertiesToInstrument=["userAgent"]),
            }
        ]
        db_path = _run_page(params, _page_url(server, WORKER_CAP_PAGE))
        rows = db_utils.query_db(
            db_path, "SELECT COUNT(*) FROM javascript WHERE symbol = 'Worker'"
        )
        assert rows[0][0] == 0


@pytest.mark.usefixtures("xpi", "server")
class TestStealthWorklet:
    """The default surface records loading an ``AudioWorklet``, unnoticed."""

    def test_recorded_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, WORKLET_PAGE)
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("worklet_clean")), url
        )
        data_dir = tmp_path_factory.mktemp("worklet_stealth")
        stealth = _collect_results(_stealth_params(data_dir), url)
        assert clean and stealth == clean
        assert (
            clean["relative"] == clean["borrowed"] == clean["url_object"] == "undefined"
        )
        assert clean["registered"]

        rows = db_utils.query_db(
            data_dir / "crawl-data.sqlite",
            "SELECT symbol, receiver, arguments FROM javascript "
            "WHERE symbol = 'Worklet.addModule' ORDER BY id",
            as_tuple=True,
        )
        # "Object" is the call with a wrong ``this``.
        assert [receiver for _, receiver, _ in rows].count("Object") == 1
        assert {receiver for _, receiver, _ in rows} == {"AudioWorklet", "Object"}
        # ``arguments`` is NULL for a call without any.
        urls = [json.loads(row[2])[0] for row in rows if row[2]]
        assert urls[:2] == ["stealth_worklet_processor.js"] * 2
        assert json.loads(urls[2]) == {
            "href": url.replace(".html", "_processor.js?url")
        }
        assert urls[3] == "no_such_module.js"
        assert len(rows) == 9


WEBGL_INTERFACES = ("WebGLRenderingContext", "WebGL2RenderingContext")


def _with_webgl(
    params: Tuple[ManagerParams, List[BrowserParams]],
) -> Tuple[ManagerParams, List[BrowserParams]]:
    """Software rendering: needs Mesa, not a GPU. Headless Firefox has no GL."""
    params[1][0].display_mode = "xvfb"
    params[1][0].prefs["webgl.force-enabled"] = True
    return params


@pytest.mark.usefixtures("xpi", "server")
class TestStealthWebGL:
    """The default surface records WebGL fingerprinting, unnoticed."""

    @staticmethod
    def _rows(db_path: Path, value_is_empty: bool = True) -> List[Tuple]:
        rows = db_utils.query_db(
            db_path,
            "SELECT symbol, receiver, operation, value, arguments FROM javascript "
            "WHERE symbol LIKE 'WebGL%' ORDER BY id",
            as_tuple=True,
        )
        assert all(op == "call" for _, _, op, _, _ in rows)
        if value_is_empty:
            assert all(value == "" for _, _, _, value, _ in rows)
        # ``arguments`` is NULL for a call without any.
        return [(s, receiver, json.loads(a or "[]")) for s, receiver, _, _, a in rows]

    def test_members_are_recorded_without_a_context(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        db_path = _run_page(
            _stealth_params(tmp_path_factory.mktemp("webgl_members")),
            _page_url(server, WEBGL_PAGE),
        )
        calls = [row for row in self._rows(db_path) if row[1] == "Object"]
        assert calls == [
            (f"{interface}.{member}", "Object", [37446])
            for interface in WEBGL_INTERFACES
            for member in (
                "getParameter",
                "getExtension",
                "getSupportedExtensions",
                "getContextAttributes",
                "getShaderPrecisionFormat",
                "readPixels",
                "shaderSource",
            )
        ]

    @pytest.mark.parametrize(
        "call_results", [False, True], ids=["default", "call_results"]
    )
    def test_fingerprinting_script(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
        call_results: bool,
    ) -> None:
        url = _page_url(server, WEBGL_PAGE)
        clean = _collect_results(
            _with_webgl(_uninstrumented_params(tmp_path_factory.mktemp("webgl_clean"))),
            url,
        )
        assert clean, "the WebGL probe did not report"
        contexts = [key for key, seen in clean.items() if "no_context" not in seen]
        if len(contexts) < 4:
            pytest.skip(f"no WebGL context: {clean}")
        data_dir = tmp_path_factory.mktemp("webgl_stealth")
        params = _with_webgl(_stealth_params(data_dir))
        if call_results:
            params[1][
                0
            ].stealth_js_instrument_settings = _default_surface_with_call_results()
        stealth = _collect_results(params, url)
        assert stealth == clean
        assert all(clean[key]["red"] for key in contexts)

        db_path = data_dir / "crawl-data.sqlite"
        rows = self._rows(db_path, value_is_empty=not call_results)
        if call_results:
            values = db_utils.query_db(
                db_path,
                "SELECT value FROM javascript WHERE symbol LIKE 'WebGL%'",
                as_tuple=True,
            )
            renderer = clean[contexts[0]]["renderer"]
            assert (renderer,) in values
        for interface in WEBGL_INTERFACES:
            # Once on a canvas, once on an OffscreenCanvas.
            calls = [
                (symbol.partition(".")[2], arguments)
                for symbol, receiver, arguments in rows
                if receiver == interface and symbol.startswith(interface + ".")
            ]
            for expected in (
                ("getExtension", ["WEBGL_debug_renderer_info"]),
                ("getParameter", [37445]),
                ("getParameter", [37446]),
                ("getSupportedExtensions", []),
                ("getContextAttributes", []),
                ("getShaderPrecisionFormat", [35632, 36338]),
                ("readPixels", [0, 0, 1, 1, 6408, 5121, '{"0":0,"1":0,"2":0,"3":0}']),
            ):
                assert calls.count(expected) >= 2, (interface, expected, calls)
            sources = [args[1] for name, args in calls if name == "shaderSource"]
            assert sum("gl_FragColor" in str(source) for source in sources) == 2


# --------------------------------------------------------------------------- #
# window.name (and window-level localStorage / sessionStorage) capture
#
# Legacy OpenWPM instruments the window INSTANCE via
# {"window": ["name", "localStorage", "sessionStorage"]}. In Firefox those
# members are NATIVE accessor properties that live as OWN properties on the
# window INSTANCE (depth 0), NOT on Window.prototype — verified against a clean
# Firefox: Object.getOwnPropertyDescriptor(Window.prototype, "name") is undefined
# while Object.getOwnPropertyDescriptor(window, "name") is a native accessor. The
# stealth default reaches them at depth 0 and redefines the native accessor on
# the instance in place. These tests assert (a) get/set are captured at legacy
# fidelity and (b) the instrumentation stays undetectable — the page cannot tell
# window.name was touched (the instance descriptor still looks native:
# own-on-instance, [native code], spec-prefixed accessor name).
# --------------------------------------------------------------------------- #
def _window_name_results(
    params: Tuple[ManagerParams, List[BrowserParams]],
    url: str,
) -> Dict:
    """Run the window.name probe page and return its self-detection dict."""
    return _collect_results(params, url)


@pytest.mark.usefixtures("xpi", "server")
class TestStealthWindowName:
    """The bundled stealth default captures window.name get/set, undetectably.

    Spec: "Configuring the instrumented surface" in
    ``docs/developers/Stealth-Instrumentation.rst`` documents why instrumenting
    the window-instance ``window.name`` / ``localStorage`` / ``sessionStorage``
    accessors stays undetectable (the masquerade-preserving in-place accessor
    redefine) and why the default ``window`` list is deliberately restricted.
    """

    def test_default_captures_window_name_get_and_set(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Under the stealth DEFAULT, window.name get AND set are recorded.

        Legacy instruments the window instance with
        ``{"window": ["name", "localStorage", "sessionStorage"]}``; the stealth
        default must match. Asserts both a ``set`` and a ``get`` row for
        ``window.name`` land in the ``javascript`` table without custom settings.
        """
        data_dir = tmp_path_factory.mktemp("window_name_capture")
        db_path = _run_page(
            _stealth_params(data_dir), _page_url(server, WINDOW_NAME_PAGE)
        )
        get_rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ? AND operation = ?",
            ("window.name", "get"),
        )
        assert get_rows[0][0] > 0, (
            "the stealth default surface did not record a window.name GET — the "
            "'name' property is missing from the default window entry"
        )
        set_rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ? AND operation = ?",
            ("window.name", "set"),
        )
        assert set_rows[0][0] > 0, (
            "the stealth default surface did not record a window.name SET — the "
            "setter on the window instance was not instrumented"
        )

    def test_default_captures_window_storage_property_gets(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Window-level localStorage / sessionStorage property GETS are recorded.

        Legacy's narrow window list also instruments the window-level
        ``localStorage`` / ``sessionStorage`` getters (distinct from the Storage
        prototype methods). Asserts both land in the ``javascript`` table.
        """
        data_dir = tmp_path_factory.mktemp("window_storage_capture")
        db_path = _run_page(
            _stealth_params(data_dir), _page_url(server, WINDOW_NAME_PAGE)
        )
        for prop in ("window.localStorage", "window.sessionStorage"):
            rows = db_utils.query_db(
                db_path,
                "SELECT COUNT(*) FROM javascript " "WHERE symbol = ? AND operation = ?",
                (prop, "get"),
            )
            assert rows[0][0] > 0, (
                f"the stealth default surface did not record a {prop} GET — the "
                "window-level storage getter was not instrumented"
            )

    def test_window_name_instrumentation_undetectable(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Under stealth, the page cannot tell window.name was instrumented.

        The probe page reads the window INSTANCE accessor descriptors (window.name
        / localStorage / sessionStorage are native OWN accessors on the instance in
        Firefox, not on Window.prototype) and checks the instrumented descriptor
        matches the native shape: (1) get/set still report ``[native code]``,
        (2) the accessor functions carry the spec-prefixed native name
        (``get name`` / ``set name`` / ``get localStorage`` / ...), (3) they stay
        own properties of the window instance (as Firefox natively has them), and
        (4) the getter-only storage props gained no synthetic setter. Every check
        must be True.
        """
        data_dir = tmp_path_factory.mktemp("window_name_stealth_detect")
        results = _window_name_results(
            _stealth_params(data_dir), _page_url(server, WINDOW_NAME_PAGE)
        )
        assert results, "no window.name probe results collected under stealth"
        for key in (
            "name_getter_native",
            "name_setter_native",
            "name_getter_name_native",
            "name_setter_name_native",
            "localStorage_getter_native",
            "localStorage_getter_name_native",
            "localStorage_no_setter",
            "sessionStorage_getter_native",
            "sessionStorage_getter_name_native",
            "sessionStorage_no_setter",
            "name_own_on_instance",
            "localStorage_own_on_instance",
            "sessionStorage_own_on_instance",
            "name_roundtrips",
        ):
            assert results.get(key) is True, (
                f"stealth window.name instrumentation is detectable via '{key}' "
                f"(probe error: {results.get('descriptor_error')})"
            )

    def test_legacy_window_name_is_detectable(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Control: legacy's window.name accessor is NOT native (detectable).

        Proves the undetectability check above is meaningful. The legacy
        instrument replaces the window-instance accessor with a JS wrapper whose
        ``toString`` no longer reports ``[native code]`` and whose ``.name`` is not
        the spec-prefixed native value (legacy does not fix ``.name``/``toString``),
        so at least one nativeness check on the instance descriptor trips.
        """
        data_dir = tmp_path_factory.mktemp("window_name_legacy_detect")
        results = _window_name_results(
            _legacy_params(data_dir), _page_url(server, WINDOW_NAME_PAGE)
        )
        assert results, "no window.name probe results collected under legacy"
        # Legacy is detectable if it leaves ANY page-observable artifact on the
        # window-instance window.name plumbing: the accessor stopped reporting
        # [native code], or its function name is no longer the spec-prefixed native
        # value ("get name"/"set name"). The stealth test above asserts the
        # instance descriptor matches the native shape on ALL these signals.
        undetectable_signals = [
            results.get("name_getter_native") is True,
            results.get("name_setter_native") is True,
            results.get("name_getter_name_native") is True,
            results.get("name_setter_name_native") is True,
        ]
        assert not all(undetectable_signals), (
            "legacy left window.name looking pristine (native accessors with "
            "spec-prefixed names) — the detection vector is ineffective, so a "
            "stealth pass on the same vector would be meaningless"
        )


# --------------------------------------------------------------------------- #
# Migrated legacy `window.fetch` capture (regression for the migrator walk gap)
#
# window.fetch is a WebIDL [Global] member: Firefox installs it as an OWN property
# of the window INSTANCE, not on Window.prototype. The migrator's prototype-chain
# walk once dropped it as "absent" because it never inspects the instance's own
# properties. The walk now recognises instance-own members and emits an
# instance-resolved {object:"window", depth:0} entry. This test proves that
# migrated entry actually instruments window.fetch end to end.
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("xpi", "server")
class TestStealthMigratedFetchCapture:
    """A migrated legacy ``{"window": ["fetch"]}`` config captures fetch() calls.

    Spec: the "Instance-own members of a global object" section of the migrator
    module docstring (``openwpm/utilities/js_settings_migrator.py``).
    """

    @pytest.mark.parametrize(
        "legacy",
        [
            [{"window": ["fetch"]}],
            ["window.fetch"],
            [{"window.fetch": {"logCallStack": True}}],
        ],
        ids=["member", "function", "function-settings"],
    )
    def test_migrated_window_fetch_is_captured(
        self,
        legacy: List,
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
    ) -> None:
        """Migrate a request for ``window.fetch`` and confirm the call is recorded.

        Runs the real sweep (headless Firefox) on the legacy config, applies the
        generated stealth config, visits a page that calls ``window.fetch``, and
        asserts a ``window.fetch`` ``call`` row lands in the ``javascript`` table.
        Also pins that the sweep emits an instance-resolved ``window`` entry for
        fetch and does NOT surface ``window.fetch`` as untranslated.
        """
        data_dir = tmp_path_factory.mktemp("migrated_fetch")
        stealth_settings, untranslated = legacy_settings_to_stealth(
            legacy, get_firefox_binary_path()
        )
        assert [e["object"] for e in stealth_settings] == ["window"]
        assert any(
            e["object"] == "window"
            and "fetch" in e["logSettings"]["propertiesToInstrument"]
            for e in stealth_settings
        ), (
            "the sweep did not emit an instance-resolved window.fetch entry; got "
            f"{stealth_settings}"
        )
        assert not any(r.path == "window.fetch" for r in untranslated), (
            "window.fetch must not be surfaced as untranslated once the walk "
            f"resolves it as an instance-own member; got {untranslated}"
        )

        db_path = _run_page(
            _params_with(data_dir, stealth_settings),
            _page_url(server, FETCH_PAGE),
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript WHERE symbol = ? AND operation = ?",
            ("window.fetch", "call"),
        )
        assert rows[0][0] > 0, (
            "the migrated stealth config did not record a window.fetch call — the "
            "instance-own [Global] member was not instrumented end to end"
        )


# --------------------------------------------------------------------------- #
# logSettings fidelity: logFunctionGets and nonExistingPropertiesToInstrument
# are honoured and stay native-looking where the property is on a native object.
# --------------------------------------------------------------------------- #
def _probe_results(params: Tuple[ManagerParams, List[BrowserParams]], url: str) -> Dict:
    """Visit a probe page that publishes a self-check JSON on #results."""
    return _collect_results(params, url)


def _log_settings(**overrides: object) -> Dict:
    """A fully-defaulted stealth logSettings object with optional overrides."""
    base = {
        "propertiesToInstrument": [],
        "nonExistingPropertiesToInstrument": [],
        "excludedProperties": [],
        "overwrittenProperties": [],
        "logCallStack": False,
        "logFunctionsAsStrings": False,
        "logFunctionGets": False,
    }
    base.update(overrides)
    return base


# nonExisting + logFunctionGets on Navigator (a non-existing property).
NON_EXISTING_SETTINGS: List[Dict] = [
    {
        "object": "Navigator",
        "instrumentedName": "Navigator",
        "depth": 0,
        "logSettings": _log_settings(
            nonExistingPropertiesToInstrument=["openwpmNonExistingProp"],
            logFunctionGets=True,
        ),
    },
]


def _params_with(
    data_dir: Path, settings: List[Dict]
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _stealth_params(data_dir)
    browser_params[0].stealth_js_instrument_settings = settings
    return manager_params, browser_params


@pytest.mark.usefixtures("xpi", "server")
class TestStealthLogSettings:
    """logFunctionGets and nonExistingPropertiesToInstrument are honoured by the
    stealth instrument.

    Spec: the "Entry fields" section of
    ``docs/developers/Stealth-Instrumentation.rst``.
    """

    def test_non_existing_property_captured_and_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """A non-existing property is captured (get/set) and looks native.

        nonExistingPropertiesToInstrument synthesizes a native-looking accessor
        for a name absent from Navigator.prototype, so get/set on it are
        recorded under the javascript table.
        """
        data_dir = tmp_path_factory.mktemp("non_existing")
        db_path = _run_page(
            _params_with(data_dir, NON_EXISTING_SETTINGS),
            _page_url(server, NON_EXISTING_PROPS_PAGE),
        )
        sets = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript " "WHERE symbol = ? AND operation = ?",
            ("Navigator.openwpmNonExistingProp", "set"),
        )
        assert sets[0][0] > 0, (
            "nonExistingPropertiesToInstrument did not capture a set on the "
            "synthesized non-existing property"
        )
        gets = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript " "WHERE symbol = ? AND operation = ?",
            ("Navigator.openwpmNonExistingProp", "get"),
        )
        assert gets[0][0] > 0, (
            "nonExistingPropertiesToInstrument did not capture a get on the "
            "synthesized non-existing property"
        )

    def test_log_function_gets_emits_get_function(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """logFunctionGets records get(function) when the value is a function.

        After the page assigns a function to the non-existing property, reading
        it WITHOUT calling must emit a get(function) row (and no plain get for the
        function value), matching legacy.
        """
        data_dir = tmp_path_factory.mktemp("fn_gets")
        db_path = _run_page(
            _params_with(data_dir, NON_EXISTING_SETTINGS),
            _page_url(server, NON_EXISTING_PROPS_PAGE),
        )
        fn_gets = db_utils.query_db(
            db_path,
            "SELECT COUNT(*) FROM javascript " "WHERE symbol = ? AND operation = ?",
            ("Navigator.openwpmNonExistingProp", "get(function)"),
        )
        assert fn_gets[0][0] > 0, (
            "logFunctionGets did not record a get(function) row when the "
            "non-existing property held a function value"
        )

    def test_non_existing_property_stays_native(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """The synthesized non-existing accessor reports [native code]."""
        data_dir = tmp_path_factory.mktemp("non_existing_detect")
        results = _probe_results(
            _params_with(data_dir, NON_EXISTING_SETTINGS),
            _page_url(server, NON_EXISTING_PROPS_PAGE),
        )
        assert results, "no non-existing-property probe results collected"
        assert results.get("value_roundtrips") is True
        assert results.get("function_roundtrips") is True
        assert results.get("non_existing_getter_native") is True, (
            "synthesized non-existing getter does not report [native code] "
            f"(probe error: {results.get('descriptor_error')})"
        )
        assert (
            results.get("non_existing_setter_native") is True
        ), "synthesized non-existing setter does not report [native code]"


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "entry, field, hint",
    [
        ({"logSettings": _log_settings(recursive=True)}, "recursive", True),
        ({"logSettings": _log_settings(preventSets=True)}, "preventSets", True),
        ({"logSettings": _log_settings(depth=5)}, "depth", True),
        ({"madeUpField": True}, "madeUpField", False),
    ],
    ids=[
        "logSettings.recursive",
        "logSettings.preventSets",
        "logSettings.depth",
        "entry.madeUpField",
    ],
)
def test_stealth_settings_reject_unknown_fields(
    entry: Dict, field: str, hint: bool
) -> None:
    """The stealth schema rejects any field it does not define, legacy's with
    the reason stealth has none."""
    settings = [
        {
            "object": "Navigator",
            "instrumentedName": "Navigator",
            "logSettings": _log_settings(),
            **entry,
        }
    ]
    with pytest.raises(ConfigError, match=f"unknown field '{field}'") as info:
        clean_stealth_js_instrumentation_settings(settings)
    assert (f"- {field}: " in str(info.value)) == hint


# --------------------------------------------------------------------------- #
# Legacy-shaped settings pointed at stealth: a researcher who flips a custom
# legacy ``js_instrument_settings`` config over to ``stealth_js_instrument_settings``
# would otherwise hit a cryptic ``jsonschema.ValidationError`` with no guidance.
# ``clean_stealth_js_instrumentation_settings`` wraps that failure in a
# ``ConfigError`` that points at the ``openwpm.utilities.js_settings_migrator``
# sweep utility for translating a legacy config.
# --------------------------------------------------------------------------- #
class TestStealthLegacyShapedSettingsHint:
    """Legacy-shaped stealth settings fail with a sweep-utility pointer."""

    @pytest.mark.pyonly
    def test_legacy_collection_string_points_at_sweep(self) -> None:
        """A legacy collection-name string is rejected with the sweep hint."""
        legacy_collection: List[Any] = ["collection_fingerprinting"]
        with pytest.raises(ConfigError, match="js_settings_migrator"):
            clean_stealth_js_instrumentation_settings(legacy_collection)

    @pytest.mark.pyonly
    def test_legacy_shorthand_dict_points_at_sweep(self) -> None:
        """A legacy dotted-path shorthand dict is rejected with the sweep hint."""
        legacy_shorthand: List[Any] = [{"window.navigator": ["userAgent"]}]
        with pytest.raises(ConfigError, match="js_settings_migrator"):
            clean_stealth_js_instrumentation_settings(legacy_shorthand)

    @pytest.mark.pyonly
    def test_legacy_object_path_points_at_sweep(self) -> None:
        """A cleaned legacy entry stripped of its legacy-only fields still names
        a window path, which stealth would resolve to nothing."""
        entry = {
            "object": "window['AnalyserNode'].prototype",
            "instrumentedName": "AnalyserNode",
            "logSettings": _log_settings(),
        }
        with pytest.raises(ConfigError, match="bare global name") as info:
            clean_stealth_js_instrumentation_settings([entry])
        assert "js_settings_migrator" in str(info.value)

    @pytest.mark.pyonly
    def test_valid_stealth_settings_pass_unchanged(self) -> None:
        """A valid stealth-shaped config still validates and passes through."""
        result = clean_stealth_js_instrumentation_settings(CUSTOM_STEALTH_SETTINGS)
        assert result == CUSTOM_STEALTH_SETTINGS


@pytest.mark.pyonly
def test_migrator_reports_send_beacon() -> None:
    """A legacy Navigator capture loses sendBeacon to the stealth default, and
    says so."""
    entry = {"logSettings": {"propertiesToInstrument": ["sendBeacon", "userAgent"]}}
    dropped = _drop_unwrapped_members(entry, "Navigator", "window.navigator")
    assert entry["logSettings"]["propertiesToInstrument"] == ["userAgent"]
    assert [d.path for d in dropped] == ["window.navigator.sendBeacon"]
    assert "pagehide" in dropped[0].reason
    assert "to wrap it anyway" in dropped[0].reason


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "obj,depth,log_settings,warns",
    [
        ("Navigator", 0, {}, True),
        ("Navigator", 0, {"excludedProperties": ["sendBeacon"]}, False),
        ("Navigator", 0, {"propertiesToInstrument": ["sendBeacon"]}, True),
        (
            "Navigator",
            0,
            {"propertiesToInstrument": [{"depth": 0, "propertyNames": ["sendBeacon"]}]},
            True,
        ),
        ("Navigator", 0, {"propertiesToInstrument": ["userAgent"]}, False),
        ("Navigator", 1, {}, True),
        # Instance-rooted: Navigator.prototype is one level below `navigator`.
        ("navigator", 0, {}, False),
        ("navigator", 1, {}, True),
        ("navigator", 1, {"excludedProperties": ["sendBeacon"]}, False),
        ("navigator", 0, {"propertiesToInstrument": ["sendBeacon"]}, False),
        (
            "navigator",
            0,
            {"propertiesToInstrument": [{"depth": 1, "propertyNames": ["sendBeacon"]}]},
            True,
        ),
    ],
)
def test_wrapping_send_beacon_warns(
    caplog: pytest.LogCaptureFixture,
    obj: str,
    depth: int,
    log_settings: Dict,
    warns: bool,
) -> None:
    """A custom surface may wrap sendBeacon, but is told what it loses."""
    settings = [
        {
            "object": obj,
            "instrumentedName": "window.navigator",
            "depth": depth,
            "logSettings": _log_settings(**log_settings),
        }
    ]
    with caplog.at_level(logging.WARNING, logger="openwpm"):
        assert clean_stealth_js_instrumentation_settings(settings) == settings
    assert ("Navigator.sendBeacon" in caplog.text) == warns
    assert "anyway" not in caplog.text


@pytest.mark.pyonly
def test_stealth_settings_collision_is_reported_as_such() -> None:
    settings = [
        {
            "object": "Navigator",
            "instrumentedName": "window.navigator",
            "depth": 0,
            "logSettings": _log_settings(
                propertiesToInstrument=["userAgent"],
                excludedProperties=["userAgent"],
            ),
        }
    ]
    with pytest.raises(ConfigError, match="collide") as info:
        clean_stealth_js_instrumentation_settings(settings)
    assert "js_settings_migrator" not in str(info.value)


@pytest.mark.pyonly
def test_stealth_settings_must_be_a_list() -> None:
    with pytest.raises(TypeError, match="must be a list"):
        clean_stealth_js_instrumentation_settings({"object": "Navigator"})  # type: ignore[arg-type]


@pytest.mark.pyonly
def test_legacy_merge_rejects_stealth_shaped_entries() -> None:
    from openwpm.js_instrumentation import _merge_settings

    entry = {
        "object": "Navigator",
        "instrumentedName": "window.navigator",
        "logSettings": _log_settings(
            propertiesToInstrument=[{"depth": 0, "propertyNames": ["userAgent"]}]
        ),
    }
    with pytest.raises(RuntimeError, match="non-string"):
        _merge_settings([entry])


# --------------------------------------------------------------------------- #
# Symbol PARITY: published analyses query exact symbols
# (``WHERE symbol='window.navigator.userAgent'``), so the same probe page runs
# under legacy ``collection_fingerprinting`` and the stealth default, and every
# legacy symbol must be recorded by stealth once mapped through
# ``db_utils.legacy_symbol``. Full symbols are compared, so a changed prefix is
# caught.
# --------------------------------------------------------------------------- #


def _distinct_symbols(db_path: Path) -> set:
    rows = db_utils.query_db(
        db_path,
        "SELECT DISTINCT symbol FROM javascript",
        as_tuple=True,
    )
    return {r[0] for r in rows}


def _distinct_symbol_receiver_pairs(db_path: Path) -> set:
    """Distinct ``(symbol, receiver)`` pairs; ``receiver`` is NULL under legacy."""
    rows = db_utils.query_db(
        db_path,
        "SELECT DISTINCT symbol, receiver FROM javascript",
        as_tuple=True,
    )
    return {(r[0], r[1]) for r in rows}


@pytest.mark.usefixtures("xpi", "server")
class TestStealthSymbolParity:
    """Stealth records legacy's ``symbol`` values (drop-in parity)."""

    def test_symbols_match_legacy(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Every legacy symbol is recorded by stealth after ``legacy_symbol``;
        any extra is a shared-prototype member attributed to its receiver."""
        url = _page_url(server, SYMBOL_PROBE_PAGE)
        legacy_db = _run_page(
            _legacy_params(tmp_path_factory.mktemp("parity_legacy")), url
        )
        stealth_db = _run_page(
            _stealth_params(tmp_path_factory.mktemp("parity_stealth")), url
        )
        legacy_syms = _distinct_symbols(legacy_db)
        stealth_pairs = _distinct_symbol_receiver_pairs(stealth_db)
        assert legacy_syms, "legacy probe recorded no symbols"
        assert stealth_pairs, "stealth probe recorded no symbols"

        pairs = {(s, db_utils.legacy_symbol(s, r)) for s, r in stealth_pairs}
        mapped = {m for _, m in pairs}
        remapped = {m for s, m in pairs if m != s}
        missing = legacy_syms - mapped
        assert not missing, (
            "stealth does not record these legacy symbols; a query like "
            f"WHERE symbol='<name>' would return zero rows: {sorted(missing)}"
        )
        unexplained = mapped - legacy_syms - remapped
        assert not unexplained, (
            "stealth records symbols legacy does not, other than shared-prototype "
            f"members attributed to their receiver: {sorted(unexplained)}"
        )

    def test_key_fingerprint_symbols_present_under_stealth(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """The canonical analysis symbols are present verbatim under stealth.

        Pins the exact strings real studies query so a future label regression
        on any of them fails loudly rather than returning empty result sets.
        """
        url = _page_url(server, SYMBOL_PROBE_PAGE)
        stealth_db = _run_page(
            _stealth_params(tmp_path_factory.mktemp("parity_keys")), url
        )
        symbols = _distinct_symbols(stealth_db)
        for expected in (
            "window.navigator.userAgent",
            "window.navigator.platform",
            "window.screen.colorDepth",
            "window.screen.pixelDepth",
            "window.document.cookie",
            "window.document.referrer",
            "window.name",
            "window.localStorage",
            "HTMLCanvasElement.toDataURL",
            "CanvasRenderingContext2D.fillText",
        ):
            assert expected in symbols, (
                f"stealth did not emit the canonical legacy symbol '{expected}' "
                "— a drop-in query for it would return zero rows"
            )


# --------------------------------------------------------------------------- #
# logFunctionsAsStrings parity for call arguments
# --------------------------------------------------------------------------- #
# Distinctive token embedded in the listener function's source on the probe page
# (test/test_pages/stealth_function_arg.html). It can only appear in a recorded
# call's ``arguments`` if the function argument was serialized as its SOURCE
# STRING (logFunctionsAsStrings:true), never if it was serialized as the
# placeholder "FUNCTION" (logFunctionsAsStrings:false).
FUNCTION_ARG_MARKER = "STEALTH_FN_MARKER"


def _function_arg_settings(log_functions_as_strings: bool) -> List[Dict]:
    """Stealth surface instrumenting ``EventTarget.addEventListener``.

    The probe page calls ``document.addEventListener(type, listener)`` with a
    named function, which dispatches through ``EventTarget.prototype`` — so this
    captures the function-valued second argument. ``logFunctionsAsStrings`` is
    set per the parameter to exercise both serialization directions.
    """
    return [
        {
            "object": "EventTarget",
            "instrumentedName": "EventTarget",
            "depth": 0,
            "logSettings": {
                "propertiesToInstrument": ["addEventListener"],
                "nonExistingPropertiesToInstrument": [],
                "excludedProperties": [],
                "overwrittenProperties": [],
                "logCallStack": False,
                "logFunctionsAsStrings": log_functions_as_strings,
                "logFunctionGets": False,
            },
        },
    ]


def _function_arg_params(
    data_dir: Path, log_functions_as_strings: bool
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _stealth_params(data_dir)
    browser_params[0].stealth_js_instrument_settings = _function_arg_settings(
        log_functions_as_strings
    )
    return manager_params, browser_params


def _addeventlistener_arguments(db_path: Path) -> List[str]:
    """Return the recorded ``arguments`` JSON for every addEventListener call."""
    rows = db_utils.query_db(
        db_path,
        "SELECT arguments FROM javascript " "WHERE symbol = ? AND operation = 'call'",
        ("EventTarget.addEventListener",),
    )
    return [row[0] for row in rows if row[0] is not None]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthLogFunctionsAsStrings:
    """Call ARGUMENTS honour ``logFunctionsAsStrings`` (drop-in parity).

    Legacy serializes each call argument with
    ``serializeObject(arg, logSettings.logFunctionsAsStrings)``
    (Extension/src/lib/js-instruments.ts), and the stealth instrument does the
    same for property VALUES. These tests pin that the stealth ARGUMENTS path is
    consistent with both: a function passed to an instrumented method is recorded
    as its source string when the setting is true, and as "FUNCTION" when false.

    Spec: the ``logSettings.logFunctionsAsStrings`` row of the "Entry fields"
    table in ``docs/developers/Stealth-Instrumentation.rst``.
    """

    def test_function_arg_recorded_as_source_when_true(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """logFunctionsAsStrings:true -> argument recorded as its source string."""
        data_dir = tmp_path_factory.mktemp("logfnstr_true")
        db_path = _run_page(
            _function_arg_params(data_dir, True),
            _page_url(server, FUNCTION_ARG_PAGE),
        )
        all_args = _addeventlistener_arguments(db_path)
        assert all_args, (
            "no EventTarget.addEventListener call was recorded — the probe page "
            "did not exercise the instrumented surface"
        )
        assert any(FUNCTION_ARG_MARKER in args for args in all_args), (
            "logFunctionsAsStrings:true did not serialize the function argument "
            f"to its source string (no '{FUNCTION_ARG_MARKER}' in recorded "
            f"arguments): {all_args}"
        )
        assert not any('"FUNCTION"' in args for args in all_args), (
            "logFunctionsAsStrings:true still recorded the placeholder "
            f'"FUNCTION" for a function argument: {all_args}'
        )

    def test_function_arg_recorded_as_placeholder_when_false(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """logFunctionsAsStrings:false -> argument recorded as "FUNCTION"."""
        data_dir = tmp_path_factory.mktemp("logfnstr_false")
        db_path = _run_page(
            _function_arg_params(data_dir, False),
            _page_url(server, FUNCTION_ARG_PAGE),
        )
        all_args = _addeventlistener_arguments(db_path)
        assert all_args, (
            "no EventTarget.addEventListener call was recorded — the probe page "
            "did not exercise the instrumented surface"
        )
        assert any('"FUNCTION"' in args for args in all_args), (
            'logFunctionsAsStrings:false did not record the "FUNCTION" '
            f"placeholder for a function argument: {all_args}"
        )
        assert not any(FUNCTION_ARG_MARKER in args for args in all_args), (
            "logFunctionsAsStrings:false leaked the function source string "
            f"(found '{FUNCTION_ARG_MARKER}'): {all_args}"
        )


# --------------------------------------------------------------------------- #
# Legacy -> stealth SWEEP parity (openwpm/utilities/js_settings_migrator.py)
#
# Recursive instrumentation is rejected under stealth, but the sweep utility
# mechanically expands a legacy recursive config into an equivalent FLAT,
# non-recursive stealth config by replaying the legacy descent over a live
# object graph. This test is the correctness proof: the same probe page must
# yield the same (symbol, operation) pairs under the legacy config and under the
# migrated one, apart from what the sweep reports as untranslated.
# --------------------------------------------------------------------------- #

# A legacy recursive surface over navigator reaching one level of nested
# interface objects (navigator.permissions, .geolocation, …). depth 1 so the
# descent is bounded and deterministic.
RECURSIVE_NAV_LEGACY_SETTINGS: List = [
    {"window.navigator": {"propertiesToInstrument": [], "recursive": True, "depth": 1}},
]

# Plus interfaces, one of them a base of others, whose members are mostly
# inherited.
SWEEP_PARITY_LEGACY_SETTINGS: List = RECURSIVE_NAV_LEGACY_SETTINGS + [
    "HTMLCanvasElement",
    {"HTMLMediaElement": ["id", "volume", "addEventListener"]},
    {"window.document": ["title", "nodeName", "addEventListener"]},
    "GainNode",
]


def _legacy_params_with(
    data_dir: Path, settings: List
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _legacy_params(data_dir)
    browser_params[0].js_instrument_settings = settings
    return manager_params, browser_params


@pytest.mark.usefixtures("xpi", "server")
class TestStealthRecursiveSweepParity:
    """The sweep turns a legacy recursive config into a flat stealth config that
    records the same accesses (modulo what it reports as untranslated)."""

    @staticmethod
    def _normalise(symbol: str) -> str:
        """Name a member by receiver interface. Legacy names it after what was
        requested instead: an instance path, or a base of the receiver."""
        owner, _, member = symbol.rpartition(".")
        owner = {
            "window.document": "HTMLDocument",
            "HTMLMediaElement": "HTMLVideoElement",
        }.get(owner, owner)
        return f"{owner}.{member}"

    def test_migrated_config_records_what_legacy_records(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, SWEEP_PARITY_PAGE)
        legacy_db = _run_page(
            _legacy_params_with(
                tmp_path_factory.mktemp("sweep_legacy"), SWEEP_PARITY_LEGACY_SETTINGS
            ),
            url,
        )
        settings, untranslated = legacy_settings_to_stealth(
            SWEEP_PARITY_LEGACY_SETTINGS
        )
        stealth_db = _run_page(
            _params_with(tmp_path_factory.mktemp("sweep_stealth"), settings), url
        )
        query = "SELECT DISTINCT symbol, operation, receiver FROM javascript"
        legacy = {
            (self._normalise(symbol), operation)
            for symbol, operation, _ in db_utils.query_db(
                legacy_db, query, as_tuple=True
            )
        }
        rows = db_utils.query_db(stealth_db, query, as_tuple=True)
        stealth = {
            (self._normalise(db_utils.legacy_symbol(symbol, receiver)), operation)
            for symbol, operation, receiver in rows
        }

        # Only what no stealth config could record may be missing.
        assert legacy - stealth == {("window.navigator.permissions.toString", "call")}
        assert "window.navigator.permissions.toString" in {
            u.path for u in untranslated if u.category == "universal"
        }
        # Recursing legacy drops the get of the object it descends into.
        assert stealth - legacy == {
            (f"window.navigator.{name}", "get")
            for name in (
                "geolocation",
                "mediaCapabilities",
                "mediaSession",
                "mimeTypes",
                "permissions",
                "plugins",
                "userActivation",
            )
        }

        # Pinned, so that equality cannot hold because both recorded too little.
        assert {
            ("window.navigator.mimeTypes.length", "get"),
            ("HTMLCanvasElement.id", "get"),
            ("HTMLCanvasElement.id", "set"),
            ("HTMLCanvasElement.className", "set"),
            ("HTMLCanvasElement.title", "set"),
            ("HTMLCanvasElement.style", "get"),
            ("HTMLCanvasElement.parentNode", "get"),
            ("HTMLCanvasElement.addEventListener", "call"),
            ("HTMLVideoElement.id", "set"),
            ("HTMLVideoElement.volume", "set"),
            ("HTMLVideoElement.addEventListener", "call"),
            ("HTMLDocument.title", "get"),
            ("HTMLDocument.title", "set"),
            ("HTMLDocument.nodeName", "get"),
            ("HTMLDocument.addEventListener", "call"),
            ("GainNode.channelCount", "get"),
            ("GainNode.channelCount", "set"),
        } <= stealth
        # The page touches the same members on these.
        assert not {receiver for _, _, receiver in rows} & {
            "HTMLDivElement",
            "HTMLImageElement",
            "OscillatorNode",
            "XMLDocument",
        }

    def test_sweep_reports_plain_array_node_as_untranslatable(
        self, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """navigator.languages (an Array) is honestly reported as untranslatable.

        This is the narrow true ceiling: a plain Array/Object node has no global
        interface prototype for stealth to hook, so the sweep surfaces it rather
        than silently under-covering.
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            RECURSIVE_NAV_LEGACY_SETTINGS
        )
        untranslated_paths = {r.path for r in untranslated}
        assert "window.navigator.languages" in untranslated_paths, (
            "the sweep failed to flag the plain-Array navigator.languages node as "
            f"untranslatable; reported untranslated paths: {sorted(untranslated_paths)}"
        )
        # And the reason must name it as an untranslatable plain node, not an
        # inherited-member untranslated entry.
        languages_reason = next(
            r.reason for r in untranslated if r.path == "window.navigator.languages"
        )
        assert "Array" in languages_reason, (
            "navigator.languages untranslated reason should identify it as a plain "
            f"Array node; got: {languages_reason!r}"
        )
        # And it must not have smuggled an Array/Object entry into the output.
        objects = {e["object"] for e in stealth_settings}
        assert not (
            objects & {"Array", "Object"}
        ), f"sweep emitted an untranslatable Array/Object entry: {objects}"

    def test_sweep_reports_inherited_chain_members_as_untranslated(
        self, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """Inherited prototype-chain members are reported, not silently dropped.

        Regression test for the silent-drop defect: legacy's
        ``getPropertyNames(navigator.permissions)`` covers the entire prototype
        chain (own + inherited), but the flat stealth entry the sweep emits uses
        ``depth: 0``, covering only ``Permissions.prototype``'s OWN names. The
        inherited members (``Object.prototype.toString``, …) are therefore NOT
        instrumented under stealth. The sweep must surface each as an untranslated
        entry with a clear reason — never drop it silently.

        These inherited members must not be absent from both the stealth config
        AND the untranslated list: they must appear in the untranslated list with
        an "inherited"-class reason.
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            RECURSIVE_NAV_LEGACY_SETTINGS
        )
        untranslated_by_path = {r.path: r for r in untranslated}

        # navigator.permissions resolves to constructor Permissions, whose
        # .prototype OWN names are {query, constructor}; everything else legacy
        # reaches on the instance is inherited (toString, valueOf, hasOwnProperty,
        # …). Pick toString as a representative inherited member that the probe
        # page also calls, so the gap is real and observable.
        inherited_path = "window.navigator.permissions.toString"
        assert inherited_path in untranslated_by_path, (
            "the sweep silently dropped the inherited member "
            f"{inherited_path!r}: it is NOT instrumented under stealth (depth 0 "
            "covers only Permissions.prototype OWN names) and NOT reported as "
            f"untranslated. Reported untranslated paths: {sorted(untranslated_by_path)}"
        )

        # The reason must identify it as an inherited-chain member (distinct from
        # the untranslatable-plain-node class), and the path must NOT have leaked
        # into the emitted stealth config (stealth cannot attribute it).
        reason = untranslated_by_path[inherited_path].reason
        assert "inherited" in reason.lower(), (
            f"untranslated reason for {inherited_path} should explain the inherited-"
            f"chain gap; got: {reason!r}"
        )
        emitted_paths = {e["instrumentedName"] for e in stealth_settings}
        assert inherited_path not in emitted_paths, (
            "an inherited-chain member must not be emitted as its own stealth "
            f"entry: {inherited_path}"
        )

    def test_untranslated_entry_str_pairs_path_and_reason(self) -> None:
        """``UntranslatedEntry`` renders ``path — reason`` for honest CLI/log output."""
        entry = UntranslatedEntry(path="window.foo.bar", reason="because reasons")
        rendered = str(entry)
        assert "window.foo.bar" in rendered and "because reasons" in rendered


# A NARROW legacy request: only navigator.userAgent, nothing else.
NARROW_NAV_LEGACY_SETTINGS: List = [{"window.navigator": ["userAgent"]}]


class TestStealthNarrowSweepCapture:
    """A NARROW legacy request must migrate to a NARROW stealth entry.

    Under stealth an empty ``propertiesToInstrument`` means "instrument EVERY own
    member of the resolved prototype". So if the sweep emitted ``[]`` for a leaf
    entry, a narrow legacy request like ``{"window.navigator": ["userAgent"]}``
    would silently widen to all ~35 ``Navigator.prototype`` members — a fidelity
    divergence (over-capture) on a PR whose whole point is faithful drop-in
    translation. The sweep must instead emit the EXPLICIT set of requested own
    names.
    """

    def test_narrow_request_emits_only_requested_own_name(self) -> None:
        """``{"window.navigator": ["userAgent"]}`` → leaf ``propertiesToInstrument``
        is exactly ``["userAgent"]`` — NOT ``[]`` (everything) and NOT all 35
        Navigator.prototype members.

        The leaf entry must list the single requested own name; emitting
        ``propertiesToInstrument: []`` (everything) would silently widen the
        request.
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            NARROW_NAV_LEGACY_SETTINGS
        )
        nav_entries = [
            e for e in stealth_settings if e["instrumentedName"] == "window.navigator"
        ]
        assert len(nav_entries) == 1, (
            "expected exactly one leaf stealth entry for window.navigator; got "
            f"{[e['instrumentedName'] for e in stealth_settings]}"
        )
        leaf = nav_entries[0]
        assert leaf["object"] == "Navigator"
        props = leaf["logSettings"]["propertiesToInstrument"]
        assert props == ["userAgent"], (
            "a narrow legacy request was silently widened: the leaf entry "
            f"instruments {props!r} instead of exactly ['userAgent']. An empty "
            "list means 'instrument every own member' under stealth, so [] here "
            "would over-capture all Navigator.prototype members."
        )

    def test_everything_request_still_covers_all_own_names(self) -> None:
        """A legacy "instrument everything" navigator entry covers EXACTLY the
        complete ``Navigator.prototype`` own-name set — no member dropped.

        The recursive/everything case must NOT change: when legacy reached the
        node via the "instrument every name" path, ``node["propertyNames"]`` is
        the full ``getPropertyNames`` chain, so its intersection with the leaf's
        own names equals the ENTIRE own set. The leaf still instruments every own
        member — just enumerated explicitly instead of via ``[]``.

        This asserts FULL own-set EQUALITY, not a loose ``len > 5`` / subset
        check: a regression that dropped some own members while keeping a handful
        would slip past a size/subset assertion but is a real over-narrowing of
        the instrument-everything surface. The expected set is computed the same
        way the sweep does — ``Object.getOwnPropertyNames(Navigator.prototype)``
        in a clean browser — via an INDEPENDENT walk, so it is a true regression
        guard rather than a comparison of the sweep against itself.
        """
        narrow_settings, _ = legacy_settings_to_stealth(NARROW_NAV_LEGACY_SETTINGS)
        everything_settings, everything_untranslated = legacy_settings_to_stealth(
            [{"window.navigator": {"propertiesToInstrument": []}}]
        )

        def _nav_props(settings: List[Dict]) -> List[str]:
            nav = [e for e in settings if e["instrumentedName"] == "window.navigator"]
            assert len(nav) == 1
            return nav[0]["logSettings"]["propertiesToInstrument"]

        # Independently compute the complete Navigator.prototype own-name set the
        # SAME way the sweep resolves stealthOwnNames: Object.getOwnPropertyNames
        # of the resolved prototype in a clean browser.
        driver = _launch_browser(get_firefox_binary_path())
        try:
            driver.get(js_settings_migrator._WALK_URL)
            expected_own = set(
                driver.execute_script(
                    "return Object.getOwnPropertyNames(Navigator.prototype);"
                )
            )
        finally:
            driver.quit()
        assert "userAgent" in expected_own, (
            "the independent walk did not resolve Navigator.prototype own names; "
            f"got: {sorted(expected_own)}"
        )

        everything_props = _nav_props(everything_settings)
        # sendBeacon and constructor are left unwrapped, and reported instead.
        for unwrapped in ("sendBeacon", "constructor"):
            assert f"window.navigator.{unwrapped}" in {
                u.path for u in everything_untranslated
            }
            expected_own.discard(unwrapped)
        # FULL own-set equality: the everything-case leaf must instrument EXACTLY
        # the complete Navigator.prototype own set — no member dropped, none added.
        assert set(everything_props) == expected_own, (
            "the 'instrument everything' navigator entry does not cover EXACTLY "
            "the complete Navigator.prototype own-name set. Missing: "
            f"{sorted(expected_own - set(everything_props))}; unexpected extra: "
            f"{sorted(set(everything_props) - expected_own)}."
        )
        # The narrow request's own name must of course be inside that full set.
        assert set(_nav_props(narrow_settings)).issubset(expected_own), (
            "the narrow request's own name is not in the complete own-name set; "
            "the explicit enumeration is inconsistent between the two."
        )
        # And the everything-case must be explicit (never the over-broad []).
        assert everything_props != [], (
            "the everything-case must enumerate own names explicitly, not emit [] "
            "(which stealth reads as 'instrument every own member')."
        )

    def test_absent_member_untranslated_reason_is_not_universal_prototype(self) -> None:
        """A member GENUINELY ABSENT from the live prototype chain is reported as
        not-present, NOT as "inherited from a universal/unknown prototype".

        ``addEventListener`` REQUESTED on ``navigator`` has no EventTarget in its
        live chain (navigator is not an EventTarget), so it is owned by NOTHING on
        the chain — the walker reports ``owner=None``. (It is requested via
        ``propertiesToInstrument``, NOT ``nonExistingPropertiesToInstrument``: a
        non-existing property is intentionally instrumented and so must NOT be
        reported as untranslated.)
        The untranslated reason for that absent-member case must say the member is
        absent from the live object, not conflate it with a universal-prototype
        member. The reason must say the member is not present on the live prototype
        chain, never "inherited from None (a universal/unknown prototype)".
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            [{"window.navigator": ["addEventListener"]}]
        )
        untranslated_by_path = {r.path: r for r in untranslated}
        absent_path = "window.navigator.addEventListener"
        assert absent_path in untranslated_by_path, (
            "a member absent from the live navigator chain should be reported as "
            f"untranslated; reported untranslated paths: {sorted(untranslated_by_path)}"
        )
        reason = untranslated_by_path[absent_path].reason
        assert "universal" not in reason.lower(), (
            "the untranslated reason for a genuinely-absent member must NOT claim it is "
            f"inherited from a universal/unknown prototype; got: {reason!r}"
        )
        assert "None" not in reason, (
            "the untranslated reason must not surface the bare 'None' owner; got: "
            f"{reason!r}"
        )
        assert "not present" in reason.lower() or "absent" in reason.lower(), (
            "the untranslated reason should state the member is not present on / absent "
            f"from the live object's prototype chain; got: {reason!r}"
        )

    def test_narrow_inherited_only_request_emits_no_empty_leaf(self) -> None:
        """A narrow request naming ONLY inherited/absent members must NOT emit a
        leaf entry with an empty ``propertiesToInstrument``.

        ``{"window.navigator": ["addEventListener"]}`` names a member that is NOT
        own on ``Navigator.prototype`` (navigator is not an ``EventTarget``, so it
        is absent from the live chain). The requested-own intersection is therefore
        empty. If the sweep still emitted a ``window.navigator`` leaf entry, its
        ``propertiesToInstrument`` would be ``[]`` — which the stealth instrument
        reads as "instrument EVERY own member of the resolved prototype", silently
        widening a single-member request to all ~35 ``Navigator.prototype``
        members. The requested member is not lost: it is surfaced in the
        untranslated list (asserted by
        ``test_absent_member_untranslated_reason_is_not_universal_prototype``).
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            [{"window.navigator": ["addEventListener"]}]
        )
        nav_entries = [
            e for e in stealth_settings if e["instrumentedName"] == "window.navigator"
        ]
        assert nav_entries == [], (
            "a narrow request naming only an inherited/absent member emitted a "
            "leaf stealth entry for window.navigator, wholesale-instrumenting "
            f"Navigator.prototype. Emitted nav entries: {nav_entries!r}"
        )
        # Belt and suspenders: no leaf entry anywhere may carry the over-broad
        # empty propertiesToInstrument that means "instrument everything".
        empty_leaves = [
            e
            for e in stealth_settings
            if e["logSettings"].get("propertiesToInstrument") == []
            and not e["logSettings"].get("nonExistingPropertiesToInstrument")
            and not e["logSettings"].get("receiverInterfaces")
        ]
        assert empty_leaves == [], (
            "an over-broad leaf entry with empty propertiesToInstrument (reads as "
            f"'instrument every own member' under stealth) was emitted: {empty_leaves!r}"
        )

    def test_non_existing_property_is_not_reported_as_untranslated(self) -> None:
        """A non-existing property (``nonExistingPropertiesToInstrument``) is
        CAPTURED, not reported as untranslated.

        A non-existing property is absent from the live prototype chain BY DESIGN,
        so the walk reports ``owner=None`` for it. But it is NOT a coverage gap:
        the emitted leaf entry carries the same ``nonExistingPropertiesToInstrument``,
        and the stealth instrument synthesizes a native-looking accessor for it
        (proven by ``test_non_existing_property_captured_and_native``). Reporting
        it as untranslated would double-classify a captured member as uncovered,
        lying in the honesty report. It must therefore NOT appear in the
        untranslated list even though its absent-member branch (``owner is None``)
        could otherwise misclassify it.
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            [
                {
                    "window.navigator": {
                        "propertiesToInstrument": ["userAgent"],
                        "nonExistingPropertiesToInstrument": ["openwpmNonExistingProp"],
                    }
                }
            ]
        )
        non_existing_path = "window.navigator.openwpmNonExistingProp"
        untranslated_paths = {r.path for r in untranslated}
        assert non_existing_path not in untranslated_paths, (
            "a non-existing property is captured by the leaf entry's "
            "nonExistingPropertiesToInstrument, so it must NOT be reported as "
            f"uncovered/untranslated; reported untranslated paths: {sorted(untranslated_paths)}"
        )
        # And it must actually be carried on the emitted leaf entry so the stealth
        # instrument synthesizes the accessor (i.e. it really is captured, which is
        # WHY excluding it from the untranslated list is honest, not a silent drop).
        nav = [
            e for e in stealth_settings if e["instrumentedName"] == "window.navigator"
        ]
        assert len(nav) == 1, (
            "expected exactly one leaf stealth entry for window.navigator; got "
            f"{[e['instrumentedName'] for e in stealth_settings]}"
        )
        assert "openwpmNonExistingProp" in nav[0]["logSettings"].get(
            "nonExistingPropertiesToInstrument", []
        ), (
            "the non-existing property was excluded from the untranslated list but is also NOT "
            "carried on the leaf entry — that would be a genuine silent drop. Leaf "
            f"logSettings: {nav[0]['logSettings']!r}"
        )


# --------------------------------------------------------------------------- #
# Interface-attributed shared-prototype capture (B′)
#
# A method on a SHARED prototype (e.g. EventTarget.prototype.addEventListener) is
# hooked ONCE, but at call time the receiver's INTERFACE is read (through the
# Xray, immune to page tampering) and:
#   (a) the record is EMITTED only if that interface is in a configured
#       receiverInterfaces set (a instrument-side filter), and
#   (b) the concrete receiver interface is recorded in a DEDICATED ``receiver``
#       column while ``symbol`` stays the STATIC shared-prototype method
#       (e.g. symbol="EventTarget.addEventListener", receiver="HTMLDivElement").
# Interface-level attribution is the goal; distinguishing two instances of the
# same interface is explicitly NOT needed. See
# docs/developers/Stealth-Instrumentation.rst and
# Extension/src/stealth/instrument.ts (logCall / getReceiverInterfaceName).
# --------------------------------------------------------------------------- #
# The probe page (stealth_shared_prototype.html) calls addEventListener on an
# HTMLDivElement (TARGETED) and an XMLHttpRequest (NON-targeted). The config below
# lists ONLY HTMLDivElement, so the filter must keep the div call and drop the xhr
# call.
TARGETED_INTERFACE = "HTMLDivElement"
NON_TARGETED_INTERFACE = "XMLHttpRequest"
SHARED_PROTOTYPE_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": "EventTarget",
        "instrumentedName": "EventTarget",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": ["addEventListener"],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
            "receiverInterfaces": [TARGETED_INTERFACE],
        },
    },
]


def _shared_prototype_params(
    data_dir: Path,
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params, browser_params = _stealth_params(data_dir)
    browser_params[0].stealth_js_instrument_settings = SHARED_PROTOTYPE_STEALTH_SETTINGS
    return manager_params, browser_params


@pytest.mark.usefixtures("xpi", "server")
class TestStealthSharedPrototypeCapture:
    """B′: interface-attributed, instrument-filtered shared-prototype capture.

    Spec: the "Interface-attributed shared-prototype capture" section of
    ``docs/developers/Stealth-Instrumentation.rst``, which describes hooking a
    shared prototype once, reading the receiver interface through the Xray, and
    filtering/attributing via the dedicated ``receiver`` column.
    """

    @pytest.fixture(scope="class")
    def shared_prototype_pairs(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> set:
        """Distinct (symbol, receiver) pairs for the shared-prototype probe."""
        data_dir = tmp_path_factory.mktemp("shared_proto")
        db_path = _run_page(
            _shared_prototype_params(data_dir),
            _page_url(server, SHARED_PROTOTYPE_PAGE),
        )
        return _distinct_symbol_receiver_pairs(db_path)

    def test_targeted_interface_is_captured_in_receiver_column(
        self, shared_prototype_pairs: set
    ) -> None:
        """addEventListener on the TARGETED interface is recorded with the STATIC
        ``symbol`` and the receiver interface in the dedicated ``receiver`` column.

        Proves (a) the shared-prototype method is captured under the static
        symbol ``EventTarget.addEventListener``, and (b) the concrete RECEIVER
        interface (HTMLDivElement) lands in the ``receiver`` column — not in
        ``symbol`` — even though the page redefined the receiver's ``constructor``
        (the Xray read sees through it).
        """
        expected = ("EventTarget.addEventListener", TARGETED_INTERFACE)
        assert expected in shared_prototype_pairs, (
            "shared-prototype capture did not record symbol="
            f"'EventTarget.addEventListener' with receiver='{TARGETED_INTERFACE}'; "
            "the targeted interface call was not captured / not attributed to the "
            f"receiver column. Recorded (symbol, receiver) pairs: "
            f"{sorted(shared_prototype_pairs)}"
        )

    def test_non_targeted_interface_is_filtered_out(
        self, shared_prototype_pairs: set
    ) -> None:
        """addEventListener on a NON-targeted interface is NOT recorded.

        The discriminating filter test: the probe calls addEventListener on BOTH
        an HTMLDivElement (in receiverInterfaces) and an XMLHttpRequest (NOT in
        it). The instrument-side filter must drop the xhr call entirely — no
        row whose ``receiver`` is the non-targeted interface, and (since the call
        is dropped) no ``EventTarget.addEventListener`` row attributed to it.
        """
        receivers = {recv for (_sym, recv) in shared_prototype_pairs}
        assert NON_TARGETED_INTERFACE not in receivers, (
            "the instrument-side receiver-interface filter did not drop "
            "non-targeted calls: a row was recorded with receiver="
            f"'{NON_TARGETED_INTERFACE}', which is NOT in receiverInterfaces. "
            f"Recorded (symbol, receiver) pairs: {sorted(shared_prototype_pairs)}"
        )

    def test_absent_receiver_interfaces_records_every_receiver(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """Without receiverInterfaces no call is filtered, and each still
        records its receiver's interface."""
        plain_settings = [
            {
                "object": "EventTarget",
                "instrumentedName": "EventTarget",
                "depth": 0,
                "logSettings": {
                    "propertiesToInstrument": ["addEventListener"],
                    "nonExistingPropertiesToInstrument": [],
                    "excludedProperties": [],
                    "overwrittenProperties": [],
                    "logCallStack": False,
                    "logFunctionsAsStrings": False,
                    "logFunctionGets": False,
                },
            },
        ]
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("shared_proto_plain")
        )
        browser_params[0].stealth_js_instrument_settings = plain_settings
        db_path = _run_page(
            (manager_params, browser_params),
            _page_url(server, SHARED_PROTOTYPE_PAGE),
        )
        pairs = _distinct_symbol_receiver_pairs(db_path)
        expected = {
            ("EventTarget.addEventListener", TARGETED_INTERFACE),
            ("EventTarget.addEventListener", NON_TARGETED_INTERFACE),
        }
        assert expected <= pairs, sorted(pairs)


# One filtered and one unfiltered accessor of the same prototype.
RECEIVER_ACCESSORS_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": "Element",
        "instrumentedName": "Element",
        "depth": 0,
        "logSettings": _log_settings(
            propertiesToInstrument=["id"], receiverInterfaces=["HTMLCanvasElement"]
        ),
    },
    {
        "object": "Element",
        "instrumentedName": "Element",
        "depth": 0,
        "logSettings": _log_settings(propertiesToInstrument=["slot"]),
    },
]


# (members, receivers, logCallStack) of entries that share members.
OVERLAPPING_RECEIVER_ENTRIES: List[Tuple[List[str], Optional[List[str]], bool]] = [
    (["className", "hasAttribute", "ariaLabel"], ["HTMLCanvasElement"], False),
    (["className", "hasAttribute"], ["HTMLDivElement"], True),
    (["ariaLabel", "ariaHidden"], None, False),
    (["ariaHidden"], ["HTMLCanvasElement"], False),
]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthReceiverFilteredAccessors:
    """receiverInterfaces filters gets and sets as it does calls."""

    @pytest.fixture(scope="class")
    def crawl(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> Tuple[Dict, Path]:
        """The probe page's self-report and the crawl database."""
        data_dir = tmp_path_factory.mktemp("receiver_accessors")
        results = _collect_results(
            _params_with(data_dir, RECEIVER_ACCESSORS_STEALTH_SETTINGS),
            _page_url(server, RECEIVER_ACCESSORS_PAGE),
        )
        return results, data_dir / "crawl-data.sqlite"

    @staticmethod
    def _rows(db_path: Path, symbol: str) -> List[Any]:
        return db_utils.query_db(
            db_path,
            "SELECT operation, receiver, value FROM javascript "
            "WHERE symbol = ? ORDER BY event_ordinal",
            (symbol,),
            as_tuple=True,
        )

    def test_only_listed_interfaces_are_recorded(
        self, crawl: Tuple[Dict, Path]
    ) -> None:
        """The dropped div accesses do not count towards the record cap either."""
        assert self._rows(crawl[1], "Element.id") == [
            ("set", "HTMLCanvasElement", "canvas"),
            ("get", "HTMLCanvasElement", "canvas"),
        ]

    def test_unfiltered_entry_records_every_receiver(
        self, crawl: Tuple[Dict, Path]
    ) -> None:
        assert self._rows(crawl[1], "Element.slot") == [
            ("set", "HTMLDivElement", "div"),
            ("get", "HTMLDivElement", "div"),
            ("set", "HTMLCanvasElement", "canvas"),
            ("get", "HTMLCanvasElement", "canvas"),
        ]

    def test_page_observes_an_uninstrumented_firefox(
        self,
        crawl: Tuple[Dict, Path],
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
    ) -> None:
        clean = _collect_results(
            _uninstrumented_params(tmp_path_factory.mktemp("accessors_clean")),
            _page_url(server, RECEIVER_ACCESSORS_PAGE),
        )
        assert clean, "the probe did not report"
        assert crawl[0] == clean

    def test_entries_sharing_a_member_unite_their_receivers(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """No receivers means all of them. The first entry's flags apply."""
        settings = [
            {
                "object": "Element",
                "instrumentedName": "Element",
                "depth": 0,
                "logSettings": _log_settings(
                    propertiesToInstrument=members,
                    logCallStack=log_call_stack,
                    **({"receiverInterfaces": receivers} if receivers else {}),
                ),
            }
            for members, receivers, log_call_stack in OVERLAPPING_RECEIVER_ENTRIES
        ]
        db_path = _run_page(
            _params_with(tmp_path, settings), _page_url(server, RECEIVER_ACCESSORS_PAGE)
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT symbol, receiver, call_stack FROM javascript",
            as_tuple=True,
        )
        listed = {"HTMLCanvasElement", "HTMLDivElement"}
        receivers_of = {
            symbol: {receiver for s, receiver, _ in rows if s == symbol}
            for symbol in {row[0] for row in rows}
        }
        assert receivers_of == {
            "Element.className": listed,
            "Element.hasAttribute": listed,
            "Element.ariaLabel": listed | {"HTMLSpanElement"},
            "Element.ariaHidden": listed | {"HTMLSpanElement"},
        }
        assert not any(call_stack for _, _, call_stack in rows)


# Members each interface inherits, by the prototype that owns them.
ACCESSOR_PARITY_LEGACY_SETTINGS: List = [
    {"HTMLCanvasElement": ["id", "className", "style", "parentNode"]},
    {"HTMLDocument": ["title"]},
    {"GainNode": ["channelCount"]},
]
ACCESSOR_PARITY_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": owner,
        "instrumentedName": owner,
        "depth": 0,
        "logSettings": _log_settings(
            propertiesToInstrument=members, receiverInterfaces=[interface]
        ),
    }
    for owner, members, interface in [
        ("Element", ["id", "className"], "HTMLCanvasElement"),
        ("HTMLElement", ["style"], "HTMLCanvasElement"),
        ("Node", ["parentNode"], "HTMLCanvasElement"),
        ("Document", ["title"], "HTMLDocument"),
        ("AudioNode", ["channelCount"], "GainNode"),
    ]
]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthInheritedAccessorParity:
    """A receiver-filtered shared accessor records what legacy records for the
    listed interface: nothing less and nothing more."""

    def test_records_exactly_what_legacy_records(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        url = _page_url(server, ACCESSOR_PARITY_PAGE)
        legacy_db = _run_page(
            _legacy_params_with(
                tmp_path_factory.mktemp("accessor_parity_legacy"),
                ACCESSOR_PARITY_LEGACY_SETTINGS,
            ),
            url,
        )
        stealth_db = _run_page(
            _params_with(
                tmp_path_factory.mktemp("accessor_parity_stealth"),
                ACCESSOR_PARITY_STEALTH_SETTINGS,
            ),
            url,
        )
        query = "SELECT DISTINCT symbol, operation, receiver FROM javascript"
        legacy = {
            (symbol, operation)
            for symbol, operation, _ in db_utils.query_db(
                legacy_db, query, as_tuple=True
            )
        }
        rows = db_utils.query_db(stealth_db, query, as_tuple=True)
        stealth = {
            (db_utils.legacy_symbol(symbol, receiver), operation)
            for symbol, operation, receiver in rows
        }
        # Pinned, so that equality cannot hold because both recorded too little.
        assert legacy == {
            ("HTMLCanvasElement.id", "get"),
            ("HTMLCanvasElement.id", "set"),
            ("HTMLCanvasElement.className", "get"),
            ("HTMLCanvasElement.className", "set"),
            ("HTMLCanvasElement.style", "get"),
            ("HTMLCanvasElement.style", "set"),
            ("HTMLCanvasElement.parentNode", "get"),
            ("HTMLDocument.title", "get"),
            ("HTMLDocument.title", "set"),
            ("GainNode.channelCount", "get"),
            ("GainNode.channelCount", "set"),
        }
        assert stealth == legacy
        receivers = {receiver for _, _, receiver in rows}
        assert not receivers & {"HTMLDivElement", "HTMLImageElement"}


# Multiple inherited methods of ONE shared prototype, instrumented together. All
# three resolve to the SAME EventTarget.prototype object, and the stealth
# instrument must hook every one of them.
SHARED_PROTOTYPE_MULTI_STEALTH_SETTINGS: List[Dict] = [
    {
        "object": "EventTarget",
        "instrumentedName": "EventTarget",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": [
                "addEventListener",
                "removeEventListener",
                "dispatchEvent",
            ],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
            "receiverInterfaces": [TARGETED_INTERFACE],
        },
    },
]


@pytest.mark.usefixtures("xpi", "server")
class TestStealthSharedPrototypeMultiMember:
    """B′: ALL methods of one shared prototype are captured, not just the first.

    Guards against a per-prototype gate: a config instrumenting
    several members of one shared prototype (EventTarget.addEventListener,
    .removeEventListener, .dispatchEvent) resolves every member to the SAME
    ``EventTarget.prototype`` object; every one must be hooked, not only the
    first. The probe page calls all three on a
    targeted-interface receiver; all three must be recorded with the right
    ``receiver``.

    Spec: the "Interface-attributed shared-prototype capture" section of
    ``docs/developers/Stealth-Instrumentation.rst``.
    """

    def test_all_shared_prototype_methods_are_captured(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        manager_params, browser_params = _stealth_params(
            tmp_path_factory.mktemp("shared_proto_multi")
        )
        browser_params[0].stealth_js_instrument_settings = (
            SHARED_PROTOTYPE_MULTI_STEALTH_SETTINGS
        )
        db_path = _run_page(
            (manager_params, browser_params),
            _page_url(server, SHARED_PROTOTYPE_MULTI_PAGE),
        )
        pairs = _distinct_symbol_receiver_pairs(db_path)
        expected = {
            ("EventTarget.addEventListener", TARGETED_INTERFACE),
            ("EventTarget.removeEventListener", TARGETED_INTERFACE),
            ("EventTarget.dispatchEvent", TARGETED_INTERFACE),
        }
        missing = expected - pairs
        assert not missing, (
            "not every instrumented member of the shared EventTarget.prototype was "
            "captured — a per-prototype gate dropped all but the "
            f"first. Missing (symbol, receiver) pairs: {sorted(missing)}. "
            f"Recorded pairs: {sorted(pairs)}"
        )


@pytest.mark.usefixtures("xpi", "server")
class TestStealthSweepSharedPrototype:
    """The sweep emits interface-attributed shared-prototype entries for inherited
    members owned by a real interface, and leaves the rest untranslated."""

    def test_sweep_emits_shared_prototype_entry_for_inherited_method(
        self, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """An inherited method on a real interface prototype becomes a
        shared-prototype entry with receiverInterfaces — not an untranslated entry.

        Sweeping a recursive config over ``window.document`` (an EventTarget /
        Node / Document) reaches ``addEventListener``
        (EventTarget.prototype.addEventListener), which is NOT an own name of
        ``HTMLDocument.prototype``. The sweep must emit a single entry instrumenting
        ``EventTarget.addEventListener`` with ``receiverInterfaces`` containing the
        leaf interface (``HTMLDocument``), and must NOT report it as untranslated.
        """
        legacy = [
            {
                "window.document": {
                    "propertiesToInstrument": [],
                    "recursive": True,
                    "depth": 0,
                }
            }
        ]
        stealth_settings, untranslated = legacy_settings_to_stealth(legacy)

        # The generated config must validate against the stealth schema (proves
        # the new receiverInterfaces field is accepted end-to-end).
        clean_stealth_js_instrumentation_settings(stealth_settings)

        shared = [
            e
            for e in stealth_settings
            if e["object"] == "EventTarget"
            and e["logSettings"].get("receiverInterfaces")
            and "addEventListener" in e["logSettings"]["propertiesToInstrument"]
        ]
        assert shared, (
            "the sweep did not emit an interface-attributed shared-prototype entry "
            "for EventTarget.addEventListener reached via window.document; entries: "
            f"{[(e['object'], e['logSettings']['propertiesToInstrument']) for e in stealth_settings]}"
        )
        recv = shared[0]["logSettings"]["receiverInterfaces"]
        assert "HTMLDocument" in recv, (
            "the shared-prototype entry's receiverInterfaces must contain the leaf "
            f"interface HTMLDocument; got {recv}"
        )

        # Consolidation guard: ALL inherited methods of EventTarget must land in
        # ONE entry. Emitting one entry per (owner, member) creates several entries
        # resolving to the SAME EventTarget.prototype; the sweep consolidates them
        # into one so the config stays one entry per prototype. So there must be
        # exactly ONE EventTarget entry,
        # and it must carry the OTHER inherited EventTarget methods alongside
        # addEventListener — not just one.
        all_eventtarget = [e for e in stealth_settings if e["object"] == "EventTarget"]
        assert len(all_eventtarget) == 1, (
            "EventTarget inherited methods were split across multiple entries; the "
            "sweep must consolidate them into one. Entries "
            f"for EventTarget: {[e['logSettings']['propertiesToInstrument'] for e in all_eventtarget]}"
        )
        et_members = set(all_eventtarget[0]["logSettings"]["propertiesToInstrument"])
        assert {
            "addEventListener",
            "removeEventListener",
            "dispatchEvent",
        } <= et_members, (
            "the consolidated EventTarget entry must list every inherited method "
            "(addEventListener, removeEventListener, dispatchEvent), so a single "
            f"entry hooks them all; got {sorted(et_members)}"
        )

        # addEventListener must NOT also appear as untranslated (it is now covered).
        untranslated_paths = {r.path for r in untranslated}
        assert "window.document.addEventListener" not in untranslated_paths, (
            "addEventListener was reported as untranslated despite being covered by an "
            "interface-attributed shared-prototype entry (double-counted)"
        )

    def test_sweep_translates_inherited_accessors(
        self, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """Inherited accessors are hooked on their owner for the document only;
        constants and universal-prototype members are reported."""
        legacy = [
            {
                "window.document": {
                    "propertiesToInstrument": [],
                    "recursive": True,
                    "depth": 0,
                }
            }
        ]
        settings, untranslated = legacy_settings_to_stealth(legacy)
        untranslated_by_path = {r.path: r.reason for r in untranslated}

        assert "window.document.toString" in untranslated_by_path, (
            "the universal-prototype member toString must be untranslated; "
            f"untranslated: {sorted(untranslated_by_path)}"
        )
        assert (
            "universal" in untranslated_by_path["window.document.toString"].lower()
        ), untranslated_by_path["window.document.toString"]

        inherited = {
            (e["object"], member): e["logSettings"]["receiverInterfaces"]
            for e in settings
            if e["instrumentedName"] == "window.document"
            and "receiverInterfaces" in e["logSettings"]
            for member in e["logSettings"]["propertiesToInstrument"]
        }
        for key in [
            ("Document", "URL"),
            ("Document", "cookie"),
            ("Node", "textContent"),
        ]:
            assert inherited[key] == ["HTMLDocument"]
        assert ("Node", "ELEMENT_NODE") not in inherited
        assert "constant" in untranslated_by_path["window.document.ELEMENT_NODE"]

    @pytest.mark.usefixtures("xpi")
    def test_migrated_collection_records_document_cookie(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        settings, _ = legacy_settings_to_stealth(["collection_fingerprinting"])
        db_path = _run_page(
            _params_with(tmp_path_factory.mktemp("migrated_cookie"), settings),
            _page_url(server, COOKIE_PAGE),
        )
        rows = db_utils.query_db(
            db_path,
            "SELECT operation, call_stack FROM javascript WHERE symbol = ?",
            ("window.document.cookie",),
            as_tuple=True,
        )
        assert {operation for operation, _ in rows} == {"get", "set"}
        assert all(call_stack for _, call_stack in rows), rows


# A recursive navigator surface that reaches several interfaces (Navigator,
# Permissions, Geolocation, …), every one of which inherits the universal
# Object.prototype methods (toString, valueOf, …). Used by both the flag-OFF and
# flag-ON universal-capture tests below.
UNIVERSAL_SWEEP_LEGACY_SETTINGS: List = [
    {"window.navigator": {"propertiesToInstrument": [], "recursive": True, "depth": 1}},
]


class TestStealthSweepUniversalPrototypeCapture:
    """Opt-in ``capture_universal_prototype_members`` flag on the sweep.

    By DEFAULT (flag OFF) inherited methods owned by a universal prototype
    (``Object.prototype.toString``/``valueOf``/…) are left untranslated — hooking
    them would fire on every object page-wide for zero tracking signal. A
    researcher who wants strict legacy-``recursive`` parity can opt in: the flag
    routes those universal METHODS into the same interface-attributed
    shared-prototype path used for real interfaces (a single
    ``{object: "Object", …}`` entry with ``receiverInterfaces``), and they are no
    longer untranslated. The universal accessor ``__proto__`` stays untranslated
    regardless.
    """

    def test_flag_off_universal_methods_are_untranslated(self) -> None:
        """DEFAULT (flag OFF): universal-prototype methods stay untranslated, NOT
        captured.

        Pins the unchanged default: ``toString``/``valueOf`` reached via the
        recursive navigator surface appear in the untranslated list with a
        ``universal``-class reason, and NO ``{object: "Object"/"Array"}`` entry is
        emitted. This is the control companion to the flag-ON capture test.
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            UNIVERSAL_SWEEP_LEGACY_SETTINGS
        )
        untranslated_by_path = {r.path: r.reason for r in untranslated}

        for member in ("toString", "valueOf"):
            path = f"window.navigator.{member}"
            assert path in untranslated_by_path, (
                f"with the flag OFF the universal method {member!r} must be "
                f"untranslated; reported untranslated paths: {sorted(untranslated_by_path)}"
            )
            assert "universal" in untranslated_by_path[path].lower(), (
                f"untranslated reason for {path} should name the universal-prototype "
                f"class; got: {untranslated_by_path[path]!r}"
            )

        emitted_universal = {
            e["object"] for e in stealth_settings if e["object"] in {"Object", "Array"}
        }
        assert not emitted_universal, (
            "with the flag OFF the sweep must NOT emit an Object/Array universal-"
            f"prototype entry; emitted: {emitted_universal}"
        )

    def test_flag_on_universal_methods_become_shared_prototype_entry(self) -> None:
        """FLAG ON: universal-prototype methods become an ``{object: "Object"}``
        shared-prototype entry and leave the untranslated list.

        The SAME recursive navigator config, swept with
        ``capture_universal_prototype_members=True``, must:
          * emit exactly one ``{object: "Object"}`` shared-prototype entry whose
            ``propertiesToInstrument`` includes ``toString`` (and the other
            universal Object.prototype methods),
          * carry ``receiverInterfaces`` covering the leaf interfaces the recursive
            surface reached (Navigator, Permissions, …),
          * NOT report those universal methods as untranslated any more, and
          * still leave the universal ACCESSOR ``__proto__`` untranslated.

        With the flag OFF (the companion test above) these members are
        untranslated and there is no Object entry; with the flag ON they are
        captured here.
        """
        stealth_settings, untranslated = legacy_settings_to_stealth(
            UNIVERSAL_SWEEP_LEGACY_SETTINGS,
            capture_universal_prototype_members=True,
        )
        untranslated_paths = {r.path for r in untranslated}

        object_entries = [e for e in stealth_settings if e["object"] == "Object"]
        assert len(object_entries) == 1, (
            "the flag must emit exactly ONE consolidated Object shared-prototype "
            "entry (one entry hooking every member); "
            f"got {len(object_entries)} Object entries"
        )
        entry = object_entries[0]
        assert entry["instrumentedName"] == "Object" and entry["depth"] == 0

        members = set(entry["logSettings"]["propertiesToInstrument"])
        assert {"toString", "valueOf"} <= members, (
            "the Object shared-prototype entry must carry the universal methods "
            f"(toString, valueOf, …); got {sorted(members)}"
        )

        receiver_interfaces = set(entry["logSettings"].get("receiverInterfaces", []))
        assert {"Navigator", "Permissions"} <= receiver_interfaces, (
            "receiverInterfaces must cover the leaf interfaces the recursive "
            f"surface reached (Navigator, Permissions, …); got "
            f"{sorted(receiver_interfaces)}"
        )

        # No universal METHOD reached this way may remain untranslated (they are now
        # captured); the companion flag-OFF test asserts the opposite default.
        for member in ("toString", "valueOf"):
            path = f"window.navigator.{member}"
            assert path not in untranslated_paths, (
                f"with the flag ON the universal method {member!r} must NOT be "
                f"untranslated (it is now captured); untranslated paths: {sorted(untranslated_paths)}"
            )

        assert "window.navigator.__proto__" in untranslated_paths, (
            "the universal ACCESSOR __proto__ must stay untranslated even with the flag "
            f"ON (it covers methods); untranslated paths: "
            f"{sorted(untranslated_paths)}"
        )

    def test_flag_on_generated_config_validates(self) -> None:
        """The flag-ON output, including the Object entry, passes schema validation.

        This is a CONFIG-SHAPE check only
        (``clean_stealth_js_instrumentation_settings``); it proves
        the generated entry is well-formed, NOT that it captures correctly at
        runtime. The end-to-end runtime behaviour — navigator.toString() recorded,
        a <div>'s toString() dropped, and no reentrancy hang — is asserted
        separately by ``test_flag_on_universal_capture_runs_and_filters``.
        """
        stealth_settings, _ = legacy_settings_to_stealth(
            UNIVERSAL_SWEEP_LEGACY_SETTINGS,
            capture_universal_prototype_members=True,
        )
        clean_stealth_js_instrumentation_settings(stealth_settings)

    @pytest.mark.usefixtures("xpi")
    def test_flag_on_universal_capture_runs_and_filters(
        self, tmp_path_factory: pytest.TempPathFactory, server: ServerUrls
    ) -> None:
        """RUNTIME proof of the flag: capture, filter, and no reentrancy.

        Sweeps the recursive navigator config with the flag ON, runs a STEALTH
        crawl with the generated config over a probe page that calls
        ``navigator.toString()`` (interface Navigator, IN ``receiverInterfaces``)
        and ``someDiv.toString()`` (HTMLDivElement, NOT in it), and asserts:

        (a) the navigator call IS recorded under the static symbol
            ``Object.toString`` with the receiver interface ``Navigator`` in the
            dedicated ``receiver`` column (the universal method was actually
            hooked and attributed by receiver);
        (b) the div call is NOT recorded — no ``Object.toString`` row whose
            ``receiver`` is ``HTMLDivElement`` (the instrument's receiver filter
            works on the UNIVERSAL method, not just real interfaces);
        (c) the crawl COMPLETES — the probe reaches its ``data-results`` sentinel
            (read back via ``ReadDetectionResults``). Wrapping
            ``Object.prototype.toString`` means the instrument's own
            ``serializeObject``/``JSON.stringify`` re-enter the wrapped method while
            building each log record would re-enter the wrapped method if the
            instrument ran page code. A reentrancy hang or stack blow-up would
            surface here
            as the crawl never finishing / no sentinel.

        This is the runtime counterpart to the config-shape tests above and the
        evidence for the flag's actual effect.
        """
        stealth_settings, _ = legacy_settings_to_stealth(
            UNIVERSAL_SWEEP_LEGACY_SETTINGS,
            capture_universal_prototype_members=True,
        )

        # The Object shared-prototype entry must carry Navigator (so the navigator
        # call is recorded) and must NOT carry HTMLDivElement (so the div call is
        # dropped). Pin both preconditions so a config regression can't make the
        # runtime assertions below vacuously pass.
        object_entries = [e for e in stealth_settings if e["object"] == "Object"]
        assert len(object_entries) == 1, (
            "expected exactly one Object shared-prototype entry from the flag-ON "
            f"sweep; got {len(object_entries)}"
        )
        recv_interfaces = set(
            object_entries[0]["logSettings"].get("receiverInterfaces", [])
        )
        assert "Navigator" in recv_interfaces, (
            "Navigator must be in the Object entry's receiverInterfaces for the "
            f"navigator.toString() call to be recorded; got {sorted(recv_interfaces)}"
        )
        assert "HTMLDivElement" not in recv_interfaces, (
            "HTMLDivElement must NOT be in receiverInterfaces (the navigator surface "
            "never reaches it) or the div-drop assertion would be vacuous; got "
            f"{sorted(recv_interfaces)}"
        )

        params = _params_with(
            tmp_path_factory.mktemp("universal_runtime"), stealth_settings
        )
        # ReadDetectionResults reads the page's #results sentinel and ships it into
        # the crawl DB; its presence proves the page (and the instrumented toString
        # path) ran to completion with no reentrancy hang/blow-up.
        results = _collect_results(params, _page_url(server, UNIVERSAL_TOSTRING_PAGE))
        assert results.get("done") is True, (
            "the probe page did not reach its sentinel — the crawl did not complete "
            "(possible reentrancy hang/blow-up from wrapping Object.prototype."
            f"toString); self-report: {results!r}"
        )

        pairs = _distinct_symbol_receiver_pairs(
            params[0].data_directory / "crawl-data.sqlite"
        )
        # (a) navigator.toString() captured under the static universal symbol with
        # the Navigator receiver attributed.
        assert ("Object.toString", "Navigator") in pairs, (
            "the flag-ON universal capture did not record navigator.toString() as "
            "symbol='Object.toString' with receiver='Navigator'; recorded "
            f"(symbol, receiver) pairs: {sorted(pairs)}"
        )
        # (b) someDiv.toString() dropped by the instrument's receiver filter — no
        # Object.toString row attributed to HTMLDivElement.
        assert ("Object.toString", "HTMLDivElement") not in pairs, (
            "the instrument's receiver filter did not drop the non-targeted "
            "HTMLDivElement toString() call; an Object.toString row was attributed "
            f"to HTMLDivElement. Recorded pairs: {sorted(pairs)}"
        )
        divs = {recv for (sym, recv) in pairs if sym == "Object.toString"}
        assert divs == {"Navigator"}, (
            "Object.toString must be recorded for the Navigator receiver only; the "
            f"receiver filter let other interfaces through: {sorted(divs)}"
        )

    def test_function_universal_methods_are_gated_like_object_and_array(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """All THREE universal constructors (Object/Function/Array) are gated by the
        flag consistently — Function is not special-cased into always-capture.

        Function-owned inherited members are vanishingly rare in real configs (a
        function node's leaf own-set already IS Function.prototype's own names, so
        ``call``/``apply``/``bind`` are covered by its leaf entry, not as inherited
        members). To exercise the classification deterministically without depending
        on that, this test feeds the sweep a SYNTHETIC walk result via a fake driver:
        one leaf node that inherits a METHOD owned by ``Function`` (``bind``) and a
        METHOD owned by ``Object`` (``toString``), both reported by the walk as
        ``realInterface=True`` (as they are when reached via a real page object,
        where the page-realm prototype identity differs from the content script's —
        see the module docstring).

        Gating contract: the inherited-member branch must NOT admit a
        ``realInterface`` method merely because its owner is not Object/Array, so a
        ``Function``-owned ``bind`` must not be captured in both flag states.
        ``Function`` is treated as a universal owner like ``Object``/``Array``:
          * flag OFF  -> ``bind`` (Function) AND ``toString`` (Object) are
                         untranslated; no ``{object: "Function"|"Object"}``
                         shared-prototype entry.
          * flag ON   -> both become consolidated shared-prototype entries.
        """
        # One leaf node (a fictional "Widget" interface) whose chain inherits a
        # Function-owned method (bind) and an Object-owned method (toString).
        synthetic = {
            "reached": [
                {
                    "instrumentedName": "window.widget",
                    "constructorName": "Widget",
                    "propertyNames": ["doThing", "bind", "toString"],
                    # Leaf own-set: only the interface's own method.
                    "stealthOwnNames": ["doThing"],
                    "inheritedOwners": [
                        {
                            "member": "bind",
                            "owner": "Function",
                            "realInterface": True,
                            "isFunction": True,
                        },
                        {
                            "member": "toString",
                            "owner": "Object",
                            "realInterface": True,
                            "isFunction": True,
                        },
                    ],
                }
            ],
            "errors": [],
        }

        class _FakeDriver:
            def get(self, _url: str) -> None:
                pass

            def execute_script(self, _js: str, _arg: Any) -> str:
                return json.dumps(synthetic)

            def quit(self) -> None:
                pass

        monkeypatch.setattr(
            "openwpm.utilities.js_settings_migrator._launch_browser",
            lambda _binary: _FakeDriver(),
        )

        legacy = [{"window.widget": {"propertiesToInstrument": [], "recursive": False}}]

        # Flag OFF: both universal methods are untranslated; no Function/Object entry.
        off_settings, off_untranslated = legacy_settings_to_stealth(
            legacy, firefox_binary="unused"
        )
        off_untranslated_paths = {r.path for r in off_untranslated}
        assert "window.widget.bind" in off_untranslated_paths, (
            "with the flag OFF a Function-owned inherited method must be untranslated "
            "(gated like Object/Array), not captured; untranslated: "
            f"{sorted(off_untranslated_paths)}"
        )
        assert "window.widget.toString" in off_untranslated_paths
        off_universal_objects = {
            e["object"] for e in off_settings if e["object"] in {"Object", "Function"}
        }
        assert not off_universal_objects, (
            "with the flag OFF the sweep must NOT emit a Function/Object universal "
            f"shared-prototype entry; emitted: {off_universal_objects}"
        )

        # Flag ON: both become consolidated shared-prototype entries; Function is
        # captured exactly like Object — consistent gating.
        on_settings, on_untranslated = legacy_settings_to_stealth(
            legacy,
            firefox_binary="unused",
            capture_universal_prototype_members=True,
        )
        on_untranslated_paths = {r.path for r in on_untranslated}
        function_entries = [e for e in on_settings if e["object"] == "Function"]
        assert len(function_entries) == 1, (
            "with the flag ON a Function-owned method must be captured as a single "
            "consolidated {object: 'Function'} shared-prototype entry (gated like "
            f"Object/Array); Function entries: {function_entries}"
        )
        assert "bind" in function_entries[0]["logSettings"]["propertiesToInstrument"]
        assert "window.widget.bind" not in on_untranslated_paths, (
            "with the flag ON the Function-owned method must NOT remain untranslated "
            f"(it is now captured); untranslated: {sorted(on_untranslated_paths)}"
        )
        # The Object-owned method is captured the same way — confirming all three
        # universal constructors share one gating path.
        object_entries = [e for e in on_settings if e["object"] == "Object"]
        assert len(object_entries) == 1 and (
            "toString" in object_entries[0]["logSettings"]["propertiesToInstrument"]
        )


def test_narrow_shared_members_keep_their_own_receivers() -> None:
    """Different members of one prototype, requested on different interfaces,
    are each recorded for the interface that asked for them only."""
    settings, untranslated = legacy_settings_to_stealth(
        [
            {"window.document": ["addEventListener"]},
            {"window.document.body": ["dispatchEvent"]},
        ]
    )
    assert [
        (
            e["object"],
            e["logSettings"]["propertiesToInstrument"],
            e["logSettings"]["receiverInterfaces"],
        )
        for e in settings
    ] == [
        ("EventTarget", ["addEventListener"], ["HTMLDocument"]),
        ("EventTarget", ["dispatchEvent"], ["HTMLBodyElement"]),
    ]
    assert untranslated == []


# A synthetic walk result: ONE reached node on a real, non-universal interface
# (EventTarget) that inherits the three base Function.prototype methods
# (call/apply/bind) from a prototype whose constructor.name is "Function". The
# node's OWN names do NOT include them, so they are classified as inherited
# members. With "Function" in UNIVERSAL_PROTOTYPE_CONSTRUCTORS they must be left
# UNTRANSLATED (instrumenting them would fire on virtually every callable page-wide);
# this fake exercises that classification gate with no browser.
_FUNCTION_UNIVERSAL_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.eventTarget",
            "constructorName": "EventTarget",
            # own names of the leaf prototype (none of call/apply/bind)
            "stealthOwnNames": ["addEventListener"],
            # legacy requested the own method plus the three inherited Function
            # base-prototype methods
            "propertyNames": ["addEventListener", "call", "apply", "bind"],
            "inheritedOwners": [
                {
                    "member": "call",
                    "owner": "Function",
                    "realInterface": True,
                    "isFunction": True,
                },
                {
                    "member": "apply",
                    "owner": "Function",
                    "realInterface": True,
                    "isFunction": True,
                },
                {
                    "member": "bind",
                    "owner": "Function",
                    "realInterface": True,
                    "isFunction": True,
                },
            ],
        }
    ],
}


class _FakeWalkDriver:
    """Stand-in Selenium driver: ``execute_script`` returns a canned walk JSON,
    so the sweep's classification runs with no real Firefox."""

    def __init__(self, walk: Dict) -> None:
        self._walk = walk

    def get(self, _url: str) -> None:
        pass

    def execute_script(self, _script: str, _arg: object) -> str:
        return json.dumps(self._walk)

    def quit(self) -> None:
        pass


class TestStealthSweepFunctionUniversalDefault:
    """Pin the DEFAULT-OFF classification of universal Function.prototype members.

    With the default config (no opt-in universal-capture flag), inherited
    ``Function.prototype`` members (call/apply/bind) MUST be left untranslated, not
    captured page-wide. This guards ``UNIVERSAL_PROTOTYPE_CONSTRUCTORS``: a future
    edit dropping ``"Function"`` from that set would silently re-classify these as
    interface-attributed shared-prototype entries (page-wide capture) — this test
    goes red instead. Driven by a synthetic walk so it needs no browser.
    """

    @pytest.mark.pyonly
    def test_function_prototype_members_untranslated_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            js_settings_migrator,
            "_launch_browser",
            lambda _binary: _FakeWalkDriver(_FUNCTION_UNIVERSAL_WALK),
        )
        legacy = [
            {
                "window.eventTarget": {
                    "propertiesToInstrument": [
                        "addEventListener",
                        "call",
                        "apply",
                        "bind",
                    ],
                    "recursive": False,
                    "depth": 0,
                }
            }
        ]
        stealth_settings_out, untranslated = legacy_settings_to_stealth(
            legacy, firefox_binary="unused"
        )

        untranslated_by_path = {r.path: r.reason for r in untranslated}
        for member in ("call", "apply", "bind"):
            path = f"window.eventTarget.{member}"
            assert path in untranslated_by_path, (
                f"inherited Function.prototype member {member!r} must be untranslated "
                f"by default (got untranslated paths {sorted(untranslated_by_path)})"
            )
            assert (
                "universal" in untranslated_by_path[path].lower()
            ), untranslated_by_path[path]

        # And they must NOT have leaked into a page-wide capture entry: no emitted
        # stealth entry may instrument call/apply/bind. (Dropping "Function" from
        # UNIVERSAL_PROTOTYPE_CONSTRUCTORS makes exactly this assertion fail.)
        captured = {
            prop
            for entry in stealth_settings_out
            for prop in entry["logSettings"].get("propertiesToInstrument", [])
        }
        assert not ({"call", "apply", "bind"} & captured), (
            "Function.prototype base methods were captured page-wide instead of "
            f"left untranslated; captured properties: {sorted(captured)}"
        )


_PREVENT_SETS_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.navigator",
            "constructorName": "Navigator",
            "stealthOwnNames": ["userAgent"],
            "propertyNames": ["userAgent"],
            "inheritedOwners": [],
        }
    ],
}


class TestStealthSweepDropsPreventSets:
    """Stealth has no ``preventSets``, so the sweep drops it and warns.

    Driven by a synthetic walk so it needs no browser.
    """

    @pytest.mark.pyonly
    def test_prevent_sets_is_dropped_and_warned(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            js_settings_migrator,
            "_launch_browser",
            lambda _binary: _FakeWalkDriver(_PREVENT_SETS_WALK),
        )
        legacy = [
            {
                "window.navigator": {
                    "propertiesToInstrument": ["userAgent"],
                    "preventSets": True,
                    "recursive": False,
                    "depth": 0,
                }
            }
        ]
        with caplog.at_level(logging.WARNING, logger="openwpm"):
            stealth_settings_out, untranslated = legacy_settings_to_stealth(
                legacy, firefox_binary="unused"
            )

        assert stealth_settings_out
        assert [(u.category, u.action_required) for u in untranslated] == [
            ("preventSets", True)
        ]
        clean_stealth_js_instrumentation_settings(stealth_settings_out)

        # The drop is surfaced, naming the requesting legacy path.
        assert any(
            "preventSets" in rec.message and "window.navigator" in rec.message
            for rec in caplog.records
        ), (
            "the sweep must warn that preventSets was dropped, naming the path; "
            f"got warnings: {[rec.message for rec in caplog.records]}"
        )


# --------------------------------------------------------------------------- #
# GOLDEN migration tests: pin the EXACT legacy -> stealth migration output
# for a small representative table of configs, so a future migrator change cannot
# silently drift the emitted stealth config or the UntranslatedEntry list.
#
# All cases are driven by a SYNTHETIC walk through ``_FakeWalkDriver`` (the same
# mocked-sweep pattern the other ``TestStealthSweep*`` classes use), so they run
# under ``-m pyonly`` with no real Firefox: the only browser-dependent step
# (``_launch_browser`` + the live object-graph walk) is replaced by a canned walk
# result, and the deterministic Python classification/emit logic under test runs
# unchanged. Each case fixes BOTH halves of the migrator's return tuple — the
# emitted ``stealth_settings`` list AND the ``UntranslatedEntry`` list.
# --------------------------------------------------------------------------- #


def _run_sweep_with_walk(
    monkeypatch: pytest.MonkeyPatch,
    walk: Dict,
    legacy: List[Any],
    **kwargs: Any,
) -> Tuple[List[Dict[str, Any]], List[UntranslatedEntry]]:
    """Drive ``legacy_settings_to_stealth`` against a canned ``walk`` (no browser).

    Patches ``_launch_browser`` to return a ``_FakeWalkDriver`` whose
    ``execute_script`` yields ``walk``; everything downstream (classification,
    shared-prototype consolidation, untranslated reporting) is the real code.
    """
    monkeypatch.setattr(
        js_settings_migrator,
        "_launch_browser",
        lambda _binary: _FakeWalkDriver(walk),
    )
    return legacy_settings_to_stealth(legacy, firefox_binary="unused", **kwargs)


# A clean, fully translatable narrow request: a single interface-typed leaf node
# whose requested member is its OWN prototype member (no inheritance, no
# untranslatable nodes). The narrow request must stay narrow (explicit
# propertiesToInstrument, NOT [] which stealth reads as "instrument everything").
_GOLDEN_CLEAN_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.navigator",
            "constructorName": "Navigator",
            # Navigator.prototype has these own members; legacy only asked for one.
            "stealthOwnNames": ["userAgent", "platform"],
            "propertyNames": ["userAgent"],
            "inheritedOwners": [],
        }
    ],
}
_GOLDEN_CLEAN_LEGACY: List[Any] = [{"window.navigator": ["userAgent"]}]
_GOLDEN_CLEAN_EXPECTED_SETTINGS: List[Dict[str, Any]] = [
    {
        "object": "Navigator",
        "instrumentedName": "window.navigator",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": ["userAgent"],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
            "overwrittenProperties": [],
        },
    }
]


# An untranslatable plain-object node: the resolved node's ``constructor.name`` is
# ``Array`` (a plain container, not a global interface with a hookable prototype),
# so the WHOLE node is surfaced as an UntranslatedEntry and emits NO stealth entry.
_GOLDEN_UNTRANSLATABLE_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.navigator.languages",
            "constructorName": "Array",
            "stealthOwnNames": None,
            "propertyNames": ["length"],
            "inheritedOwners": [],
        }
    ],
}
_GOLDEN_UNTRANSLATABLE_LEGACY: List[Any] = [{"window.navigator.languages": []}]
_GOLDEN_UNTRANSLATABLE_EXPECTED_SETTINGS: List[Dict[str, Any]] = []
_GOLDEN_UNTRANSLATABLE_EXPECTED_UNTRANSLATED = [
    UntranslatedEntry(
        path="window.navigator.languages",
        reason=(
            "constructor is 'Array' (Object/Array/unknown); no global interface "
            "prototype for stealth to hook, so the node cannot be expressed as a "
            "stealth entry"
        ),
        category="container",
        action_required=True,
    )
]


# Two leaves that each request a DIFFERENT inherited method of the SAME owner:
# one entry per receiver set.
_GOLDEN_DISJOINT_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.document",
            "constructorName": "HTMLDocument",
            "stealthOwnNames": ["createElement"],
            "propertyNames": ["addEventListener"],
            "inheritedOwners": [
                {
                    "member": "addEventListener",
                    "owner": "EventTarget",
                    "realInterface": True,
                    "isFunction": True,
                }
            ],
        },
        {
            "instrumentedName": "window.document.body",
            "constructorName": "HTMLBodyElement",
            "stealthOwnNames": ["text"],
            "propertyNames": ["dispatchEvent"],
            "inheritedOwners": [
                {
                    "member": "dispatchEvent",
                    "owner": "EventTarget",
                    "realInterface": True,
                    "isFunction": True,
                }
            ],
        },
    ],
}
_GOLDEN_DISJOINT_LEGACY: List[Any] = [
    {"window.document": ["addEventListener"]},
    {"window.document.body": ["dispatchEvent"]},
]


_GOLDEN_DISJOINT_EXPECTED_SETTINGS: List[Dict[str, Any]] = [
    {
        "object": "EventTarget",
        "instrumentedName": "EventTarget",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": [member],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
            "receiverInterfaces": [interface],
        },
    }
    for member, interface in [
        ("addEventListener", "HTMLDocument"),
        ("dispatchEvent", "HTMLBodyElement"),
    ]
]


# Instance-own member of a [Global] object. window.fetch is an OWN property of the
# window INSTANCE (WebIDL [Global] members are installed on the global object
# itself), absent from Window.prototype. The constructor-prototype leaf entry
# (object="Window", depth 0) resolves to Window.prototype and misses it, and
# inheritedOwners (walking the prototype chain ABOVE the instance) never sees it —
# so it arrives with owner=None, which the migrator once dropped as "absent". The
# walk now marks it instance-own (instanceOwnNames) and instance-resolvable
# (instanceObjectName), so the sweep emits a dedicated instance-resolved entry
# (object="window", depth 0) — the same convention the bundled default uses for
# window.name/localStorage. Regression pin for the migrator walk-resolution gap.
_GOLDEN_INSTANCE_OWN_WALK: Dict[str, Any] = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window",
            "constructorName": "Window",
            # Window.prototype's OWN names do NOT include fetch (it is instance-own).
            "stealthOwnNames": ["length", "document"],
            # fetch is an OWN property of the window INSTANCE.
            "instanceOwnNames": ["fetch", "length", "document"],
            "instanceObjectName": "window",
            "propertyNames": ["fetch"],
            "inheritedOwners": [],
        }
    ],
}
_GOLDEN_INSTANCE_OWN_LEGACY: List[Any] = [{"window": ["fetch"]}]
_GOLDEN_INSTANCE_OWN_EXPECTED_SETTINGS: List[Dict[str, Any]] = [
    {
        "object": "window",
        "instrumentedName": "window",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": ["fetch"],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
            "overwrittenProperties": [],
        },
    }
]


class TestStealthSweepInstanceOwnGlobalMember:
    """The instance-own [Global] member path (regression for the walk gap).

    ``window.fetch`` (and structurally-similar WebIDL ``[Global]`` members —
    ``atob``, ``setTimeout``, ...) live as OWN properties of the window INSTANCE,
    not on ``Window.prototype``. The migrator once dropped them as "absent" because
    the prototype-chain walk never inspects the instance's own properties. The
    sweep must instead emit a dedicated instance-resolved ``{object: "window",
    depth: 0}`` entry that instruments them, and must NOT report ``window.fetch``
    as untranslated. Driven by a synthetic walk (no browser).
    """

    def test_instance_own_member_translates_and_is_not_untranslated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings, untranslated = _run_sweep_with_walk(
            monkeypatch,
            _GOLDEN_INSTANCE_OWN_WALK,
            _GOLDEN_INSTANCE_OWN_LEGACY,
        )
        assert settings == _GOLDEN_INSTANCE_OWN_EXPECTED_SETTINGS, (
            "window.fetch (instance-own [Global] member) did not translate to the "
            f"expected instance-resolved entry; got {settings}"
        )
        assert not any(r.path == "window.fetch" for r in untranslated), (
            "window.fetch must NOT be surfaced as untranslated once the walk "
            f"resolves it as an instance-own member; got {untranslated}"
        )
        # And no over-broad leaf entry: the constructor-prototype leaf (which would
        # resolve Window.prototype and miss fetch) must be suppressed, not emitted
        # with an empty (== instrument-everything) propertiesToInstrument.
        assert all(
            e["object"] != "Window" for e in settings
        ), f"an unwanted Window.prototype leaf entry was emitted: {settings}"


@pytest.mark.parametrize(
    "walk, legacy, expected_settings, expected_untranslated",
    [
        pytest.param(
            _GOLDEN_CLEAN_WALK,
            _GOLDEN_CLEAN_LEGACY,
            _GOLDEN_CLEAN_EXPECTED_SETTINGS,
            [],
            id="clean-translatable-narrow",
        ),
        pytest.param(
            _GOLDEN_UNTRANSLATABLE_WALK,
            _GOLDEN_UNTRANSLATABLE_LEGACY,
            _GOLDEN_UNTRANSLATABLE_EXPECTED_SETTINGS,
            _GOLDEN_UNTRANSLATABLE_EXPECTED_UNTRANSLATED,
            id="untranslatable-plain-object",
        ),
        pytest.param(
            _GOLDEN_DISJOINT_WALK,
            _GOLDEN_DISJOINT_LEGACY,
            _GOLDEN_DISJOINT_EXPECTED_SETTINGS,
            [],
            id="disjoint-shared-prototype",
        ),
        pytest.param(
            _GOLDEN_INSTANCE_OWN_WALK,
            _GOLDEN_INSTANCE_OWN_LEGACY,
            _GOLDEN_INSTANCE_OWN_EXPECTED_SETTINGS,
            [],
            id="instance-own-global-member",
        ),
    ],
)
@pytest.mark.pyonly
def test_migration_golden_table(
    monkeypatch: pytest.MonkeyPatch,
    walk: Dict,
    legacy: List[Any],
    expected_settings: List[Dict[str, Any]],
    expected_untranslated: List[UntranslatedEntry],
) -> None:
    """Pin legacy -> stealth migration input->output exactly.

    For each (legacy ``js_instrument_settings`` input, canned walk) pair, assert
    the EXACT migrated stealth config AND the EXACT ``UntranslatedEntry`` list. A
    migrator change that drifts either half goes red here. Driven by a synthetic
    walk so it runs under ``-m pyonly`` with no real Firefox.
    """
    settings, untranslated = _run_sweep_with_walk(monkeypatch, walk, legacy)
    assert settings == expected_settings
    assert untranslated == expected_untranslated
    assert clean_stealth_js_instrumentation_settings(settings) == settings


def test_requested_prototype_is_recorded_for_derived_interfaces() -> None:
    """Legacy redefines the member on the prototype, which they inherit from; an
    instance has only its own interface."""
    settings, _ = legacy_settings_to_stealth(
        [{"HTMLMediaElement": ["click"]}, {"window.document": ["addEventListener"]}]
    )
    assert {
        e["object"]: e["logSettings"].get("receiverInterfaces") for e in settings
    } == {
        "HTMLElement": ["HTMLAudioElement", "HTMLMediaElement", "HTMLVideoElement"],
        "EventTarget": ["HTMLDocument"],
    }


def _inheriting_node(path: str, ctor: str, *accessors: Tuple[str, str]) -> Dict:
    return {
        "instrumentedName": path,
        "constructorName": ctor,
        "stealthOwnNames": [],
        "propertyNames": [member for _, member in accessors],
        "inheritedOwners": [
            {
                "member": member,
                "owner": owner,
                "realInterface": True,
                "isFunction": False,
                "isAccessor": True,
            }
            for owner, member in accessors
        ],
    }


@pytest.mark.pyonly
def test_migration_of_inherited_accessors(monkeypatch: pytest.MonkeyPatch) -> None:
    """An accessor keeps the only instance path reaching it as its label, and
    otherwise takes its owner's name. Members share an entry only when their
    receivers and flags are the same."""
    walk = {
        "errors": [],
        "reached": [
            _inheriting_node(
                "AudioContext", "AudioContext", ("BaseAudioContext", "sampleRate")
            ),
            _inheriting_node(
                "OfflineAudioContext",
                "OfflineAudioContext",
                ("BaseAudioContext", "sampleRate"),
                ("BaseAudioContext", "currentTime"),
            ),
            _inheriting_node(
                "window.document",
                "HTMLDocument",
                ("Document", "cookie"),
                ("Node", "textContent"),
            ),
        ],
    }
    settings, untranslated = _run_sweep_with_walk(
        monkeypatch,
        walk,
        [
            "AudioContext",
            {"OfflineAudioContext": {"logFunctionGets": True}},
            {
                "window.document": {
                    "propertiesToInstrument": ["cookie", "textContent"],
                    "logCallStack": True,
                }
            },
        ],
    )
    assert clean_stealth_js_instrumentation_settings(settings) == settings
    assert untranslated == []
    assert [
        (
            e["object"],
            e["instrumentedName"],
            e["logSettings"]["propertiesToInstrument"],
            e["logSettings"]["receiverInterfaces"],
            [f for f, on in e["logSettings"].items() if on is True],
        )
        for e in settings
    ] == [
        (
            "BaseAudioContext",
            "BaseAudioContext",
            ["sampleRate"],
            ["AudioContext", "OfflineAudioContext"],
            ["logFunctionGets"],
        ),
        (
            "BaseAudioContext",
            "BaseAudioContext",
            ["currentTime"],
            ["OfflineAudioContext"],
            ["logFunctionGets"],
        ),
        (
            "Document",
            "window.document",
            ["cookie"],
            ["HTMLDocument"],
            ["logCallStack"],
        ),
        (
            "Node",
            "window.document",
            ["textContent"],
            ["HTMLDocument"],
            ["logCallStack"],
        ),
    ]


def test_excluded_member_requested_by_a_second_entry_is_valid() -> None:
    settings, _ = legacy_settings_to_stealth(
        [
            {"window.navigator": {"recursive": True, "depth": 1}},
            {"window.navigator.permissions": {"excludedProperties": ["query"]}},
            {
                "Screen": {
                    "excludedProperties": ["width", "probe"],
                    "nonExistingPropertiesToInstrument": ["probe", "other"],
                }
            },
        ]
    )
    assert clean_stealth_js_instrumentation_settings(settings) == settings
    by_object = {e["object"]: e["logSettings"] for e in settings}
    assert "query" in by_object["Permissions"]["propertiesToInstrument"]
    screen = by_object["Screen"]
    assert "height" in screen["propertiesToInstrument"]
    assert "width" not in screen["propertiesToInstrument"]
    assert screen["nonExistingPropertiesToInstrument"] == ["other"]


def test_object_requested_by_two_entries_keeps_the_flags_of_both() -> None:
    settings, _ = legacy_settings_to_stealth(
        [
            {
                "window": {
                    "propertiesToInstrument": ["navigator"],
                    "recursive": True,
                    "depth": 1,
                    "logCallStack": True,
                }
            },
            {
                "window.navigator": {
                    "propertiesToInstrument": ["userAgent"],
                    "logFunctionGets": True,
                }
            },
        ]
    )
    flags = {
        member: (e["logSettings"]["logCallStack"], e["logSettings"]["logFunctionGets"])
        for e in settings
        if e["object"] == "Navigator"
        for member in e["logSettings"]["propertiesToInstrument"]
    }
    assert flags.pop("userAgent") == (True, True)
    assert "platform" in flags
    assert set(flags.values()) == {(True, False)}


def test_member_requested_through_aliases_is_listed_once() -> None:
    probe = {"nonExistingPropertiesToInstrument": ["probe"]}
    settings, untranslated = legacy_settings_to_stealth(
        [
            "window.fetch",
            {"window.self.fetch": {"logCallStack": True}},
            {"window.navigator": {"propertiesToInstrument": ["userAgent"], **probe}},
            {"Navigator": {"propertiesToInstrument": ["platform"], **probe}},
        ]
    )
    assert [
        (
            e["object"],
            e["instrumentedName"],
            e["logSettings"]["propertiesToInstrument"],
            e["logSettings"]["nonExistingPropertiesToInstrument"],
            e["logSettings"]["logCallStack"],
        )
        for e in settings
    ] == [
        ("window", "window", ["fetch"], [], True),
        ("Navigator", "window.navigator", ["userAgent"], ["probe"], False),
        ("Navigator", "Navigator", ["platform"], [], False),
    ]
    assert {(u.path, u.category) for u in untranslated} == {
        ("window.self.fetch", "renamed"),
        ("Navigator.probe", "renamed"),
    }


def test_cli_exits_2_when_the_migration_cannot_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "legacy.json"
    config.write_text('["window.fetch"]')
    for option, value, message in (
        ("--firefox-binary", "no-firefox", "not a Firefox executable"),
        ("--output", "no-dir/out.json", "No such file"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            js_settings_migrator._main([str(config), option, str(tmp_path / value)])
        assert exit_info.value.code == 2
        assert message in capsys.readouterr().err


def test_own_members_of_an_instance_are_filtered_by_receiver() -> None:
    """Unless its interface is requested too, or no other interface has them."""

    def receivers(*legacy: Any) -> Dict[str, Optional[List[str]]]:
        settings, _ = legacy_settings_to_stealth(list(legacy))
        return {
            member: e["logSettings"].get("receiverInterfaces")
            for e in settings
            for member in e["logSettings"]["propertiesToInstrument"]
        }

    forms = {"window.document.forms": ["item", "length"]}
    assert receivers(forms, {"window.navigator": ["userAgent"]}) == {
        "item": ["HTMLCollection"],
        "length": ["HTMLCollection"],
        "userAgent": None,
    }
    assert receivers(forms, {"HTMLCollection": ["item"]}) == {
        "item": None,
        "length": ["HTMLCollection"],
    }
    assert receivers(forms, {"HTMLFormControlsCollection": ["item"]}) == {
        "item": ["HTMLCollection", "HTMLFormControlsCollection"],
        "length": ["HTMLCollection"],
    }


@pytest.mark.pyonly
def test_invalid_output_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        js_settings_migrator, "_drop_duplicate_members", lambda *_: [{}]
    )
    with pytest.raises(RuntimeError, match="invalid settings"):
        _run_sweep_with_walk(monkeypatch, _GOLDEN_CLEAN_WALK, _GOLDEN_CLEAN_LEGACY)


def test_recursion_over_document_terminates() -> None:
    """The document graph is cyclic: each object is walked once, and a repeated
    path is reported as recorded under the first one."""
    settings, untranslated = legacy_settings_to_stealth(
        [{"window.document": {"recursive": True}}]
    )
    assert clean_stealth_js_instrumentation_settings(settings) == settings
    labels = {e["instrumentedName"] for e in settings}
    assert {
        "window.document.documentElement",
        "window.document.defaultView.navigator",
    } <= labels
    assert "Promise" not in {e["object"] for e in settings}
    window = [e for e in settings if e["object"] == "window"]
    assert len(window) == 1
    assert "fetch" in window[0]["logSettings"]["propertiesToInstrument"]
    reasons = {u.path: u.reason for u in untranslated}
    assert "window.document" in reasons["window.document.defaultView.document"]
    assert "Promise" in reasons["window.document.fonts.ready"]


def test_recursion_revisits_a_root_requested_in_part() -> None:
    settings, untranslated = legacy_settings_to_stealth(
        [
            {
                "window": {
                    "propertiesToInstrument": ["document"],
                    "recursive": True,
                    "depth": 3,
                }
            }
        ]
    )
    members = {
        (e["object"], member)
        for e in settings
        for member in e["logSettings"]["propertiesToInstrument"]
    }
    assert {
        ("Navigator", "userAgent"),
        ("Screen", "width"),
        ("Crypto", "getRandomValues"),
        ("window", "fetch"),
    } <= members
    assert "window.document.defaultView" not in {u.path for u in untranslated}


_ALIAS_WALK = {
    "errors": [],
    "aliases": [{"path": "window.navigator.self", "sameAs": "window.navigator"}],
    "reached": [
        {
            "instrumentedName": "window.navigator",
            "constructorName": "Navigator",
            "stealthOwnNames": ["userAgent"],
            "propertyNames": ["userAgent"],
            "inheritedOwners": [],
        },
        {
            "instrumentedName": "window.navigator.ready",
            "settingsName": "window.navigator",
            "constructorName": "Promise",
            "stealthOwnNames": ["then"],
            "propertyNames": ["then"],
            "inheritedOwners": [],
        },
    ],
}


@pytest.mark.pyonly
def test_migration_reports_aliases_and_nested_builtins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, untranslated = _run_sweep_with_walk(
        monkeypatch, _ALIAS_WALK, [{"window.navigator": {"recursive": True}}]
    )
    assert [e["object"] for e in settings] == ["Navigator"]
    assert [u.path for u in untranslated] == [
        "window.navigator.ready",
        "window.navigator.self",
    ]


def test_migration_emits_only_hookable_window_members() -> None:
    """Constructors, constants and non-configurable members are not emitted: the
    instrument cannot hook them."""
    settings, untranslated = legacy_settings_to_stealth(["window"])
    members = {
        member
        for e in settings
        if e["object"] == "window"
        for member in e["logSettings"]["propertiesToInstrument"]
    }
    assert {"fetch", "localStorage", "setTimeout"} <= members
    driver = _launch_browser(get_firefox_binary_path())
    try:
        driver.get(js_settings_migrator._WALK_URL)
        kinds = driver.execute_script(
            """
            const kinds = {};
            for (const name of arguments[0]) {
              const d = Object.getOwnPropertyDescriptor(window, name);
              kinds[name] =
                d.configurable &&
                (!!d.get || (typeof d.value === "function" && !d.value.prototype));
            }
            return kinds;
            """,
            sorted(members),
        )
    finally:
        driver.quit()
    assert [name for name, hookable in kinds.items() if not hookable] == []
    reasons = {u.path: u.reason for u in untranslated}
    assert "constructor" in reasons["window.AudioContext"]
    assert "plain value" in reasons["window.Math"]
    assert "non-configurable" in reasons["window.document"]


def test_migration_leaves_out_globals_of_the_walked_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        js_settings_migrator,
        "_WALK_URL",
        "data:text/html,<script>window.pageGlobal = () => {}</script>",
    )
    settings, untranslated = legacy_settings_to_stealth(["window"])
    members = {m for e in settings for m in e["logSettings"]["propertiesToInstrument"]}
    assert "atob" in members
    assert "pageGlobal" not in members
    assert "window.pageGlobal" not in {u.path for u in untranslated}


@pytest.mark.pyonly
def test_merged_settings_keep_their_order() -> None:
    from openwpm.js_instrumentation import clean_js_instrumentation_settings

    names = ["width", "height", "colorDepth", "pixelDepth", "top", "left"]
    settings = clean_js_instrumentation_settings(
        [{"Screen": names[:4]}, {"Screen": names[2:]}]
    )
    assert settings[0]["logSettings"]["propertiesToInstrument"] == names


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "legacy, exit_code",
    [
        (["Screen"], 0),
        ([{"Screen": ["width"]}], 0),
        ([{"Screen": ["width", "toString"]}], 1),
        ([{"Screen": {"propertiesToInstrument": ["width"], "preventSets": True}}], 1),
    ],
    ids=["whole-object", "translated", "lost-by-name", "prevent-sets"],
)
def test_migrator_exits_non_zero_only_for_requested_losses(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    legacy: List[Any],
    exit_code: int,
) -> None:
    requested = ["width", "toString", "valueOf"]
    if isinstance(legacy[0], dict):
        value = legacy[0]["Screen"]
        requested = (
            value if isinstance(value, list) else value["propertiesToInstrument"]
        )
    walk = {
        "errors": [],
        "reached": [
            {
                "instrumentedName": "Screen",
                "constructorName": "Screen",
                "stealthOwnNames": ["width"],
                "propertyNames": requested,
                "inheritedOwners": [
                    {
                        "member": member,
                        "owner": "Object",
                        "realInterface": True,
                        "isFunction": True,
                    }
                    for member in ("toString", "valueOf")
                ],
            }
        ],
    }
    monkeypatch.setattr(
        js_settings_migrator, "_launch_browser", lambda _binary: _FakeWalkDriver(walk)
    )
    config, output = tmp_path / "legacy.json", tmp_path / "stealth.json"
    config.write_text(json.dumps(legacy))
    with caplog.at_level(logging.INFO, logger="openwpm"):
        status = js_settings_migrator._main(
            [str(config), "--output", str(output), "--firefox-binary", "unused"]
        )
    assert status == exit_code
    clean_stealth_js_instrumentation_settings(json.loads(output.read_text()))
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == exit_code
    if legacy == ["Screen"]:
        # Grouped: one line for both members.
        assert "2 universal" in caplog.text
        assert "Screen.valueOf" not in caplog.text


# Settings of published OpenWPM studies and forks, all GPL-3.0:
# beyond_cookies: https://github.com/is-shah/Beyond-Cookies @ bb534a3a
# rozhanmk: https://github.com/RozhanMK/OpenWPM @ a4c7f82e
# icespite: https://github.com/icespite/OpenWPM @ 35522720
@pytest.mark.parametrize(
    "name, translated, lost",
    [
        (
            "beyond_cookies",
            {("Navigator", "Navigator", "userAgent")},
            {"window['speechSynthesis'].prototype", "Navigator.toString"},
        ),
        (
            "rozhanmk",
            {
                ("Document", "window.document", "cookie"),
                ("window", "window", "fetch"),
                ("XMLHttpRequest", "XMLHttpRequest", "send"),
            },
            {"window['BatteryManager'].prototype", "window.navigator.sendBeacon"},
        ),
        (
            "icespite",
            {("Document", "window.document", "cookie")},
            {"window.WebGL2RenderingContext.getParameter"},
        ),
    ],
)
def test_migration_of_study_settings(name: str, translated: set, lost: set) -> None:
    legacy = json.loads(
        (Path(__file__).parent / "legacy_settings" / f"{name}.json").read_text()
    )
    settings, untranslated = legacy_settings_to_stealth(legacy)
    assert clean_stealth_js_instrumentation_settings(settings) == settings
    members = [
        (e["object"], e["instrumentedName"], member)
        for e in settings
        for member in e["logSettings"]["propertiesToInstrument"]
    ]
    assert len(members) == len({(obj, member) for obj, _, member in members})
    assert translated <= set(members)
    assert lost <= {u.path for u in untranslated if u.action_required}


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "config, message",
    [
        ('{"collection_fingerprinting": true}', "must be a list"),
        ('[{"collection_fingerprinting": true}]', "must be a list or a dictionary"),
        ('[{"Screen": {"logCallstack": true}}]', "logCallstack"),
        ('["Screen", {"Screen": {"logCallstack": true}}]', "$[1].logSettings"),
        ('[{"Screen": {"logCallstack": true}}, "Screen"]', "$[0].logSettings"),
        (
            '[{"Screen": ["width"]}, {"Screen": {"excludedProperties": ["width"]}}]',
            "collide",
        ),
        ("[", "Expecting value"),
    ],
    ids=[
        "dict",
        "dict-in-list",
        "unknown-field",
        "unknown-field-in-second-entry",
        "unknown-field-in-first-entry",
        "collision-between-entries",
        "not-json",
    ],
)
def test_migrator_rejects_invalid_settings(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, config: str, message: str
) -> None:
    path = tmp_path / "legacy.json"
    path.write_text(config)
    with pytest.raises(SystemExit) as info:
        js_settings_migrator._main([str(path)])
    assert info.value.code == 2
    error = " ".join(capsys.readouterr().err.split())
    assert str(path) in error
    assert message in error


@pytest.mark.pyonly
def test_migration_reports_unhookable_members(monkeypatch: pytest.MonkeyPatch) -> None:
    walk = {
        "errors": [],
        "reached": [
            {
                "instrumentedName": "Screen",
                "constructorName": "Screen",
                "stealthOwnNames": ["constructor", "width", "MAX"],
                "propertyNames": ["constructor", "width", "MAX"],
                "unhookable": {"constructor": "constructor", "MAX": "data"},
                "inheritedOwners": [],
            },
            {
                "instrumentedName": "window.hidden",
                "constructorName": "Hidden",
                "stealthOwnNames": None,
                "propertyNames": ["x"],
                "inheritedOwners": [],
            },
        ],
    }
    settings, untranslated = _run_sweep_with_walk(
        monkeypatch, walk, ["Screen", "window.hidden"]
    )
    assert [e["logSettings"]["propertiesToInstrument"] for e in settings] == [["width"]]
    assert [u.path for u in untranslated] == [
        "Screen.constructor",
        "Screen.MAX",
        "window.hidden",
    ]


def test_migration_of_namespace_objects() -> None:
    settings, untranslated = legacy_settings_to_stealth(
        [{"window.console": ["log", "toString"]}, "window.Intl"]
    )
    assert [
        (e["object"], e["instrumentedName"], e["logSettings"]["propertiesToInstrument"])
        for e in settings
    ] == [
        ("console", "window.console", ["log"]),
        ("Intl", "window.Intl", ["getCanonicalLocales", "supportedValuesOf"]),
    ]
    assert [u.path for u in untranslated if u.action_required] == [
        "window.console.toString"
    ]
    assert {u.category for u in untranslated if u.path == "window.Intl.valueOf"} == {
        "universal"
    }


def test_migration_of_unusual_function_entries() -> None:
    settings, untranslated = legacy_settings_to_stealth(
        [
            "window['atob']",
            "window.Math.random",
            "window.Date.prototype.getTimezoneOffset",
            {"window.btoa": {"nonExistingPropertiesToInstrument": ["probe"]}},
            "window.document['toString']",
            "window.fetch.call",
            "window.Date.toString",
            "window.URL.createObjectURL",
        ]
    )
    assert [
        (
            e["object"],
            e["logSettings"]["propertiesToInstrument"],
            e["logSettings"]["nonExistingPropertiesToInstrument"],
        )
        for e in settings
    ] == [
        ("window", ["atob"], []),
        ("Math", ["random"], []),
        ("Date", ["getTimezoneOffset"], []),
        ("window", ["btoa"], []),
    ]
    assert {u.path for u in untranslated if u.action_required} == {
        "window.btoa.probe",
        "window.document.toString",
        "window.fetch.call",
        "window.Date.toString",
        "window.URL.createObjectURL",
    }


def test_migration_of_function_entries() -> None:
    """A function is requested as a member of its parent, never as the page's
    Function.prototype; a constructor and a function's members are reported."""
    settings, untranslated = legacy_settings_to_stealth(
        [
            {"window": ["fetch"]},
            {"window.fetch": {"logCallStack": True}},
            "window.navigator.geolocation.getCurrentPosition",
            "window.document.createElement",
            "window.XMLHttpRequest",
            {"window.URL": ["createObjectURL"]},
            "window.navigator.userAgent",
        ]
    )
    assert [
        (e["object"], e["instrumentedName"], e["logSettings"]["propertiesToInstrument"])
        for e in settings
    ] == [
        ("window", "window", ["fetch"]),
        ("Geolocation", "window.navigator.geolocation", ["getCurrentPosition"]),
        ("Document", "Document", ["createElement"]),
    ]
    assert settings[0]["logSettings"]["logCallStack"] is True
    reasons = {u.path: u.reason for u in untranslated}
    assert set(reasons) == {
        "window.navigator.userAgent",
        "window.XMLHttpRequest",
        "window.URL.createObjectURL",
    }
    assert "'XMLHttpRequest'" in reasons["window.XMLHttpRequest"]


def test_migration_of_entries_requesting_nothing() -> None:
    """``propertiesToInstrument: null`` instruments no existing member."""
    excluded = {
        "nonExistingPropertiesToInstrument": ["probe"],
        "excludedProperties": ["probe"],
    }
    settings, untranslated = legacy_settings_to_stealth(
        [
            {"window.fetch": {"propertiesToInstrument": None}},
            {"window.atob": {"propertiesToInstrument": None, **excluded}},
            {"window.btoa": excluded},
            {"window.Screen": {"propertiesToInstrument": None}},
            {"window.navigator.languages": {"propertiesToInstrument": None}},
        ]
    )
    assert [e["logSettings"]["propertiesToInstrument"] for e in settings] == [["btoa"]]
    assert untranslated == []


@pytest.mark.pyonly
def test_migration_applies_a_function_entrys_own_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    walk = copy.deepcopy(_GOLDEN_INSTANCE_OWN_WALK)
    walk["reached"][0].update(settingsName="window.fetch", isFunctionEntry=True)
    settings, untranslated = _run_sweep_with_walk(
        monkeypatch, walk, [{"window.fetch": {"logCallStack": True}}]
    )
    assert [e["object"] for e in settings] == ["window"]
    assert settings[0]["logSettings"]["logCallStack"] is True
    assert untranslated == []


# Two legacy paths reaching the same prototype: ``window.screen`` and ``Screen``
# both resolve to Screen.prototype and both request ``width``.
_SAME_PROTOTYPE_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.screen",
            "constructorName": "Screen",
            "stealthOwnNames": ["width", "height", "colorDepth"],
            "propertyNames": ["width", "colorDepth"],
            "inheritedOwners": [],
        },
        {
            "instrumentedName": "Screen",
            "constructorName": "Screen",
            "stealthOwnNames": ["width", "height", "colorDepth"],
            "propertyNames": ["width", "height"],
            "inheritedOwners": [],
        },
    ],
}


@pytest.mark.pyonly
def test_migration_reports_member_requested_twice_on_one_prototype(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member is recorded under one label only, so the second request for it
    is reported instead of emitted; the disjoint members of both paths stay."""
    settings, untranslated = _run_sweep_with_walk(
        monkeypatch,
        _SAME_PROTOTYPE_WALK,
        [{"window.screen": ["width", "colorDepth"]}, {"Screen": ["width", "height"]}],
    )
    assert [
        (e["object"], e["instrumentedName"], e["logSettings"]["propertiesToInstrument"])
        for e in settings
    ] == [
        ("Screen", "window.screen", ["colorDepth", "width"]),
        ("Screen", "Screen", ["height"]),
    ]
    assert [u.path for u in untranslated] == ["Screen.width"]
    assert "window.screen.width" in untranslated[0].reason


@pytest.mark.pyonly
def test_member_requested_twice_keeps_every_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, _ = _run_sweep_with_walk(
        monkeypatch,
        _SAME_PROTOTYPE_WALK,
        [
            {"window.screen": ["width", "colorDepth"]},
            {
                "Screen": {
                    "propertiesToInstrument": ["width", "height"],
                    "logCallStack": True,
                }
            },
        ],
    )
    assert clean_stealth_js_instrumentation_settings(settings) == settings
    assert [
        (
            e["instrumentedName"],
            e["logSettings"]["propertiesToInstrument"],
            e["logSettings"]["logCallStack"],
        )
        for e in settings
    ] == [
        ("window.screen", ["colorDepth"], False),
        ("Screen", ["height"], True),
        ("window.screen", ["width"], True),
    ]


# A member list emptied by a removal must not become ``[]``, which stealth reads
# as "every own member", while non-existing names keep the entry.
_EMPTIED_BY_DEDUPE_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.screen",
            "constructorName": "Screen",
            "stealthOwnNames": ["width", "height"],
            "propertyNames": ["width"],
            "inheritedOwners": [],
        },
        {
            "instrumentedName": "Screen",
            "constructorName": "Screen",
            "stealthOwnNames": ["width", "height"],
            "propertyNames": ["width", "openwpmProbe"],
            "inheritedOwners": [],
        },
    ],
}
_EMPTIED_BY_UNWRAPPING_WALK = {
    "errors": [],
    "reached": [
        {
            "instrumentedName": "window.navigator",
            "constructorName": "Navigator",
            "stealthOwnNames": ["sendBeacon", "userAgent"],
            "propertyNames": ["sendBeacon", "openwpmProbe"],
            "inheritedOwners": [],
        },
    ],
}


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "walk, legacy, expected, expected_untranslated",
    [
        pytest.param(
            _EMPTIED_BY_DEDUPE_WALK,
            [
                {"window.screen": ["width"]},
                {
                    "Screen": {
                        "propertiesToInstrument": ["width"],
                        "nonExistingPropertiesToInstrument": ["openwpmProbe"],
                    }
                },
            ],
            [
                ("window.screen", ["width"], []),
                ("Screen", [{"depth": 0, "propertyNames": []}], ["openwpmProbe"]),
            ],
            ["Screen.width"],
            id="duplicate-member",
        ),
        pytest.param(
            _EMPTIED_BY_UNWRAPPING_WALK,
            [
                {
                    "window.navigator": {
                        "propertiesToInstrument": ["sendBeacon"],
                        "nonExistingPropertiesToInstrument": ["openwpmProbe"],
                    }
                }
            ],
            [
                (
                    "window.navigator",
                    [{"depth": 0, "propertyNames": []}],
                    ["openwpmProbe"],
                ),
            ],
            ["window.navigator.sendBeacon"],
            id="unwrapped-member",
        ),
    ],
)
def test_migration_never_widens_an_emptied_member_list(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    walk: Dict,
    legacy: List[Any],
    expected: List[Tuple[str, List[Any], List[str]]],
    expected_untranslated: List[str],
) -> None:
    settings, untranslated = _run_sweep_with_walk(monkeypatch, walk, legacy)
    assert [
        (
            e["instrumentedName"],
            e["logSettings"]["propertiesToInstrument"],
            e["logSettings"]["nonExistingPropertiesToInstrument"],
        )
        for e in settings
    ] == expected
    assert [u.path for u in untranslated] == expected_untranslated
    caplog.clear()  # of the migrator's own report
    with caplog.at_level(logging.WARNING, logger="openwpm"):
        assert clean_stealth_js_instrumentation_settings(settings) == settings
    assert "sendBeacon" not in caplog.text


def _call_results_settings(enabled: bool) -> List[Dict]:
    members = {
        "Storage": ["getItem", "key", "setItem"],
        "HTMLCanvasElement": ["toDataURL", "getContext"],
        "CanvasRenderingContext2D": ["measureText"],
        "WebGLRenderingContext": ["getParameter", "getExtension"],
        "OfflineAudioContext": ["startRendering"],
        "EventTarget": ["dispatchEvent"],
    }
    return [
        {
            "object": name,
            "instrumentedName": name,
            "depth": 0,
            "logSettings": _log_settings(
                propertiesToInstrument=names, logCallResults=enabled
            ),
        }
        for name, names in members.items()
    ]


def _calls(db_path: Path) -> List[Tuple]:
    return db_utils.query_db(
        db_path,
        "SELECT symbol, arguments, value, frame_id != 0, visit_id, event_ordinal "
        "FROM javascript WHERE operation = 'call' ORDER BY event_ordinal",
        as_tuple=True,
    )


@pytest.mark.usefixtures("xpi", "server")
class TestStealthCallResults:
    """``logCallResults``, specified in the "Call results" section of
    ``docs/developers/Stealth-Instrumentation.rst``."""

    @pytest.mark.parametrize("enabled", [False, True])
    def test_value_is_what_the_call_returned(
        self, tmp_path: Path, server: ServerUrls, enabled: bool
    ) -> None:
        db_path = _run_page(
            _params_with(tmp_path, _call_results_settings(enabled)),
            _page_url(server, "/stealth_call_results.html"),
        )
        rows = _calls(db_path)
        expected = [
            ("Storage.setItem", "undefined"),
            ("Storage.getItem", "stored"),
            ("Storage.getItem", "null"),
            ("Storage.key", "key"),
            ("Storage.key", None),  # throws
            ("HTMLCanvasElement.toDataURL", "data:image/png;base64,"),
            ("Storage.setItem", "undefined"),
            ("Storage.getItem", ""),
            ("HTMLCanvasElement.getContext", '"[object CanvasRenderingContext2D]"'),
            ("CanvasRenderingContext2D.measureText", '"[object TextMetrics]"'),
            ("OfflineAudioContext.startRendering", '"[object Promise]"'),
            ("EventTarget.dispatchEvent", "true"),
            # Inside dispatchEvent, so after it in call order
            ("Storage.getItem", "stored"),
        ]
        for in_frame in (0, 1):
            seen = [row for row in rows if row[3] == in_frame]
            assert [row[0] for row in seen] == [symbol for symbol, _ in expected]
            for row, (symbol, value) in zip(seen, expected, strict=True):
                if not enabled:
                    assert row[2] == "", symbol
                elif symbol == "HTMLCanvasElement.toDataURL":
                    assert row[2].startswith(value)
                else:
                    assert row[2] == value, symbol

    def test_row_of_a_throwing_call_does_not_wait(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        db_path = _run_page(
            _params_with(tmp_path, _call_results_settings(True)),
            _page_url(server, "/stealth_call_results.html"),
        )
        stored = db_utils.query_db(
            db_path,
            "SELECT symbol FROM javascript WHERE frame_id = 0 AND operation = 'call' "
            "ORDER BY id",
            as_tuple=True,
        )
        symbols = [symbol for (symbol,) in stored]
        # The second Storage.key throws; a row that waits is stored after later ones
        assert symbols.index("HTMLCanvasElement.toDataURL") == 5

    def test_results_of_two_processes_stay_apart(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """Each process numbers its records from 1."""
        db_path = _run_page(
            _params_with(tmp_path, _call_results_settings(True)),
            _page_url(server, "/stealth_call_results_two_processes.html"),
        )
        rows = _calls(db_path)
        assert [row[2] for row in rows if row[0] == "EventTarget.dispatchEvent"] == [
            "true"
        ]
        assert [row[2] for row in rows if row[0] == "Storage.getItem"] == ["null"] * 200

    def test_webgl_results(self, tmp_path: Path, server: ServerUrls) -> None:
        params = _params_with(tmp_path, _call_results_settings(True))
        db_path = _run_page(
            _with_webgl(params), _page_url(server, "/stealth_call_results_webgl.html")
        )
        results = [(row[0], row[2]) for row in _calls(db_path)]
        if results == [("HTMLCanvasElement.getContext", "null")]:
            pytest.skip("this host cannot create a WebGL context")
        assert results[1:] == [
            ("WebGLRenderingContext.getParameter", "WebGL 1.0"),
            ("WebGLRenderingContext.getParameter", '{"0":0,"1":0,"2":300,"3":150}'),
            ("WebGLRenderingContext.getExtension", '"[object WEBGL_lose_context]"'),
            ("WebGLRenderingContext.getExtension", "null"),
        ]

    def test_call_right_before_the_page_leaves(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        db_path = _run_page(
            _params_with(tmp_path, _call_results_settings(True)),
            _page_url(server, "/stealth_call_results_leaving.html"),
        )
        results = sorted(
            (row[1], row[2]) for row in _calls(db_path) if row[0] == "Storage.getItem"
        )
        labels = ["before_close", "before_navigation", "pagehide", "popup_pagehide"]
        assert results == [(f'["{label}"]', label + "_value") for label in labels]

    @pytest.mark.parametrize("busy_ms,value", [(500, "true"), (3000, None)])
    def test_row_waits_at_most_2_seconds(
        self, tmp_path: Path, server: ServerUrls, busy_ms: int, value: str
    ) -> None:
        manager_params, browser_params = _params_with(
            tmp_path, _call_results_settings(True)
        )
        db_path = tmp_path / "crawl-data.sqlite"
        manager = TaskManager(
            manager_params, browser_params, SQLiteStorageProvider(db_path), None
        )
        cs = CommandSequence(
            _page_url(server, f"/stealth_call_results_slow.html?{busy_ms}")
        )
        cs.get(sleep=5)
        manager.execute_command_sequence(cs)
        manager.close()
        assert [(row[0], row[2]) for row in _calls(db_path)] == [
            ("EventTarget.dispatchEvent", value)
        ]

    def test_row_of_a_call_that_never_returns(
        self, tmp_path: Path, server: ServerUrls
    ) -> None:
        """The visit, and so the browser, does not end before the row is stored."""
        entry = {
            "object": "Array",
            "instrumentedName": "Array",
            "depth": 0,
            "logSettings": _log_settings(
                propertiesToInstrument=["forEach"], logCallResults=True
            ),
        }
        manager_params, browser_params = _params_with(tmp_path, [entry])
        db_path = tmp_path / "crawl-data.sqlite"
        manager = TaskManager(
            manager_params, browser_params, SQLiteStorageProvider(db_path), None
        )
        cs = CommandSequence(_page_url(server, "/stealth_call_results_stopped.html"))
        cs.get(sleep=0)
        manager.execute_command_sequence(cs)
        manager.close()
        assert [(row[0], row[2]) for row in _calls(db_path)] == [
            ("Array.forEach", None)
        ]

    @pytest.mark.parametrize("enabled,value", [(False, ""), (True, None)])
    def test_row_of_a_crashed_page_is_kept(
        self, tmp_path: Path, server: ServerUrls, enabled: bool, value: Optional[str]
    ) -> None:
        """Under geckodriver the browser quits with the process of a page."""
        manager_params, browser_params = _params_with(
            tmp_path, _call_results_settings(enabled)
        )
        db_path = tmp_path / "crawl-data.sqlite"
        manager = TaskManager(
            manager_params, browser_params, SQLiteStorageProvider(db_path), None
        )
        cs = CommandSequence(_page_url(server, "/stealth_call_results_slow.html?60000"))
        cs.get(sleep=0)
        cs.append_command(KillPageProcess())
        manager.execute_command_sequence(cs)
        manager.close()
        assert [(row[0], row[2]) for row in _calls(db_path)] == [
            ("EventTarget.dispatchEvent", value)
        ]


class KillPageProcess(BaseCommand):
    """Kill the content process of the page."""

    def __repr__(self) -> str:
        return "KillPageProcess"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        time.sleep(0.5)  # until the page is in its call
        with webdriver.context(webdriver.CONTEXT_CHROME):
            pid = webdriver.execute_script(
                "return gBrowser.selectedBrowser.browsingContext"
                ".currentWindowGlobal.osPid;"
            )
        os.kill(pid, signal.SIGKILL)
        time.sleep(1)
