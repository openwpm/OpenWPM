from pathlib import Path
from typing import Any

from selenium.webdriver.support.ui import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.utilities import db_utils

from ..conftest import FullConfig, TaskManagerCreator
from ..utilities import ServerUrls


class FetchFromPageAndExtension(BaseCommand):
    def execute(
        self,
        webdriver: Any,
        browser_params: Any,
        manager_params: Any,
        extension_socket: Any,
    ) -> None:
        webdriver.execute_script(
            "return fetch('simple_b.html?from=page').then(() => 1)"
        )
        WebDriverWait(webdriver, 10).until(lambda d: d.get_cookie("extension_done"))


def _recorded(db: Path, sender: str) -> dict[str, int]:
    return {
        table: len(
            db_utils.query_db(
                db, f"SELECT * FROM {table} WHERE {url} LIKE ?", (f"%from={sender}",)
            )
        )
        for table, url in (
            ("http_requests", "url"),
            ("http_responses", "url"),
            ("dns_responses", "redirect_url"),
        )
    }


def test_only_requests_of_extensions_are_left_out(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """A page whose URL mentions an extension is still a page."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].dns_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = """
        browser.webRequest.onCompleted.addListener(async () => {
          await fetch("%(base)s/simple_b.html?from=extension");
          await browser.cookies.set({url: "%(base)s", name: "extension_done"});
        }, {urls: ["*://*/*from=page"]});
        """ % {"base": server.base}
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    sequence = CommandSequence(
        f"{server.base}/simple_a.html?x=moz-extension://a/fakeRequest"
    )
    sequence.get()
    sequence.append_command(FetchFromPageAndExtension())
    manager.execute_command_sequence(sequence)
    manager.close()

    assert not db_utils.any_command_failed(db)
    assert set(_recorded(db, "page").values()) == {1}
    assert set(_recorded(db, "extension").values()) == {0}
