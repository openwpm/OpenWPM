"""Runs test/manual_test.py the way a developer does"""

import json
import os
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import psutil
import pytest

from openwpm.errors import ConfigError

from .manual_test import get_browser_params

TIMEOUT = 300
CHECK_PAGE = """\
print("TITLE", driver.title)
print("AGENT", driver.execute_script("return navigator.userAgent"))
print("SOURCE", driver.execute_script("return `${HTMLCanvasElement.prototype.toDataURL}`"))
exit
"""


class ManualTest:
    def __init__(self, tmp_path: Path, args: tuple[str, ...], stdin: str) -> None:
        self.output = tmp_path / "output.txt"
        self.tmpdir = tmp_path / "tmp"
        self.tmpdir.mkdir()
        session = tmp_path / "session.txt"
        session.write_text(stdin)
        # Files, because a leftover browser would keep a pipe open
        with session.open() as stdin_file, self.output.open("w") as output_file:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "test.manual_test", *args],
                cwd=Path(__file__).parents[1],
                stdin=stdin_file,
                stdout=output_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=os.environ
                | {
                    "MOZ_HEADLESS": "1",
                    "TMPDIR": str(self.tmpdir),
                    "IPYTHONDIR": str(tmp_path / "ipython"),
                    "NODE_DISABLE_COMPILE_CACHE": "1",
                },
            )

    def running(self) -> list[psutil.Process]:
        """The processes of its group: all but Firefox's crash helper"""
        processes = []
        for process in psutil.process_iter():
            with suppress(ProcessLookupError, psutil.NoSuchProcess):
                if (
                    os.getpgid(process.pid) == self.process.pid
                    and process.status() != psutil.STATUS_ZOMBIE
                ):
                    processes.append(process)
        return processes

    def wait_until_started(self) -> None:
        """Waits for the page and the extension, without the help of a webdriver"""
        for _ in range(TIMEOUT):
            if '"GET /test_pages/ HTTP/1.1" 200' in self.output.read_text() and any(
                self.tmpdir.glob("firefox*/OPENWPM_STARTUP_SUCCESS.txt")
            ):
                return
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(1)
        pytest.fail("The page or the extension did not load")

    def finish(self) -> str:
        """Checks that it exits and leaves nothing behind, returns the output"""
        assert self.process.wait(TIMEOUT) == 0
        psutil.wait_procs(self.running(), timeout=10)
        assert self.running() == []
        assert list(self.tmpdir.iterdir()) == []
        output = self.output.read_text()
        port = int(output.split("...serving at port ")[1].split()[0])
        with socket.socket() as client:
            assert client.connect_ex(("localhost", port)) != 0
        return output


@contextmanager
def manual_test(tmp_path: Path, *args: str, stdin: str = "") -> Iterator[ManualTest]:
    tool = ManualTest(tmp_path, args, stdin)
    try:
        yield tool
    finally:
        with suppress(ProcessLookupError):
            os.killpg(tool.process.pid, signal.SIGKILL)
        tool.process.wait()
        print(tool.output.read_text())


@pytest.mark.pyonly
def test_help(tmp_path: Path) -> None:
    with manual_test(tmp_path, "--help") as tool:
        assert tool.process.wait(TIMEOUT) == 0
        assert "--selenium" in tool.output.read_text()


@pytest.mark.pyonly
@pytest.mark.parametrize("load_browser_params", [True, False])
def test_browser_params(load_browser_params: bool) -> None:
    params = get_browser_params(load_browser_params, None)
    enabled = not load_browser_params
    assert params.http_instrument is enabled
    assert params.js_instrument is enabled
    assert params.navigation_instrument is enabled
    assert params.storage_instrument


@pytest.mark.pyonly
def test_stealth_settings_are_only_validated_with_stealth(tmp_path: Path) -> None:
    settings = {"stealth_js_instrument_settings": [{"invalid": True}]}
    params = tmp_path / "browser_params.json"
    params.write_text(json.dumps(settings))
    assert (
        get_browser_params(False, str(params)).cleaned_stealth_js_instrument_settings
        is None
    )
    params.write_text(json.dumps(settings | {"stealth_js_instrument": True}))
    with pytest.raises(ConfigError, match="stealth_js_instrument_settings"):
        get_browser_params(False, str(params))


def test_selenium(tmp_path: Path) -> None:
    with manual_test(tmp_path, "--selenium", stdin=CHECK_PAGE) as tool:
        output = tool.finish()
    assert "TITLE Directory listing for /test_pages/" in output
    assert "SOURCE function" in output
    assert "[native code]" not in output


@pytest.mark.usefixtures("xpi")
def test_selenium_without_extension(tmp_path: Path) -> None:
    params = tmp_path / "browser_params.json"
    params.write_text(
        json.dumps(
            {
                "js_instrument": True,
                "prefs": {"general.useragent.override": "from the file"},
            }
        )
    )
    args = ("--selenium", "--no-extension", "--browser-params-file", str(params))
    with manual_test(tmp_path, *args, stdin=CHECK_PAGE) as tool:
        output = tool.finish()
    assert "TITLE Directory listing for /test_pages/" in output
    assert "AGENT from the file" in output
    assert "[native code]" in output


@pytest.mark.usefixtures("xpi")
def test_web_ext(tmp_path: Path) -> None:
    with manual_test(tmp_path) as tool:
        tool.wait_until_started()
        os.killpg(tool.process.pid, signal.SIGINT)  # what Ctrl+C does
        tool.finish()
