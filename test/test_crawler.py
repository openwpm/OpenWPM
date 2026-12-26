import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, NamedTuple

import pytest

pytestmark = pytest.mark.pyonly

ROOT = Path(__file__).parent.parent
JOB = "1,http://example.com"


class Result(NamedTuple):
    returncode: int
    stderr: str
    events: list[dict[str, Any]]

    def named(self, name: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["name"] == name]


Crawl = Callable[..., Result]


@pytest.fixture
def crawl(tmp_path: Path) -> Crawl:
    def run(*jobs: str, scenario: str = "none", **env: str) -> Result:
        home = tmp_path / "home"
        cwd = tmp_path / "cwd"
        home.mkdir()
        cwd.mkdir()
        # A deadlocked crawler fails the test with TimeoutExpired
        process = subprocess.run(
            [sys.executable, "-m", "test.crawler_harness", scenario, *jobs],
            cwd=cwd,
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(ROOT),
                "HOME": str(home),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        events = [
            json.loads(line.removeprefix("EVENT "))
            for line in process.stdout.splitlines()
            if line.startswith("EVENT ")
        ]
        return Result(process.returncode, process.stderr, events)

    return run


def test_default_settings(crawl: Crawl, tmp_path: Path) -> None:
    result = crawl(JOB)
    assert result.returncode == 0, result.stderr
    (init,) = result.named("init")
    data_directory = tmp_path / "home" / "Desktop" / "crawl-data"
    assert init["data_directory"] == str(data_directory)
    assert init["log_path"] == str(data_directory / "openwpm.log")
    browser = init["browser"]
    assert browser["display_mode"] == "headless"
    assert browser["callstack_instrument"] is False
    for instrument in ["http", "cookie", "navigation", "js"]:
        assert browser[f"{instrument}_instrument"] is True


def test_environment_variables(crawl: Crawl) -> None:
    result = crawl(
        CRAWL_DIRECTORY="my-crawl",
        DISPLAY_MODE="xvfb",
        HTTP_INSTRUMENT="0",
        JS_INSTRUMENT="0",
        SAVE_CONTENT="script",
        PREFS='{"a.b": 1}',
    )
    assert result.returncode == 0, result.stderr
    (init,) = result.named("init")
    assert init["data_directory"].endswith("/Desktop/my-crawl")
    browser = init["browser"]
    assert browser["display_mode"] == "xvfb"
    assert browser["http_instrument"] is False
    assert browser["js_instrument"] is False
    assert browser["save_content"] == "script"
    assert browser["prefs"] == {"a.b": 1}


def test_callstack_instrument_is_rejected(crawl: Crawl) -> None:
    result = crawl(CALLSTACK_INSTRUMENT="1")
    assert result.returncode == 1
    assert "ConfigError" in result.stderr


@pytest.mark.parametrize(
    "site, url",
    [
        ("example.com", "http://example.com"),
        ("https://example.com/a,b?c=1,2", "https://example.com/a,b?c=1,2"),
        ("example.com/?to=https://a.com", "http://example.com/?to=https://a.com"),
    ],
)
def test_job_parsing(crawl: Crawl, site: str, url: str) -> None:
    result = crawl(f"7,{site}")
    assert result.returncode == 0, result.stderr
    (visit,) = result.named("visit")
    assert (visit["url"], visit["rank"]) == (url, 7)
    assert [e["job"] for e in result.named("complete")] == [f"7,{site}"]


def test_closes_after_error(crawl: Crawl) -> None:
    result = crawl("not a job")
    assert result.returncode == 1
    assert "ValueError" in result.stderr
    assert len(result.named("closed")) == 1


@pytest.mark.parametrize("moment", ["submission", "renewal"])
def test_sigterm_aborts_crawl(crawl: Crawl, moment: str) -> None:
    result = crawl(JOB, scenario=f"sigterm_during_{moment}")
    assert result.returncode == 1
    assert "SIGTERM" in result.stderr
    assert [e["relaxed"] for e in result.named("closed")] == [False]
    # The job stays in the queue for another worker
    assert result.named("complete") == []


@pytest.mark.parametrize("moment", ["close_start", "close"])
def test_sigterm_does_not_interrupt_close(crawl: Crawl, moment: str) -> None:
    result = crawl(JOB, scenario=f"sigterm_during_{moment}")
    assert result.returncode == 0, result.stderr
    assert [e["relaxed"] for e in result.named("closed")] == [True]


def test_sigterm_does_not_interrupt_close_after_error(crawl: Crawl) -> None:
    result = crawl("not a job", scenario="sigterm_during_close_start")
    assert result.returncode == 1
    assert "ValueError" in result.stderr
    assert [e["relaxed"] for e in result.named("closed")] == [False]
