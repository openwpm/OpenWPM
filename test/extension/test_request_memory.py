import json
from pathlib import Path
from time import sleep
from typing import Any

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.task_manager import TaskManager

from ..conftest import FullConfig
from ..utilities import ServerUrls

# Counts the event details of finished requests that are still reachable. The
# instrument holds them in the same entries as the response bodies.
TRACK_REQUESTS = """
const requests = [];
const { onBeforeRequest } = browser.webRequest;
const addListener = onBeforeRequest.addListener.bind(onBeforeRequest);
onBeforeRequest.addListener = (listener, ...rest) =>
  addListener((details) => {
    requests.push([details.url, new WeakRef(details)]);
    return listener(details);
  }, ...rest);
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


def test_finished_requests_are_released(
    default_params: FullConfig, xpi: None, server: ServerUrls
) -> None:
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].save_content = True
    browser_params[0].custom_params["pre_instrumentation_code"] = TRACK_REQUESTS
    data_dir = manager_params.data_directory
    report = data_dir / "report.json"
    manager = TaskManager(
        manager_params,
        browser_params[:1],
        SQLiteStorageProvider(data_dir / "crawl-data.sqlite"),
        LevelDbProvider(data_dir / "content.ldb"),
    )
    sequence = CommandSequence(f"{server.base}/http_test_page.html")
    sequence.get(sleep=2)
    sequence.append_command(AbortRequestAndDump(report), timeout=30)
    manager.execute_command_sequence(sequence)
    manager.close()

    requests = json.loads(report.read_text())
    for path in ("MAGIC_REDIRECT", "CONNECTION_ABORT"):
        assert any(path in url for url, _ in requests), path
    assert [url for url, reachable in requests if reachable] == []
