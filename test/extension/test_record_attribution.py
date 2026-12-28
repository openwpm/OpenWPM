from pathlib import Path
from sqlite3 import Row
from typing import Any

import pytest

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.task_manager import TaskManager
from openwpm.utilities import db_utils

from ..conftest import FullConfig, TaskManagerCreator
from ..utilities import ServerUrls

URL_COLUMNS = {
    "http_requests": "url",
    "http_responses": "url",
    "http_redirects": "old_request_url",
    "navigations": "url",
    "dns_responses": "redirect_url",
}


def _config(params: FullConfig, extension_code: str) -> FullConfig:
    manager_params, browser_params = params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].navigation_instrument = True
    browser_params[0].dns_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = extension_code
    return manager_params, browser_params[:1]


def _rows(db: Path, table: str, url_part: str) -> list[Row]:
    return db_utils.query_db(
        db,
        f"SELECT * FROM {table} WHERE {URL_COLUMNS[table]} LIKE ?",
        (f"%{url_part}%",),
    )


def _late(*events: str) -> str:
    return """
        const secondVisit = new Promise((resolve) => {
          browser.webRequest.onBeforeRequest.addListener(resolve, {
            urls: ["*://*/*simple_b.html"],
          });
        });
        for (const name of %s) {
          const event = browser.webRequest[name];
          const addListener = event.addListener.bind(event);
          event.addListener = (listener, ...rest) =>
            addListener((details) => {
              secondVisit.then(() => listener(details));
            }, ...rest);
        }
        """ % list(events)


def test_late_response_is_in_the_visit_of_its_request(
    default_params: FullConfig, xpi: None, server: ServerUrls
) -> None:
    """The first visit's redirect and response arrive during the second one."""
    manager_params, browser_params = _config(
        default_params,
        _late("onBeforeRedirect", "onCompleted"),
    )
    browser_params[0].save_content = True
    data_dir = manager_params.data_directory
    db = data_dir / "crawl-data.sqlite"
    manager = TaskManager(
        manager_params,
        browser_params,
        SQLiteStorageProvider(db),
        LevelDbProvider(data_dir / "content.ldb"),
    )
    url = f"{server.base_nopath}/MAGIC_REDIRECT/simple_a?dst=/test_pages/simple_a.html"
    manager.get(url)
    manager.get(f"{server.base}/simple_b.html", sleep=5)
    manager.close()

    [visit] = db_utils.query_db(
        db, "SELECT visit_id FROM site_visits WHERE site_url = ?", (url,)
    )
    for table in ("http_requests", "http_redirects", "http_responses"):
        visit_ids = {row["visit_id"] for row in _rows(db, table, "simple_a")}
        assert visit_ids == {visit["visit_id"]}, table
    [response] = _rows(db, "http_responses", "simple_a")
    assert response["content_hash"] != "<error>"
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


class FetchUnknownHost(BaseCommand):
    def execute(
        self,
        webdriver: Any,
        browser_params: Any,
        manager_params: Any,
        extension_socket: Any,
    ) -> None:
        # Waits for the lookup, closing the tab would abort the request.
        webdriver.execute_script(
            "return fetch('http://example.invalid/').catch(() => null)"
        )


@pytest.mark.parametrize("http_instrument", [True, False])
def test_late_dns_row_is_in_the_visit_of_its_request(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    http_instrument: bool,
) -> None:
    """The first visit's responses and errors arrive during the second one."""
    params = _config(
        default_params, _late("onHeadersReceived", "onCompleted", "onErrorOccurred")
    )
    params[1][0].http_instrument = http_instrument
    manager, db = task_manager_creator(params)
    url = f"{server.base_nopath}/MAGIC_REDIRECT/simple_a?dst=/test_pages/simple_a.html"
    sequence = CommandSequence(url)
    sequence.get()
    sequence.append_command(FetchUnknownHost())
    manager.execute_command_sequence(sequence)
    manager.get(f"{server.base}/simple_b.html", sleep=15)
    manager.close()

    [visit] = db_utils.query_db(
        db, "SELECT visit_id FROM site_visits WHERE site_url = ?", (url,)
    )
    visit_ids = {
        name: {row["visit_id"] for row in _rows(db, "dns_responses", name)}
        for name in ("simple_a", "example.invalid")
    }
    assert visit_ids == dict.fromkeys(visit_ids, {visit["visit_id"]})


def test_dns_row_of_a_finished_request_is_in_no_visit(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    manager, db = task_manager_creator(
        _config(default_params, _late("onHeadersReceived"))
    )
    manager.get(f"{server.base}/simple_a.html")
    manager.get(f"{server.base}/simple_b.html", sleep=15)
    manager.close()

    visit_ids = {row["visit_id"] for row in _rows(db, "dns_responses", "simple_a")}
    assert visit_ids == {-1}


def test_late_record_keeps_its_visit(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Records of the first visit are only complete during the second one."""
    params = _config(
        default_params,
        """
        const late = (fn) => async (...args) => {
          const result = await fn(...args);
          await new Promise((resolve) => setTimeout(resolve, 15000));
          return result;
        };
        browser.tabs.get = late(browser.tabs.get);
        browser.dns.resolve = late(browser.dns.resolve);
        """,
    )
    manager, db = task_manager_creator(params)
    urls = [
        f"{server.base_nopath}/MAGIC_REDIRECT/{page}?dst=/test_pages/{page}.html"
        for page in ("simple_a", "simple_b")
    ]
    manager.get(urls[0])
    manager.get(urls[1], sleep=15)
    manager.close()

    visits = {
        row["site_url"]: row["visit_id"]
        for row in db_utils.query_db(db, "SELECT * FROM site_visits")
    }
    for table in URL_COLUMNS:
        for url, page in zip(urls, ("simple_a", "simple_b")):
            visit_ids = {row["visit_id"] for row in _rows(db, table, page)}
            assert visit_ids == {visits[url]}, (table, page)
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


def _slow_lookups(delay: int) -> str:
    return f"""
        const get = browser.tabs.get;
        browser.tabs.get = async (tabId) => {{
          await new Promise((resolve) => setTimeout(resolve, {delay}));
          return get(tabId);
        }};
        """


def test_visit_ends_once_the_handlers_are_done(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The browser closes as soon as the visit is saved."""
    manager, db = task_manager_creator(_config(default_params, _slow_lookups(9000)))
    manager.get(f"{server.base}/simple_a.html")
    manager.close()

    for table in URL_COLUMNS.keys() - {"http_redirects", "dns_responses"}:
        assert _rows(db, table, "simple_a"), table
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


def test_visit_waits_for_a_handler_that_starts_during_the_wait(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The response arrives after Finalize, while only the DNS handler runs."""
    code = """
        const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
        let lookupTime = 0;
        let responseArrives;
        const response = new Promise((resolve) => (responseArrives = resolve));
        const { onCompleted } = browser.webRequest;
        const addListener = onCompleted.addListener.bind(onCompleted);
        onCompleted.addListener = (listener, ...rest) =>
          addListener(async (details) => {
            await sleep(7500);
            lookupTime = 2000;
            responseArrives();
            listener(details);
          }, ...rest);
        const { resolve } = browser.dns;
        browser.dns.resolve = async (...args) => {
          await response;
          await sleep(500);
          return resolve(...args);
        };
        const { get } = browser.tabs;
        browser.tabs.get = async (tabId) => {
          await sleep(lookupTime);
          return get(tabId);
        };
        """
    manager, db = task_manager_creator(_config(default_params, code))
    manager.get(f"{server.base}/simple_a.html")
    manager.close()

    [visit] = db_utils.query_db(db, "SELECT visit_id FROM site_visits")
    for table in ("dns_responses", "http_responses"):
        visits = {row["visit_id"] for row in _rows(db, table, "simple_a")}
        assert visits == {visit["visit_id"]}, table


def _slow_responses(simple_a: str, simple_b: str) -> str:
    """Only the handlers of the two pages' responses wait, each for its promise."""
    return f"""
        const get = browser.tabs.get;
        const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
        let secondStarts;
        const second = new Promise((resolve) => (secondStarts = resolve));
        let next;
        for (const [page, wait] of Object.entries({{
          simple_a: () => {simple_a},
          simple_b: () => {simple_b},
        }})) {{
          browser.webRequest.onCompleted.addListener(() => (next = wait), {{
            urls: [`*://*/*${{page}}.html`],
          }});
        }}
        browser.tabs.get = async (tabId) => {{
          const wait = next;
          next = undefined;
          await wait?.();
          return get(tabId);
        }};
        """


def _unfinished(params: FullConfig) -> list[str]:
    return [
        line.split(": ")[-1]
        for line in params[0].log_path.read_text().splitlines()
        if "Handlers still running" in line
    ]


def test_handler_that_hangs_holds_up_one_visit(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    code = _slow_responses("new Promise(() => {})", "undefined")
    params = _config(default_params, code)
    manager, db = task_manager_creator(params)
    for page in ("simple_a", "simple_b", "simple_c"):
        manager.get(f"{server.base}/{page}.html")
    manager.close()

    assert _unfinished(params) == ["onCompleted"]
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")
    for page in ("simple_b", "simple_c"):
        assert _rows(db, "http_responses", page), page
    full_waits = db_utils.query_db(
        db,
        "SELECT site_url FROM site_visits NATURAL JOIN crawl_history"
        " WHERE command = 'CloseWindowsCommand' AND duration > 7000",
        as_tuple=True,
    )
    assert full_waits == [(f"{server.base}/simple_a.html",)]


def test_visit_waits_although_an_older_handler_ends(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The first visit's handler ends while the second visit's still runs."""
    code = _slow_responses(
        "second.then(() => sleep(1000))", "(secondStarts(), sleep(9000))"
    )
    params = _config(default_params, code)
    manager, db = task_manager_creator(params)
    for page in ("simple_a", "simple_b"):
        manager.get(f"{server.base}/{page}.html")
    manager.close()

    assert _unfinished(params) == ["onCompleted"]
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")
    for page in ("simple_a", "simple_b"):
        assert _rows(db, "http_responses", page), page


def test_rows_keep_details_of_closed_tab(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The tab counts as closed after its first lookup."""
    params = _config(
        default_params,
        """
        const get = browser.tabs.get;
        const seen = new Set();
        browser.tabs.get = async (tabId) => {
          if (seen.has(tabId)) {
            throw new Error("closed");
          }
          const tab = await get(tabId);
          seen.add(tabId);
          return tab;
        };
        """,
    )
    manager, db = task_manager_creator(params)
    manager.get(
        f"{server.base_nopath}/MAGIC_REDIRECT/simple_a?dst=/test_pages/simple_a.html"
    )
    manager.close()

    for table in URL_COLUMNS.keys() - {"dns_responses"}:
        rows = _rows(db, table, "simple_a")
        assert rows, table
        for row in rows:
            assert row["window_id"] > 0
            assert row["incognito"] == 0


def test_late_js_record_keeps_its_top_level_url(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The records arrive when the tab shows another page of the same origin."""
    params = _config(
        default_params,
        """
        const navigated = new Promise((resolve) => {
          browser.webNavigation.onCompleted.addListener(resolve, {
            url: [{ pathSuffix: "simple_a.html" }],
          });
        });
        const { onMessage } = browser.runtime;
        const addListener = onMessage.addListener.bind(onMessage);
        onMessage.addListener = (listener) =>
          addListener((message, sender) => {
            if (message.type === "status") {
              return listener(message, sender);
            }
            navigated.then(async () => {
              const tab = await browser.tabs.get(sender.tab.id);
              listener(message, { ...sender, tab });
            });
          });
        """,
    )
    params[1][0].js_instrument = True
    params[1][0].js_instrument_settings = [
        {"window.navigator": ["userAgent", "platform"]}
    ]
    manager, db = task_manager_creator(params)
    url = f"{server.base}/js_instrument/record_while_leaving.html"
    manager.get(url + "?next", sleep=3)
    manager.close()

    rows = db_utils.query_db(
        db,
        "SELECT DISTINCT frame_id != 0, top_level_url FROM javascript "
        "WHERE document_url LIKE '%/record_while_leaving.html%'",
        as_tuple=True,
    )
    assert set(rows) == {(0, url + "?pushed"), (1, url + "?pushed")}


def test_rows_survive_closed_tab(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The tab closes before its details are looked up."""
    params = _config(
        default_params,
        """
        const get = browser.tabs.get;
        let visited;
        browser.tabs.get = async (tabId) => {
          visited ??= tabId;
          while (tabId === visited) {
            await get(tabId); // Throws once the tab has closed
            await new Promise((resolve) => setTimeout(resolve, 100));
          }
          return get(tabId);
        };
        """,
    )
    manager, db = task_manager_creator(params)
    manager.get(
        f"{server.base_nopath}/MAGIC_REDIRECT/simple_a?dst=/test_pages/simple_a.html"
    )
    manager.close()

    for table in URL_COLUMNS.keys() - {"dns_responses"}:
        rows = _rows(db, table, "simple_a")
        assert rows, table
        for row in rows:
            assert row["tab_id"] > 0
            assert (row["window_id"], row["incognito"]) == (None, None)


def test_navigation_is_not_paired_with_the_next_one(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The first navigation's tab lookup lasts until the second one starts."""
    params = _config(
        default_params,
        """
        const get = browser.tabs.get;
        let committed = false;
        let resume;
        browser.webNavigation.onCommitted.addListener(({ url }) => {
          committed = url.includes("record_then_navigate");
        });
        browser.tabs.get = async (tabId) => {
          resume?.();
          if (committed) {
            committed = false;
            await new Promise((resolve) => (resume = resolve));
          }
          return get(tabId);
        };
        """,
    )
    # They would look up the tab as well.
    params[1][0].http_instrument = False
    params[1][0].dns_instrument = False
    manager, db = task_manager_creator(params)
    manager.get(f"{server.base}/js_instrument/record_then_navigate.html", sleep=3)
    manager.close()

    for page in ("record_then_navigate", "simple_c"):
        [row] = _rows(db, "navigations", page)
        assert row["before_navigate_time_stamp"] <= row["committed_time_stamp"]


def test_popup_navigations_have_a_parent_frame_id(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """A popup commits its first about:blank before any onBeforeNavigate."""
    params = _config(default_params, "")
    params[1][0].prefs["dom.disable_open_during_load"] = False
    manager, db = task_manager_creator(params)
    manager.get(f"{server.base}/open_popup.html", sleep=3)
    manager.close()

    [popup] = _rows(db, "navigations", "simple_a")
    rows = [
        (row["url"], row["parent_frame_id"], row["before_navigate_time_stamp"] is None)
        for row in _rows(db, "navigations", "")
        if row["tab_id"] == popup["tab_id"]
    ]
    assert rows == [("about:blank", -1, True), (popup["url"], -1, False)]


def test_navigation_ordinals_are_taken_at_the_events(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """The tab is looked up only after the page has loaded."""
    params = _config(
        default_params,
        """
        const get = browser.tabs.get.bind(browser.tabs);
        browser.tabs.get = async (tabId) => {
          await new Promise((resolve) => setTimeout(resolve, 800));
          return get(tabId);
        };
        """,
    )
    manager, db = task_manager_creator(params)
    manager.get(f"{server.base}/http_test_page.html", sleep=4)
    manager.close()

    [navigation] = _rows(db, "navigations", "http_test_page.html")
    [response] = _rows(db, "http_responses", "http_test_page.html")
    images = _rows(db, "http_responses", "shared/test_image.png")
    assert images
    assert navigation["before_navigate_event_ordinal"] < response["event_ordinal"]
    for image in images:
        assert navigation["committed_event_ordinal"] < image["event_ordinal"]
