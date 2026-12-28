import json
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Set, Tuple, Union
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest
from selenium.webdriver.support.expected_conditions import title_is
from selenium.webdriver.support.ui import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands import browser_commands
from openwpm.commands.browser_commands import BrowseCommand, GetCommand
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParams, ManagerParams
from openwpm.errors import CommandExecutionError
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.task_manager import TaskManager
from openwpm.types import BrowserId, VisitId
from openwpm.utilities import db_utils

from .openwpm_jstest import OpenWPMJSTest


class TestJSInstrumentNonExistingWindowProperty(OpenWPMJSTest):
    # A non-None STEALTH_UNSUPPORTED_REASON means the ``[stealth]`` parameter is
    # SKIPPED for this class -- a documented gap, not a pass. See
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "The instrumentation target is declared by the page through "
        "window.instrumentJS, which is legacy-only and has no stealth "
        "counterpart."
    )

    # Since the window property remains non-existing, attempts to
    # access the window property's attributes first fails when evaluating
    # the non-existing window property, thus preventing us from receiving
    # events about the attributes that were attempted to be accessed
    # This is why we don't see any gets to window.nonExisting.nonExistingProp1
    # etc below

    GETS_AND_SETS = {
        ("window.nonExisting", "get", "undefined"),
        ("window.nonExisting", "get", "undefined"),
        ("window.nonExisting", "get", "undefined"),
        ("window.nonExisting", "get", "undefined"),
        ("window.nonExisting", "get", "undefined"),
        ("window.nonExisting", "get", "undefined"),
    }

    METHOD_CALLS: Set[Tuple[str, str, str]] = set()

    TEST_PAGE = "instrument_non_existing_window_property.html"

    def test_instrument_object(self):
        """Ensure instrumentObject logs all property gets, sets, and calls"""
        db = self.visit("/js_instrument/%s" % self.TEST_PAGE)
        top_url = f"{self.server.base}/js_instrument/{self.TEST_PAGE}"
        self._check_calls(
            db=db,
            symbol_prefix="",
            doc_url=top_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )


class TestJSInstrumentExistingWindowProperty(OpenWPMJSTest):
    # ``[stealth]`` is SKIPPED for this class -- see the note on
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "window.instrumentJS declares the target, and the object graph is "
        "built by the page rather than being a real browser API."
    )

    GETS_AND_SETS = {
        ("window.partiallyExisting", "get", '{"existingProp":"foo"}'),
        ("window.partiallyExisting", "get", '{"existingProp":"foo"}'),
        ("window.partiallyExisting", "get", '{"existingProp":"foo"}'),
        ("window.partiallyExisting", "get", '{"existingProp":"foo"}'),
        ("window.partiallyExisting.existingProp", "get", "foo"),
        ("window.partiallyExisting", "get", '{"existingProp":"foo"}'),
        ("window.partiallyExisting.existingProp", "set", "blah1"),
        ("window.partiallyExisting", "get", '{"existingProp":"blah1"}'),
        ("window.partiallyExisting.existingProp", "get", "blah1"),
        ("window.partiallyExisting", "get", '{"existingProp":"blah1"}'),
        ("window.partiallyExisting.nonExistingProp1", "get", "undefined"),
        ("window.partiallyExisting", "get", '{"existingProp":"blah1"}'),
        ("window.partiallyExisting.nonExistingProp1", "set", "blah1"),
        ("window.partiallyExisting", "get", '{"existingProp":"blah1"}'),
        ("window.partiallyExisting.nonExistingProp1", "get", "blah1"),
        ("window.partiallyExisting", "get", '{"existingProp":"blah1"}'),  # Note 1
        ("window.partiallyExisting.nonExistingMethod1", "get", "undefined"),  # Note 2
    }

    # Note 1: nonExistingProp1 is not enumerable even after being set
    # Note 2: nonExistingMethod1 shows up as a get rather than call

    METHOD_CALLS: Set[Tuple[str, str, str]] = set()  # Note 2

    TEST_PAGE = "instrument_existing_window_property.html"

    def test_instrument_object(self):
        """Ensure instrumentObject logs all property gets, sets, and calls"""
        db = self.visit("/js_instrument/%s" % self.TEST_PAGE)
        top_url = f"{self.server.base}/js_instrument/{self.TEST_PAGE}"
        self._check_calls(
            db=db,
            symbol_prefix="",
            doc_url=top_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )


class TestJSInstrumentByPython(OpenWPMJSTest):
    # This test tests python side configuration. But we can only test
    # built in browser APIs, so we're not using html specced objects.
    TEST_PAGE = "instrument_pyside.html"

    # ``[stealth]`` is SKIPPED for this class -- see the note on
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "The migrator reports window.document.cookie (an inherited accessor "
        "on Document.prototype) as untranslated, so OpenWPMJSTest.get_config "
        "rejects the class."
    )

    #: Transpiled to stealth form by ``OpenWPMJSTest.get_config`` under the
    #: ``[stealth]`` parameter; used verbatim under ``[legacy]``.
    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        # Note that the string "window.document.cookie" does not work.
        {
            "window.document": [
                "cookie",
            ]
        },
        {
            "window.navigator": [
                "webdriver",
            ]
        },
        {
            "window": [
                "fetch",
            ]
        },
    ]

    GETS_AND_SETS = {
        ("window.navigator.webdriver", "get", "true"),
        ("window.document.cookie", "set", "a=COOKIE"),
        ("window.document.cookie", "get", "a=COOKIE"),
    }
    METHOD_CALLS = {
        # In the JS we use both fetch and window.fetch
        ("window.fetch", "call", '["https://example.com"]'),
        ("window.fetch", "call", '["https://example.org"]'),
    }

    def get_config(
        self, data_dir: Optional[Path]
    ) -> Tuple[ManagerParams, List[BrowserParams]]:
        manager_params, browser_params = super().get_config(data_dir)
        browser_params[0].prefs = {
            "network.dns.localDomains": "example.com,example.org"
        }
        return manager_params, browser_params

    def test_instrument_object(self):
        """Ensure instrumentObject logs all property gets, sets, and calls"""
        db = self.visit("/js_instrument/%s" % self.TEST_PAGE)
        top_url = f"{self.server.base}/js_instrument/{self.TEST_PAGE}"
        self._check_calls(
            db=db,
            symbol_prefix="",
            doc_url=top_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )


class TestJSInstrumentFunctionNameAndLength(OpenWPMJSTest):
    """The wrapper of a native function has its ``name`` and ``length``, and
    getting a wrapper runs none of the page's code."""

    JS_INSTRUMENT_SETTINGS = [{"window": ["name", "fetch"]}]

    def test_name_and_length(self):
        db = self.visit("/js_instrument/function_name_and_length.html")
        rows = db_utils.get_javascript_entries(db, all_columns=True)
        assert [(r["symbol"], r["operation"]) for r in rows] == [
            ("window.fetch", "set"),
            ("window.fetch", "set"),
            ("window.fetch", "call"),
            ("window.name", "set"),
        ]
        assert rows[-1]["value"] == 'fetch,1,own,"" 0,"" 0,0'


class TestJSInstrumentConstructWrapper(OpenWPMJSTest):
    """A page can use ``new`` on an instrumented native, also in a subclass."""

    JS_INSTRUMENT_SETTINGS = [{"window": ["name", "Image", "XMLHttpRequest"]}]

    def test_construct(self):
        db = self.visit("/js_instrument/construct_wrapper.html")
        rows = db_utils.get_javascript_entries(db, all_columns=True)
        assert [r["symbol"] for r in rows if r["operation"] == "call"] == [
            "window.Image",
            "window.Image",
            "window.XMLHttpRequest",
        ]
        assert rows[-1]["value"] == "true,2,true,true,true,true"


class TestJSInstrumentMockWindowProperty(OpenWPMJSTest):
    # ``[stealth]`` is SKIPPED for this class -- see the note on
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "window.instrumentJS declares the target, and the instrumented "
        "class is a page-defined mock rather than a real browser API."
    )

    GETS_AND_SETS = {
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingProp1", "get", "undefined"),
        (
            "window.alreadyInstantiatedMockClassInstance.nonExistingProp1",
            "get",
            "undefined",
        ),
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingProp1", "set", "blah1"),
        (
            "window.alreadyInstantiatedMockClassInstance.nonExistingProp1",
            "set",
            "blah1",
        ),
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingProp1", "get", "blah1"),
        (
            "window.alreadyInstantiatedMockClassInstance.nonExistingProp1",
            "get",
            "blah1",
        ),
        ("window.alreadyInstantiatedMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingMethod1", "get", "undefined"),  # Note 1
        (
            "window.alreadyInstantiatedMockClassInstance.nonExistingMethod1",
            "get",
            "undefined",
        ),  # Note 1
        ("window.newMockClassInstance", "get", "{}"),
        ("window.newMockClassInstance", "get", "{}"),
        ("window.newMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingProp1", "get", "blah1"),  # Note 2
        ("window.newMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingProp1", "set", "blah1"),
        ("window.newMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingProp1", "get", "blah1"),
        ("window.newMockClassInstance", "get", "{}"),
        ("window.MockClass.nonExistingMethod1", "get", "undefined"),  # Note 1
    }

    # Note 1: nonExistingMethod1 shows up as a get rather than call
    # Note 2: This may be a bug - the new instance
    #         should not have a value here yet

    METHOD_CALLS = {
        ("window.MockClass", "call", None),
    }

    TEST_PAGE = "instrument_mock_window_property.html"

    def test_instrument_object(self):
        """Ensure instrumentObject logs all property gets, sets, and calls"""
        db = self.visit("/js_instrument/%s" % self.TEST_PAGE)
        top_url = f"{self.server.base}/js_instrument/{self.TEST_PAGE}"

        self._check_calls(
            db=db,
            symbol_prefix="",
            doc_url=top_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )


class TestJSInstrument(OpenWPMJSTest):
    # ``[stealth]`` is SKIPPED for this class -- see the note on
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "window.instrumentJS declares the target, the config recurses, and "
        "stealth has no preventSets."
    )

    GETS_AND_SETS = {
        ("prop1", "get", "prop1"),
        ("prop1", "set", "blah1"),
        ("prop1", "get", "blah1"),
        ("prop2", "get", "prop2"),
        ("prop2", "set", "blah2"),
        ("prop2", "get", "blah2"),
        ("objProp", "get", '{"hello":"world"}'),
        ("objProp", "set", '{"key":"value"}'),
        ("objProp", "get", '{"key":"value"}'),
        ("prop3", "get", "default-value"),
        ("prop3", "set", "blah3"),
        ("prop3", "get", "blah3"),
        ("method1", "set", "FUNCTION"),
        ("method1", "set", "now static"),
        ("method1", "get", "now static"),
        ("prop1", "set", "FUNCTION"),
        (
            "nestedObj",
            "get",
            '{"prop1":"default1","prop2":"default2","method1":"FUNCTION"}',
        ),
    }

    METHOD_CALLS = {
        ("prop1", "call", '["now accepting arguments"]'),
        ("method1", "call", '["hello","{\\"world\\":true}"]'),
        ("method1", "call", '["new argument"]'),
    }

    RECURSIVE_GETS_AND_SETS = {
        ("window.test2.nestedObj.prop1", "get", "default1"),
        ("window.test2.nestedObj.prop1", "set", "updatedprop1"),
        ("window.test2.nestedObj.prop1", "get", "updatedprop1"),
        ("window.test2.nestedObj.prop2", "get", "default2"),
        ("window.test2.nestedObj.method1", "set", "FUNCTION"),
        ("window.test2.nestedObj.doubleNested.prop1", "get", "double default"),
        ("window.test2.nestedObj.doubleNested.prop1", "set", "doubleprop1"),
        ("window.test2.nestedObj.doubleNested.prop1", "get", "doubleprop1"),
        ("window.test2.nestedObj.doubleNested.method1", "set", "FUNCTION"),
    }

    RECURSIVE_METHOD_CALLS = {
        ("window.test2.nestedObj.method1", "call", '["arg-before"]'),
        ("window.test2.nestedObj.method1", "call", '["arg-after"]'),
        ("window.test2.nestedObj.doubleNested.method1", "call", '["blah"]'),
    }

    RECURSIVE_PROP_SET = {
        ("window.test2.l1.l2.l3.l4.l5.prop", "get", "level5prop"),
        ("window.test2.l1.l2.l3.l4.l5.l6", "get", '{"prop":"level6prop"}'),
    }

    SET_PREVENT_CALLS = {
        ("window.test3.method1", "call", None),
        ("window.test3.obj1.method2", "call", None),
    }

    SET_PREVENT_GETS_AND_SETS = {
        ("window.test3.prop1", "set", "newprop1"),
        ("window.test3.method1", "set(prevented)", "FUNCTION"),
        ("window.test3.obj1", "set(prevented)", '{"new":"object"}'),
        ("window.test3.obj1.prop2", "set", "newprop2"),
        ("window.test3.obj1.method2", "set(prevented)", "FUNCTION"),
        ("window.test3.obj1.obj2", "set(prevented)", '{"new":"object2"}'),
        ("window.test3.prop1", "get", "newprop1"),
        ("window.test3.obj1.obj2", "get", '{"testobj":"nested"}'),
        ("window.test3.obj1.prop2", "get", "newprop2"),
    }

    def test_instrument_object(self):
        """Ensure instrumentObject logs all property gets, sets, and calls"""
        db = self.visit("/js_instrument/instrument_object.html")
        base = self.server.base
        top_url = f"{base}/js_instrument/instrument_object.html"
        frame1_url = f"{base}/js_instrument/framed1.html"
        frame2_url = f"{base}/js_instrument/framed2.html"
        self._check_calls(
            db=db,
            symbol_prefix="window.test.",
            doc_url=top_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )
        self._check_calls(
            db=db,
            symbol_prefix="window.frame1Test.",
            doc_url=frame1_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )
        self._check_calls(
            db=db,
            symbol_prefix="window.frame2Test.",
            doc_url=frame2_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )

        # Check calls of recursive instrumentation
        observed_gets_and_sets = set()
        observed_calls = set()
        # Same mode-aware row source as _check_calls. The two loops below
        # (recursion depth limit, preventSets) reuse ``rows``, so all three
        # inline checks are routed through the hook by this one assignment.
        rows = self._js_rows(db)
        for row in rows:
            if not row["symbol"].startswith("window.test2.nestedObj"):
                continue
            assert row["document_url"] == top_url
            assert row["top_level_url"] == top_url
            if row["operation"] == "get" or row["operation"] == "set":
                observed_gets_and_sets.add(
                    (row["symbol"], row["operation"], row["value"])
                )
            else:
                observed_calls.add((row["symbol"], row["operation"], row["arguments"]))
        assert observed_calls == self.RECURSIVE_METHOD_CALLS
        assert observed_gets_and_sets == self.RECURSIVE_GETS_AND_SETS

        # Check that calls not present after default recursion limit (5)
        # We should only see the window.test2.l1.l2.l3.l4.l5.prop access
        # and not window.test2.l1.l2.l3.l4.l5.l6.prop access.
        prop_access = set()
        for row in rows:
            if not row["symbol"].startswith("window.test2.l1"):
                continue
            assert row["document_url"] == top_url
            assert row["top_level_url"] == top_url
            prop_access.add((row["symbol"], row["operation"], row["value"]))
        assert prop_access == self.RECURSIVE_PROP_SET

        # Check calls of object with sets prevented
        observed_gets_and_sets = set()
        observed_calls = set()
        for row in rows:
            if not row["symbol"].startswith("window.test3"):
                continue
            assert row["document_url"] == top_url
            assert row["top_level_url"] == top_url
            if row["operation"] == "call":
                observed_calls.add((row["symbol"], row["operation"], row["arguments"]))
            else:
                observed_gets_and_sets.add(
                    (row["symbol"], row["operation"], row["value"])
                )
        assert observed_calls == self.SET_PREVENT_CALLS
        assert observed_gets_and_sets == self.SET_PREVENT_GETS_AND_SETS


class TestJSInstrumentRecursiveProperties(OpenWPMJSTest):
    # ``[stealth]`` is SKIPPED for this class -- see the note on
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "window.instrumentJS declares the target, and the config recurses into "
        "page-owned instances, which stealth never does because that is "
        "page-observable."
    )

    # Since the window property remains non-existing, attempts to
    # access the window property's attributes first fails when evaluating
    # the non-existing window property, thus preventing us from receiving
    # events about the attributes that were attempted to be accessed
    # This is why we don't see any gets to window.nonExisting.nonExistingProp1
    # etc below

    GETS_AND_SETS = {
        ("window.test.prop1", "get", "test_prop1"),
        # At the nested level we have both because the propertiesToInstrument
        # was not propogated down.
        ("window.test.test.prop1", "get", "test_test_prop1"),
        ("window.test.test.prop2", "get", "test_test_prop2"),
    }

    METHOD_CALLS: Set[Tuple[str, str, str]] = set()

    TEST_PAGE = "instrument_do_not_recurse_properties_to_instrument.html"

    def test_instrument_object(self):
        """Ensure instrumentObject logs all property gets, sets, and calls"""
        db = self.visit("/js_instrument/%s" % self.TEST_PAGE)
        top_url = f"{self.server.base}/js_instrument/{self.TEST_PAGE}"
        self._check_calls(
            db=db,
            symbol_prefix="",
            doc_url=top_url,
            top_url=top_url,
            expected_method_calls=self.METHOD_CALLS,
            expected_gets_and_sets=self.GETS_AND_SETS,
        )


class TestJSInstrumentFailurePropagates(OpenWPMJSTest):
    """An instrument target that cannot be resolved/instrumented is fatal.

    Incomplete instrumentation means the browser would record an invalid
    measurement, so the desired behavior is that such a browser *never*
    produces a successful visit: every GetCommand fails with a
    ``JS instrumentation failed`` error, no ``javascript`` data is recorded,
    and the visit is marked incomplete. This is intentionally the opposite of
    silently skipping the failing target and continuing to collect partial
    data.

    ``instrument_pyside.html`` is reused on purpose: with a *valid* config it
    exercises instrumented APIs (cookies, ``fetch``) that populate the
    ``javascript`` table (see ``TestJSInstrumentByPython``). Asserting that the
    table stays empty here therefore proves the browser never started
    measuring, rather than merely that one command returned an error.
    """

    TEST_PAGE = "instrument_pyside.html"

    # ``[stealth]`` is SKIPPED for this class -- see the note on
    # ``OpenWPMJSTest.STEALTH_UNSUPPORTED_REASON``.
    STEALTH_UNSUPPORTED_REASON = (
        "Stealth has no failure-propagation path: both targets "
        "fail to resolve, the migrator surfaces them as untranslated, and the "
        "stealth config collapses to [] -- so the browser launches healthy and "
        "records an empty measurement, which this test forbids."
    )

    # ``window.NonExistent`` is undefined, so resolving
    # ``window.NonExistent.deeplyMissing`` throws while setting up the
    # instrumentation. This stands in for a real-world misconfiguration
    # such as instrumenting a Worker-only global on the window scope.
    #
    # Two distinct failing targets are configured so the test also
    # verifies that *every* failure is reported, not just the first or
    # last one: ``instrumentJS`` runs all requests to completion and
    # aggregates their messages into a single error.
    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.NonExistent.deeplyMissing": ["foo"]},
        {"window.AlsoMissing.deeplyMissing": ["bar"]},
    ]

    def test_failure_prevents_measurement(self):
        db = self.visit("/js_instrument/%s" % self.TEST_PAGE)

        # The GetCommand must surface the instrumentation failure.
        get_rows = db_utils.query_db(
            db,
            "SELECT command_status, error FROM crawl_history "
            "WHERE command = 'GetCommand'",
        )
        assert get_rows, "expected a GetCommand row in crawl_history"
        statuses = [row["command_status"] for row in get_rows]
        errors = [row["error"] or "" for row in get_rows]
        assert any(
            "JS instrumentation failed" in e for e in errors
        ), f"expected instrumentation error message, got errors={errors}"
        assert any(
            "window.NonExistent.deeplyMissing" in e for e in errors
        ), f"expected failing item name in error, got errors={errors}"
        # Both failing targets must appear in the same aggregated error: the
        # instrument loop runs to completion and reports every failure, so a
        # regression to first- or last-only reporting would drop one of these.
        assert any(
            "window.NonExistent.deeplyMissing" in e
            and "window.AlsoMissing.deeplyMissing" in e
            for e in errors
        ), f"expected both failing item names in a single error, got errors={errors}"

        # The browser must never become healthy: no GetCommand may succeed.
        # If it ever returned "ok" the browser would have started measuring
        # despite the incomplete instrumentation.
        assert "ok" not in statuses, (
            "no GetCommand should succeed when instrumentation fails, "
            f"got statuses={statuses}"
        )

        # No measurement data may be collected. ``instrument_pyside.html``
        # would populate this table under a valid config; an empty table
        # confirms the browser never started collecting.
        js_rows = db_utils.get_javascript_entries(db)
        assert not js_rows, (
            "expected no javascript rows when instrumentation fails, "
            f"got {len(js_rows)} rows"
        )

        # The visit must be recorded as incomplete (finalized success=False).
        incomplete = db_utils.query_db(db, "SELECT visit_id FROM incomplete_visits")
        assert incomplete, "expected the failed visit to be marked incomplete"


class TestJSInstrumentScriptUrlWithAt(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.navigator": ["userAgent"]}
    ]

    def test_script_url(self):
        db = self.visit("/js_instrument/script_url_with_at.html")
        rows = self._js_rows(db)
        assert [
            (row["script_url"], row["script_line"], row["func_name"]) for row in rows
        ] == [
            (
                f"{self.server.base}/js_instrument/pkg@1/script.js",
                "2",
                "readUserAgent",
            )
        ]


class TestJSInstrumentFuncNameWithAt(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.navigator": ["userAgent"]}
    ]

    def test_script_url(self):
        page = "/js_instrument/func_name_with_at.html"
        db = self.visit(page)
        func_name = "./node_modules/@scope/pkg/i.js"
        assert {(row["script_url"], row["func_name"]) for row in self._js_rows(db)} == {
            (self.server.base + page, func_name),
            (self.server.base + page, "lodash@npm:4.17/index.js"),
            (f"{self.server.base}/js_instrument/pkg@1/module.js", func_name),
        }


class TestJSInstrumentFlush(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.navigator": ["userAgent", "platform"]}
    ]

    def test_steady_records_survive_navigation(self):
        """Neither never pausing for 100 ms nor unloading may lose records."""
        db = self.visit(
            "/js_instrument/steady_records_then_navigate.html", sleep_after=5
        )
        symbols = [row["symbol"] for row in self._js_rows(db)]
        assert symbols.count("window.navigator.userAgent") == 40
        # Read in the page's own pagehide handler, i.e. after the instrument's.
        assert symbols.count("window.navigator.platform") == 1

    def test_queue_is_flushed_on_navigation(self):
        db = self.visit("/js_instrument/record_then_navigate.html", sleep_after=5)
        assert [row["symbol"] for row in self._js_rows(db)] == [
            "window.navigator.userAgent"
        ]


class TestJSInstrumentAttribution(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = (
        "Stealth attributes records in the browser; test_stealth.py tests that."
    )

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.navigator": ["userAgent", "platform"]}
    ]

    PAGE = "/js_instrument/record_while_leaving.html"

    def get_config(self, data_dir):
        manager_params, browser_params = super().get_config(data_dir)
        browser_params[0].prefs["dom.disable_open_during_load"] = False
        return manager_params, browser_params

    def test_records_of_a_closing_tab(self):
        url = self.server.base + self.PAGE
        rows = self._js_rows(self.visit(self.PAGE, sleep_after=1))
        [pushed] = [row for row in rows if row["symbol"].endswith("userAgent")]
        assert pushed["top_level_url"] == url + "?pushed"
        leaving = [row for row in rows if row["symbol"].endswith("platform")]
        assert {row["frame_id"] == 0 for row in leaving} == {True, False}
        for row in leaving:
            assert row["frame_id"] is not None
            assert row["tab_id"] == pushed["tab_id"]
            assert row["window_id"] == pushed["window_id"]
            assert row["incognito"] == 0
            assert row["top_level_url"] == url + "?pushed"

    def test_records_of_popups_that_close_while_loading(self):
        path = "/js_instrument/close_while_loading.html"
        rows = self._js_rows(self.visit(path + "?open", sleep_after=2))
        assert len(rows) == 5
        assert len({row["tab_id"] for row in rows}) == 5
        for row in rows:
            assert row["tab_id"] and row["window_id"]
            assert row["frame_id"] == 0
            assert row["top_level_url"] == self.server.base + path

    def test_records_before_a_cross_site_navigation(self):
        url = self.server.base + self.PAGE
        rows = self._js_rows(self.visit(self.PAGE + "?leave", sleep_after=3))
        rows = [row for row in rows if row["symbol"].endswith("platform")]
        assert {row["frame_id"] == 0 for row in rows} == {True, False}
        for row in rows:
            assert row["frame_id"] is not None
            assert row["top_level_url"] == url + "?pushed"


class TestJSInstrumentUnknownTab(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [{"window": ["name"]}]

    def get_config(self, data_dir):
        manager_params, browser_params = super().get_config(data_dir)
        browser_params[0].custom_params["pre_instrumentation_code"] = """
            const wrap = (event, wrapper) => {
              const addListener = event.addListener.bind(event);
              event.addListener = (listener) => addListener(wrapper(listener));
            };
            wrap(browser.runtime.onMessage, (listener) => (message, { url }) =>
              listener(message, { url }));
            wrap(browser.stealthInstrument.onRecord, (listener) => (record) =>
              listener({ ...record, sender: { ...record.sender, tab: null } }));
            """
        return manager_params, browser_params

    def test_unknown_columns_are_null(self):
        [row] = self._js_rows(self.visit("/js_instrument/lone_surrogate.html"))
        assert row["tab_id"] is None
        assert row["window_id"] is None
        assert row["incognito"] is None


class TestJSInstrumentLoneSurrogate(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [{"window": ["name"]}]

    def test_value_is_recorded(self):
        rows = self._js_rows(self.visit("/js_instrument/lone_surrogate.html"))
        assert [(row["operation"], row["value"]) for row in rows] == [
            ("set", "a\\ud83d")
        ]


class TestJSInstrumentTimeOfCall(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [{"window": ["name"]}]

    def test_time_stamp_is_the_time_of_the_call(self):
        rows = self._js_rows(self.visit("/js_instrument/time_of_call.html"))
        assert len(rows) == 2
        for row in rows:
            time_stamp = datetime.fromisoformat(row["time_stamp"]).timestamp()
            assert abs(time_stamp - int(row["value"]) / 1000) < 0.5


class TestJSInstrumentBeforeSerialization(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = "Stealth does not call the page's toJSON."

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window": ["name", "btoa"]},
    ]

    def test_time_and_url_are_those_of_the_call(self):
        path = "/js_instrument/slow_to_json.html"
        rows = self._js_rows(self.visit(path))
        assert [row["operation"] for row in rows] == ["set", "call"]
        for row in rows:
            called = int(row["value"] or json.loads(row["arguments"])[0])
            time_stamp = datetime.fromisoformat(row["time_stamp"]).timestamp()
            assert abs(time_stamp - called / 1000) < 0.5
        url = self.server.base + path
        assert [row["document_url"] for row in rows] == [url, url + "?pushed"]


class TestJSInstrumentForgedRecords(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = "A page cannot reach the stealth records."

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [{"window": ["name"]}]

    def test_forged_time_is_replaced_if_invalid(self):
        rows = self._js_rows(self.visit("/js_instrument/forged_records.html"))
        times = {
            row["value"]: datetime.fromisoformat(row["time_stamp"]).timestamp()
            for row in rows
        }
        assert times.pop("valid time") == 10**9
        [now] = [value for value in times if value.isdigit()]
        assert set(times) >= {"no time", "text", "out of range", now}
        for time in times.values():
            assert abs(time - int(now) / 1000) < 5

    @pytest.mark.parametrize("in_srcdoc", [False, True])
    def test_forged_url_has_the_origin_of_the_document(self, in_srcdoc):
        page = "/js_instrument/forged_records"
        url = self.server.base + page + ("_in_srcdoc.html" if in_srcdoc else ".html")
        rows = self._js_rows(self.visit(url, sleep_after=1))
        documents = {row["value"]: row["document_url"] for row in rows}
        own = "about:srcdoc" if in_srcdoc else url
        forged = own if in_srcdoc else self.server.base + "/forged"
        assert documents.pop("own origin") == forged
        assert {"other origin", "getter", "no URL", "about"} < set(documents)
        assert set(documents.values()) == {own}
        for row in rows:
            if not in_srcdoc and row["value"] == "own origin":
                assert row["top_level_url"] == forged
            else:
                assert row["top_level_url"] == url


class TestJSInstrumentDocumentUrl(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [{"window": ["name"]}]

    def test_document_url_is_the_one_at_the_call(self):
        path = "/js_instrument/document_url_of_call.html"
        rows = self._js_rows(self.visit(path, sleep_after=1))
        url = self.server.base + path
        for in_frame, loaded in ((False, url), (True, url + "?frame")):
            in_document = [row for row in rows if (row["frame_id"] != 0) == in_frame]
            assert {row["value"]: row["document_url"] for row in in_document} == {
                "loaded": loaded,
                "pushed": url + "?pushed",
                "hash": url + "?pushed#hash",
            }
            if not in_frame:
                for row in in_document:
                    assert row["top_level_url"] == row["document_url"]


class RecordSessionCommand(BaseCommand):
    """Appends the WebDriver session id, which changes on a browser restart"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        with self.path.open("a") as f:
            f.write(f"{webdriver.session_id}\n")


class CheckStatusAfterReturnCommand(BaseCommand):
    """Checks the instrument once leave_and_return.html is back"""

    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        WebDriverWait(webdriver, 60).until(title_is("Returned"))
        blocked = browser_commands._check_js_instrumentation_status(
            self, browser_params, extension_socket
        )
        if blocked:
            raise blocked


class TestJSInstrumentBlockedByCSP(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = (
        "The stealth instrument does not inject a page script, so a CSP cannot "
        "block it."
    )

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.navigator": ["userAgent"]}
    ]

    def csp_url(self, policy: str, page: str = "js_instrument/csp.html") -> str:
        query = urlencode({"csp": policy})
        return f"{self.server.base_nopath}/MAGIC_CSP/test_pages/{page}?{query}"

    def crawl(self, *sequences: CommandSequence) -> Path:
        """Run the sequences in one browser, tolerating no command failure"""
        manager_params, browser_params = self.get_config(None)
        manager_params.num_browsers = 1
        manager_params.failure_limit = 0
        browser_params[0].http_instrument = True
        db = self.tmpdir / "crawl-data.sqlite"
        with TaskManager(
            manager_params, browser_params[:1], SQLiteStorageProvider(db), None
        ) as manager:
            for sequence in sequences:
                manager.execute_command_sequence(sequence)
        return db

    def visit_policies(self, *policies: str) -> Tuple[Path, List[Tuple[str, str]]]:
        """Returns the outcome of each policy's GetCommand"""
        sequences = []
        for policy in policies:
            sequence = CommandSequence(self.csp_url(policy), blocking=True)
            sequence.append_command(GetCommand(sequence.url, 0), timeout=60)
            sequence.append_command(
                RecordSessionCommand(self.tmpdir / "sessions"), timeout=10
            )
            sequences.append(sequence)
        db = self.crawl(*sequences)
        rows = db_utils.query_db(
            db,
            "SELECT command_status, error FROM crawl_history "
            "WHERE command = 'GetCommand' ORDER BY rowid",
            as_tuple=True,
        )
        return db, [(status, error or "") for status, error in rows]

    def test_blocked_instrument_is_reported(self):
        policies = [
            "script-src 'self'",
            "default-src 'none'; script-src 'self'",
            # Inline event handlers can run.
            "script-src-elem 'none'; script-src-attr 'unsafe-inline'",
            "sandbox allow-scripts; script-src 'self'",
            # Only the first of duplicate directives counts.
            "script-src 'self'; script-src 'none'",
            # The page script runs, but its eval does not.
            "script-src 'self' 'unsafe-inline'",
            "require-trusted-types-for 'script'",
        ]
        db, commands = self.visit_policies(*policies)
        assert len(commands) == len(policies)
        for policy, (status, error) in zip(policies, commands):
            assert status == "error", policy
            assert "JS instrumentation failed for" in error, policy

        # The rest of the visit ran, always in the same browser.
        sessions = (self.tmpdir / "sessions").read_text().splitlines()
        assert len(sessions) == len(policies)
        assert len(set(sessions)) == 1
        assert not db_utils.query_db(db, "SELECT visit_id FROM incomplete_visits")

    def test_page_can_neither_see_nor_erase_the_failure(self):
        page = "js_instrument/wipe_attributes.html"
        sequences = []
        for policy in ["script-src 'self'", "script-src 'self' 'unsafe-inline'"]:
            sequence = CommandSequence(self.csp_url(policy, page), blocking=True)
            sequence.append_command(GetCommand(sequence.url, 1), timeout=60)
            sequences.append(sequence)
        db = self.crawl(*sequences)
        rows = db_utils.query_db(
            db,
            "SELECT error FROM crawl_history WHERE command = 'GetCommand'",
            as_tuple=True,
        )
        assert len(rows) == 2
        for (error,) in rows:
            assert "JS instrumentation failed for" in (error or "")
        seen = db_utils.query_db(
            db,
            "SELECT url FROM http_requests WHERE url LIKE '%/attributes-%'",
            as_tuple=True,
        )
        assert [url.rsplit("/", 1)[1] for (url,) in seen] == ["attributes-"] * 2

    def test_page_without_any_script_is_ok(self):
        policies = [
            "script-src 'none'",
            "script-src 'none' 'report-sample'",
            "default-src 'none'",
            "script-src-elem 'none'; script-src-attr 'none'",
            # Hosts do not allow inline event handlers.
            "script-src-elem 'none'; script-src-attr 'self'",
            "sandbox",
        ]
        db, commands = self.visit_policies(*policies)
        assert commands == [("ok", "")] * len(policies)
        assert not self._js_rows(db)

    def test_failure_does_not_leak_into_the_next_visit(self):
        _, commands = self.visit_policies(
            "script-src 'self'", "script-src 'self' 'unsafe-inline' 'unsafe-eval'"
        )
        assert [status for status, _ in commands] == ["error", "ok"]

    def test_blocked_iframe_does_not_fail_the_page(self):
        url = f"{self.server.base}/js_instrument/embeds_blocked.html"
        sequence = CommandSequence(url, blocking=True)
        sequence.append_command(GetCommand(url, 1), timeout=60)
        db = self.crawl(sequence)
        assert not db_utils.any_command_failed(db)
        assert self._js_rows(db)

    def test_allowed_inline_script_is_ok(self):
        db, commands = self.visit_policies(
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'"
        )
        assert commands == [("ok", "")]
        assert self._js_rows(db)

    def test_browse_command_still_follows_links(self):
        url = self.csp_url("script-src 'self'", "simple_a.html")
        sequence = CommandSequence(url, blocking=True)
        sequence.append_command(BrowseCommand(url, num_links=1, sleep=0), timeout=60)
        db = self.crawl(sequence)
        rows = db_utils.query_db(
            db,
            "SELECT command_status FROM crawl_history WHERE command = 'BrowseCommand'",
        )
        assert [row["command_status"] for row in rows] == ["error"]
        documents = db_utils.query_db(
            db,
            "SELECT DISTINCT url FROM http_requests "
            "WHERE resource_type = 'main_frame'",
        )
        assert len(documents) == 2

    def test_browse_command_reports_blocked_link(self):
        url = f"{self.server.base}/js_instrument/link_to_blocked.html"
        sequence = CommandSequence(url, blocking=True)
        sequence.append_command(BrowseCommand(url, num_links=1, sleep=0), timeout=60)
        db = self.crawl(sequence)
        rows = db_utils.query_db(
            db,
            "SELECT error FROM crawl_history WHERE command = 'BrowseCommand'",
            as_tuple=True,
        )
        assert len(rows) == 1
        assert "JS instrumentation failed for" in (rows[0][0] or "")

    def test_blocked_page_is_reported_after_going_back_to_it(self):
        url = self.csp_url("script-src 'self'", "js_instrument/leave_and_return.html")
        sequence = CommandSequence(url, blocking=True)
        sequence.append_command(GetCommand(url, 0), timeout=60)
        # GetCommand itself would report whichever page is current by then.
        sequence.append_command(CheckStatusAfterReturnCommand(), timeout=90)
        db = self.crawl(sequence)
        rows = db_utils.query_db(
            db,
            "SELECT error FROM crawl_history "
            "WHERE command = 'CheckStatusAfterReturnCommand'",
            as_tuple=True,
        )
        assert len(rows) == 1
        assert "JS instrumentation failed for" in (rows[0][0] or "")


class TestJSInstrumentSVGDocument(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window.navigator": ["userAgent"]}
    ]

    def test_script_is_recorded(self):
        db = self.visit("/js_instrument/script_in_svg.svg")
        assert [row["symbol"] for row in self._js_rows(db)] == [
            "window.navigator.userAgent"
        ]


class TestJSInstrumentAfterStackOverflow(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = None

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [
        {"window": ["name", "btoa"]},
        {"window.navigator": ["userAgent"]},
        {"window.document": ["title"]},
    ]

    def test_every_document_still_records(self):
        db = self.visit("/js_instrument/stack_overflow.html", sleep_after=5)
        recorded = {
            row["value"]
            for row in self._js_rows(db)
            if row["symbol"] == "window.name" and row["operation"] == "set"
        }
        assert recorded == {
            f"{use}{pad}" for use in ("call", "get", "set") for pad in range(40)
        }


class TestJSInstrumentAfterFailedSet(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = (
        "window.instrumentJS declares the target, and the object graph is "
        "built by the page rather than being a real browser API."
    )

    def test_later_get_is_recorded(self):
        db = self.visit("/js_instrument/set_on_frozen_object.html")
        assert [
            row["value"]
            for row in self._js_rows(db)
            if row["symbol"] == "prototype.member" and row["operation"] == "get"
        ] == ["original"]


class TestJSInstrumentSetInToJSON(OpenWPMJSTest):
    STEALTH_UNSUPPORTED_REASON = "Stealth does not call the page's toJSON."

    JS_INSTRUMENT_SETTINGS: List[Union[str, dict]] = [{"window": ["name", "btoa"]}]

    def test_nested_use_is_not_recorded(self):
        db = self.visit("/js_instrument/set_in_to_json.html")
        rows = [(r["symbol"], r["operation"], r["value"]) for r in self._js_rows(db)]
        assert rows == [("window.name", "set", '"outer"')]


@pytest.mark.pyonly
@pytest.mark.parametrize("while_browsing", [False, True])
def test_silent_extension_is_an_error(tmp_path, monkeypatch, while_browsing):
    monkeypatch.setattr(browser_commands, "JS_INSTRUMENT_STATUS_TIMEOUT", 0.05)
    monkeypatch.setattr(browser_commands, "tab_restart_browser", MagicMock())
    monkeypatch.setattr(browser_commands, "close_other_windows", MagicMock())
    command: BaseCommand = GetCommand("http://localhost", 0)
    if while_browsing:
        # Only the linked page's check is reached.
        link = MagicMock()
        monkeypatch.setattr(GetCommand, "execute", MagicMock())
        monkeypatch.setattr(browser_commands, "get_intra_links", lambda *_: [link])
        monkeypatch.setattr(browser_commands, "is_displayed", lambda _: True)
        monkeypatch.setattr(browser_commands, "wait_until_loaded", MagicMock())
        command = BrowseCommand("http://localhost", 1, 0)
    command.set_visit_browser_id(VisitId(1), BrowserId(1))
    browser_params = MagicMock(js_instrument=True, bot_mitigation=False)
    browser_params.profile_path = tmp_path
    with pytest.raises(CommandExecutionError, match="did not answer"):
        command.execute(MagicMock(), browser_params, MagicMock(), MagicMock())


class TestJSInstrumentNoGlobals(OpenWPMJSTest):
    """The injected script leaves nothing behind that the page can see (#1187)."""

    JS_INSTRUMENT_SETTINGS = [{"window": ["name"]}]

    def test_no_globals(self):
        db = self.visit("/js_instrument/no_globals.html")
        rows = db_utils.get_javascript_entries(db, all_columns=True)
        assert [r["value"] for r in rows if r["operation"] == "set"] == [
            "false,false,undefined,undefined"
        ]
