from pathlib import Path
from sqlite3 import Row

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
          await new Promise((resolve) => setTimeout(resolve, 9000));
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
        browser.tabs.get = async (tabId) => {
          await new Promise((resolve) => setTimeout(resolve, 3000));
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
