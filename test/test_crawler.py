import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, NamedTuple
from unittest.mock import MagicMock

import pytest

from openwpm.browser_manager import BrowserManagerHandle
from openwpm.command_sequence import CommandSequence
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.storage.storage_controller import CONFIRM_TIMEOUT
from openwpm.types import BrowserId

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
    def run(
        *jobs: str,
        scenario: str = "none",
        storage: dict[str, str] = {"GCS_BUCKET": "bucket"},
        **env: str,
    ) -> Result:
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
                **storage,
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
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
    for instrument in ["http", "storage", "navigation", "js"]:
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


def test_callstack_instrument(crawl: Crawl) -> None:
    result = crawl(CALLSTACK_INSTRUMENT="1")
    assert result.returncode == 0, result.stderr
    (init,) = result.named("init")
    assert init["browser"]["callstack_instrument"] is True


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


@pytest.mark.parametrize("scenario, returncode", [("none", 0), ("storage_fails", 1)])
def test_no_daemon_thread_outlives_the_crawl(
    crawl: Crawl, scenario: str, returncode: int
) -> None:
    """One that writes during interpreter shutdown can abort it."""
    result = crawl(JOB, scenario=scenario)
    assert result.returncode == returncode, result.stderr
    assert [e["daemons"] for e in result.named("exit")] == [[]]


def test_closes_after_error(crawl: Crawl) -> None:
    result = crawl("not a job")
    assert result.returncode == 1
    assert "ValueError" in result.stderr
    assert len(result.named("closed")) == 1


def longest_visit() -> int:
    sequence = CommandSequence("http://example.com")
    sequence.get(timeout=60)
    commands = sum(timeout for _, timeout in sequence.get_commands_with_timeout())
    browser = BrowserManagerHandle(
        ManagerParamsInternal(),
        BrowserParamsInternal(browser_id=BrowserId(1)),
        MagicMock(),
    )
    close = 30 + 30
    launch = 6 * browser._SPAWN_TIMEOUT + close
    return (
        commands + CONFIRM_TIMEOUT + close + browser._UNSUCCESSFUL_SPAWN_LIMIT * launch
    )


def test_lease_is_renewed_during_the_longest_visit(crawl: Crawl) -> None:
    result = crawl(JOB, "2,http://example.org", scenario=f"visit_of_{longest_visit()}")
    assert result.returncode == 0, result.stderr
    assert [e["renewed"] for e in result.named("visit_end")] == [True, True]
    # Leaves time for an attempt that fails
    pause = max(e["seconds"] for e in result.named("renewal_pause"))
    assert pause <= min(e["seconds"] for e in result.named("lease")) / 2


def test_hung_crawler_gives_up_its_leases(crawl: Crawl) -> None:
    result = crawl(JOB, scenario=f"visit_of_{longest_visit() + 1900}")
    assert [e["renewed"] for e in result.named("visit_end")] == [False]
    assert result.stderr.count("Crawler hangs") == 1


def test_lease_ends_if_the_visit_is_never_reported(crawl: Crawl) -> None:
    result = crawl(JOB, scenario="callback_is_lost")
    assert result.stderr.count("Message of the queue") == 1
    assert result.returncode == 0, result.stderr
    assert [e["job"] for e in result.named("lease_expired")] == [JOB]
    assert result.stderr.count("Crawler hangs") == 1


def test_waiting_for_other_workers_is_no_hang(crawl: Crawl) -> None:
    result = crawl(scenario="other_worker_is_busy")
    assert result.returncode == 0, result.stderr
    assert "Crawler hangs" not in result.stderr


def test_renewal_goes_on_after_a_redis_error(crawl: Crawl) -> None:
    result = crawl(JOB, "2,http://example.org", scenario="renewal_fails_once")
    assert result.returncode == 0, result.stderr
    assert [e["renewed"] for e in result.named("visit_end")] == [True, True]
    assert result.stderr.count("Cannot update the queue") == 1
    # The next attempt still comes before the lease ends
    pauses = [e["seconds"] for e in result.named("renewal_pause")]
    lease = result.named("lease")[0]["seconds"]
    assert 0 < min(pauses) < lease - max(pauses) - 60


def test_saved_job_is_completed_after_redis_errors(crawl: Crawl) -> None:
    result = crawl(JOB, scenario="completion_fails_3")
    assert result.returncode == 0, result.stderr
    assert len(result.named("completion_error")) == 3
    assert [e["job"] for e in result.named("complete")] == [JOB]
    assert result.named("lease_expired") == []


def test_crawl_ends_if_a_job_can_never_be_completed(crawl: Crawl) -> None:
    result = crawl(JOB, scenario="completion_fails_1000")
    assert result.returncode == 0, result.stderr
    assert [e["job"] for e in result.named("lease_expired")] == [JOB]
    assert result.stderr.count("Crawler hangs") == 1
    # The lease is renewed before each attempt but the callback's
    names = [e["name"] for e in result.events]
    attempts = [i for i, name in enumerate(names) if name == "completion_error"]
    assert len(attempts) > 2
    renewals = names[attempts[0] : attempts[-1]].count("renewal")
    assert renewals == len(attempts) - 1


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


def test_crawl_fails_if_storage_does(crawl: Crawl) -> None:
    result = crawl(JOB, scenario="storage_fails")
    assert result.returncode == 1
    assert "StorageConnectionError" in result.stderr


def test_failing_storage_does_not_hide_an_error(crawl: Crawl) -> None:
    result = crawl("not a job", scenario="storage_fails")
    assert result.returncode == 1
    assert "StorageConnectionError" in result.stderr
    assert result.stderr.splitlines()[-1].startswith("ValueError")


def test_sigterm_does_not_interrupt_close_after_error(crawl: Crawl) -> None:
    result = crawl("not a job", scenario="sigterm_during_close_start")
    assert result.returncode == 1
    assert "ValueError" in result.stderr
    assert [e["relaxed"] for e in result.named("closed")] == [False]


@pytest.mark.parametrize(
    "storage",
    [
        {"GCS_BUCKET": "", "GCP_PROJECT": "project"},
        {"GCS_BUCKET": "", "GCP_AUTH_TOKEN": "cloud"},
        {"GCP_PROJECT": "project", "GCP_AUTH_TOKEN": ""},
    ],
)
def test_empty_gcs_variables(crawl: Crawl, storage: dict[str, str]) -> None:
    result = crawl(storage=storage)
    assert result.returncode == 0, result.stderr
    (init,) = result.named("init")
    for name, provider_vars in init["storage"]:
        assert name.startswith("Gcs")
        assert provider_vars["base_path"].startswith("openwpm-crawls/crawl-data/")
        assert provider_vars["token"] == "cloud"


def test_gcs(crawl: Crawl) -> None:
    result = crawl(storage={"GCS_BUCKET": "bucket", "GCP_PROJECT": "project"})
    assert result.returncode == 0, result.stderr
    (init,) = result.named("init")
    (structured, s_vars), (unstructured, u_vars) = init["storage"]
    assert structured == "GcsStructuredProvider"
    assert unstructured == "GcsUnstructuredProvider"
    assert s_vars["base_path"] == "bucket/crawl-data/visits/{table_name}"
    assert u_vars["base_path"] == "bucket/crawl-data/data/{filename}"
    for provider_vars in (s_vars, u_vars):
        assert provider_vars["project"] == "project"
        assert provider_vars["token"] == "cloud"


@pytest.mark.parametrize(
    "storage, bucket, endpoint",
    [
        ({"S3_BUCKET": "bucket"}, "bucket", None),
        ({"S3_ENDPOINT": "http://s3:9090"}, "openwpm-crawls", "http://s3:9090"),
        ({"S3_BUCKET": "bucket", "S3_ENDPOINT": ""}, "bucket", None),
        (
            {"S3_BUCKET": "", "S3_ENDPOINT": "http://s3:9090"},
            "openwpm-crawls",
            "http://s3:9090",
        ),
    ],
)
def test_s3(
    crawl: Crawl, storage: dict[str, str], bucket: str, endpoint: str | None
) -> None:
    result = crawl(storage=storage)
    assert result.returncode == 0, result.stderr
    (init,) = result.named("init")
    (structured, s_vars), (unstructured, u_vars) = init["storage"]
    assert structured == "S3StructuredProvider"
    assert unstructured == "S3UnstructuredProvider"
    assert s_vars["base_path"] == f"{bucket}/crawl-data/visits/{{table_name}}"
    assert u_vars["base_path"] == f"{bucket}/crawl-data/data/{{filename}}"
    for provider_vars in (s_vars, u_vars):
        assert provider_vars["kwargs"] == {"endpoint_url": endpoint}


@pytest.mark.parametrize(
    "storage, message",
    [
        ({}, "Neither GCS nor S3 is configured"),
        ({"GCS_BUCKET": "", "S3_BUCKET": ""}, "Neither GCS nor S3 is configured"),
        ({"GCS_BUCKET": "a", "S3_BUCKET": "b"}, "Both GCS and S3 are configured"),
    ],
)
def test_ambiguous_storage(crawl: Crawl, storage: dict[str, str], message: str) -> None:
    result = crawl(storage=storage)
    assert result.returncode == 1
    assert message in result.stderr
    assert result.events == []
