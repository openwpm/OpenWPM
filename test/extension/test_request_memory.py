import json
from base64 import b64decode
from pathlib import Path
from time import sleep
from typing import Any

import pytest

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.task_manager import TaskManager
from openwpm.utilities import db_utils

from ..conftest import FullConfig
from ..utilities import ServerUrls

# Counts the event details, body listeners and started responses of finished requests that are still
# reachable.
TRACK_REQUESTS = """
const requests = [];
const { onBeforeRequest } = browser.webRequest;
const addListener = onBeforeRequest.addListener.bind(onBeforeRequest);
onBeforeRequest.addListener = (listener, ...rest) =>
  addListener((details) => {
    requests.push([details.url, new WeakRef(details)]);
    return listener(details);
  }, ...rest);
const { set } = Map.prototype;
Map.prototype.set = function (key, value) {
  if (value?.statusLine) {
    requests.push([`response ${key}`, new WeakRef(value)]);
  }
  if (value?.getResponseBody) {
    requests.push([`body listener ${key}`, new WeakRef(value)]);
  }
  if (value && Object.keys(value).join() === "pending,type,isOpen") {
    requests.push([`wait for request ${key}`, new WeakRef(value)]);
  }
  return set.call(this, key, value);
};
setInterval(() => {
  const report = requests.map(([url, ref]) => [url, ref.deref() !== undefined]);
  browser.profileDirIO.writeFile("requests.json", JSON.stringify(report));
}, 500);
"""


class AbortRequestAndDump(BaseCommand):
    def __init__(self, path: Path) -> None:
        self.path = path

    def execute(
        self,
        webdriver: Any,
        browser_params: Any,
        manager_params: Any,
        extension_socket: Any,
    ) -> None:
        webdriver.execute_script("fetch('/CONNECTION_ABORT/').catch(() => {})")
        sleep(1)
        for _ in range(3):
            with webdriver.context(webdriver.CONTEXT_CHROME):
                webdriver.execute_script("""
                    Services.obs.notifyObservers(null, "child-gc-request");
                    Services.obs.notifyObservers(null, "child-cc-request");
                    """)
            sleep(1)
        profile = Path(webdriver.capabilities["moz:profile"])
        self.path.write_text((profile / "requests.json").read_text())


@pytest.mark.parametrize(
    "page, paths",
    [
        ("http_test_page.html", ("MAGIC_REDIRECT", "CONNECTION_ABORT")),
        ("service_worker_answers.html", ("from_worker", "from_network")),
    ],
)
def test_finished_requests_are_released(
    default_params: FullConfig,
    xpi: None,
    server: ServerUrls,
    page: str,
    paths: tuple[str, ...],
) -> None:
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].save_content = True
    browser_params[0].custom_params["pre_instrumentation_code"] = TRACK_REQUESTS
    data_dir = manager_params.data_directory
    db = data_dir / "crawl-data.sqlite"
    report = data_dir / "report.json"
    manager = TaskManager(
        manager_params,
        browser_params[:1],
        SQLiteStorageProvider(db),
        LevelDbProvider(data_dir / "content.ldb"),
    )
    sequence = CommandSequence(f"{server.base}/{page}")
    sequence.get(sleep=2)
    sequence.append_command(AbortRequestAndDump(report), timeout=30)
    manager.execute_command_sequence(sequence)
    manager.close()

    requests = json.loads(report.read_text())
    for path in (*paths, "body listener", "wait for request"):
        assert any(path in url for url, _ in requests), path
    assert [url for url, reachable in requests if reachable] == []
    assert any(url.startswith("response ") for url, _ in requests)

    if page == "service_worker_answers.html":
        # Its second onBeforeRequest has the id of the first.
        [row] = db_utils.query_db(
            db,
            "SELECT visit_id, post_body_raw FROM http_requests WHERE url LIKE ?",
            ("%/from_network",),
        )
        [visit] = db_utils.query_db(db, "SELECT visit_id FROM site_visits")
        assert row["visit_id"] == visit["visit_id"]
        [[_, body]] = json.loads(row["post_body_raw"])
        assert b64decode(body) == b"from_network"
