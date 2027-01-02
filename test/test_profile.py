import contextlib
import errno
import logging
import os
import shutil
import socket
import stat
import subprocess
import tarfile
import time
from pathlib import Path
from threading import Thread
from typing import Any
from unittest.mock import MagicMock

import psutil
import pytest
from selenium.webdriver.remote.command import Command
from selenium.webdriver.support.expected_conditions import number_of_windows_to_be
from selenium.webdriver.support.wait import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands.profile_commands import (
    DumpProfileCommand,
    copy_profile,
    dump_profile,
    load_profile,
)
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal
from openwpm.errors import CommandExecutionError, ProfileLoadError
from openwpm.types import BrowserId
from openwpm.utilities import db_utils

from . import openwpmtest

# TODO update these tests to make use of blocking commands


def test_saving(default_params, task_manager_creator, server):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].profile_archive_dir = (
        manager_params.data_directory / "browser_profile"
    )
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base)
    manager.close()
    tar_path = browser_params[0].profile_archive_dir / "profile.tar.gz"
    assert tar_path.is_file()
    # Test that the archived profile contains some basic items
    profile_items = [
        "cookies.sqlite",
        "places.sqlite",
        "storage.sqlite",
        "prefs.js",
        "bookmarkbackups",
        "cache2",
        "storage",
    ]
    with tarfile.open(tar_path, "r:gz") as tar:
        archive_items = tar.getnames()
    for item in profile_items:
        assert item in archive_items


def test_save_incomplete_profile_error(default_params, task_manager_creator, server):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].profile_archive_dir = (
        manager_params.data_directory / "browser_profile"
    )
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base)
    (manager.browsers[0].current_profile_path / "cookies.sqlite").unlink()
    with pytest.raises(RuntimeError) as error:
        manager.close()
    assert str(error.value) == "Profile dump not successful"


def test_crash_profile(default_params, task_manager_creator, server):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    manager_params.failure_limit = 2
    browser_params[0].profile_archive_dir = (
        manager_params.data_directory / "browser_profile"
    )
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    try:
        manager.get(server.base)  # So we have a profile
        manager.get("example.com")  # Selenium requires scheme prefix
        manager.get("example.com")  # Selenium requires scheme prefix
        manager.get("example.com")  # Selenium requires scheme prefix
        manager.get("example.com")  # Requires two commands to shut down
    except CommandExecutionError:
        pass
    assert (browser_params[0].profile_archive_dir / "profile.tar.gz").is_file()


def test_profile_error(default_params, task_manager_creator):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].seed_tar = Path("/tmp/NOTREAL")
    with pytest.raises(ProfileLoadError):
        task_manager_creator((manager_params, browser_params[:1]))


def test_profile_saved_when_launch_crashes(
    monkeypatch, default_params, task_manager_creator, server
):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].profile_archive_dir = (
        manager_params.data_directory / "browser_profile"
    )
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base)

    # This will cause browser restarts to fail
    monkeypatch.setenv("FIREFOX_BINARY", "/tmp/NOTREAL")
    manager.browsers[0]._SPAWN_TIMEOUT = 2  # Have timeout occur quickly
    manager.browsers[0]._UNSUCCESSFUL_SPAWN_LIMIT = 2  # Quick timeout
    manager.get("example.com")  # Cause a selenium crash to force browser to restart

    try:
        manager.get(server.base)
    except CommandExecutionError:
        pass
    manager.close()
    assert (browser_params[0].profile_archive_dir / "profile.tar.gz").is_file()


def test_seed_persistence(default_params, task_manager_creator, server):
    manager_params, browser_params = default_params
    p = Path("profile.tar.gz")
    for browser_param in browser_params:
        browser_param.seed_tar = p
    manager, db = task_manager_creator(default_params)
    with manager:
        command_sequences = []
        for _ in range(openwpmtest.NUM_BROWSERS):
            cs = CommandSequence(url=server.base)
            cs.get()
            cs.append_command(AssertConfigSetCommand("test_pref", True))
            cs.append_command(AssertSeedExtensionRunsCommand(server.base))
            command_sequences.append(cs)

        for cs in command_sequences:
            manager.execute_command_sequence(cs)
    query_result = db_utils.query_db(
        db,
        "SELECT * FROM crawl_history;",
    )
    assert len(query_result) > 0
    for row in query_result:
        assert row["command_status"] == "ok", f"Command {tuple(row)} was not ok"


class AssertConfigSetCommand(BaseCommand):
    def __init__(self, pref_name: str, expected_value: Any) -> None:
        self.pref_name = pref_name
        self.expected_value = expected_value
        self.logger = logging.getLogger("openwpm")

    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        # Read the preference from the chrome context. Navigating to
        # about:config and running execute_script there is no longer supported
        # (Firefox 151 rejects ExecuteScript in parent process browsing
        # contexts), so we switch into the privileged chrome context instead.
        # This requires privileged parent-process access, which deploy_firefox
        # enables via geckodriver's --allow-system-access flag.
        with webdriver.context(webdriver.CONTEXT_CHROME):
            result = webdriver.execute_script(f"""
                    var prefs = Components
                                .classes["@mozilla.org/preferences-service;1"]
                                .getService(Components.interfaces.nsIPrefBranch);
                    try {{
                        return prefs.getBoolPref("{self.pref_name}")
                    }} catch (e) {{
                        return false;
                    }}
                """)
        self.logger.error(f"Got result: {result}")
        assert result == self.expected_value


class AssertSeedExtensionRunsCommand(BaseCommand):
    """The extension of the seed profile (test/seed_extension) marks every page
    on localhost, if its background script answers"""

    def __init__(self, base_url: str) -> None:
        # Not base_url itself, whose history test_profile_recovery checks
        self.url = f"{base_url}/simple_b.html"

    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        webdriver.get(self.url)
        WebDriverWait(webdriver, 10).until(
            lambda driver: driver.execute_script(
                "return document.documentElement.dataset.seedExtension"
            )
            == "background running",
            "The extension of the seed profile does not run",
        )


def test_dump_profile_command(default_params, task_manager_creator, server):
    """Crawls that save the profile after every visit keep all their visits"""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    manager_params.failure_limit = 0
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    results: list[bool] = []
    tar_paths = [manager_params.data_directory / f"{i}.tar.gz" for i in range(2)]
    for tar_path in tar_paths:
        cs = CommandSequence(server.base, blocking=True, callback=results.append)
        cs.get()
        cs.dump_profile(tar_path, True)
        manager.execute_command_sequence(cs)
        assert tar_path.is_file()
    manager.close()
    assert results == [True, True]
    assert db_utils.query_db(db, "SELECT * FROM incomplete_visits") == []
    rows = db_utils.query_db(db, "SELECT DISTINCT command_status FROM crawl_history")
    assert [tuple(row) for row in rows] == [("ok",)]


class WriteProfileCommand(BaseCommand):
    """Leaves data in the profile that Firefox does not write to disk at once"""

    def __init__(self, open_popups: bool) -> None:
        self.open_popups = open_popups

    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        with webdriver.context(webdriver.CONTEXT_CHROME):
            webdriver.execute_script("""
                Services.prefs.setStringPref("openwpm.test", "late");
                Services.prefs.setBoolPref("dom.disable_open_during_load", false);
                """)
        if self.open_popups:
            webdriver.execute_script("""
                window.open("/simple_c.html", "", "width=300");
                const popup = window.open("/simple_d.html", "", "width=300");
                addEventListener("pagehide", () => popup.close());
                """)
            WebDriverWait(webdriver, 10).until(number_of_windows_to_be(3))
        webdriver.execute_script("""
            localStorage.setItem("late", "yes");
            document.cookie = "late=yes; max-age=86400";
            """)


class AssertProfileCommand(BaseCommand):
    def __init__(self, visited_url: str) -> None:
        self.visited_url = visited_url

    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        found = webdriver.execute_script("""return {
            localStorage: localStorage.getItem("late"),
            cookie: document.cookie.includes("late=yes"),
        }""")
        with webdriver.context(webdriver.CONTEXT_CHROME):
            found["pref"] = webdriver.execute_script(
                "return Services.prefs.getStringPref('openwpm.test', '')"
            )
            found["history"] = webdriver.execute_async_script(
                """
                const [url, done] = arguments;
                const { PlacesUtils } = ChromeUtils.importESModule(
                  "resource://gre/modules/PlacesUtils.sys.mjs"
                );
                PlacesUtils.history.hasVisits(url).then(done);
                """,
                self.visited_url,
            )
        expected = {
            "localStorage": "yes",
            "cookie": True,
            "pref": "late",
            "history": True,
        }
        assert found == expected, found


@pytest.mark.parametrize("saved_by", ["command", "command_popups", "shutdown"])
def test_saved_profile_is_complete(
    default_params, task_manager_creator, server, saved_by
):
    """What a page stored right before the dump is there in the next browser"""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    archive_dir = manager_params.data_directory / "browser_profile"
    tar_path = archive_dir / "profile.tar.gz"
    visited_url = f"{server.base}/simple_a.html"

    cs = CommandSequence(visited_url)
    cs.get()
    cs.append_command(WriteProfileCommand(saved_by == "command_popups"))
    if saved_by == "shutdown":
        browser_params[0].seed_tar = Path("profile.tar.gz")
        browser_params[0].profile_archive_dir = archive_dir
    else:
        cs.dump_profile(tar_path, True)
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    manager.execute_command_sequence(cs)
    manager.close()

    with tarfile.open(tar_path) as tar:
        sizes = {item.name: item.size for item in tar}
    # Not empty while Firefox is running
    assert sizes["places.sqlite-wal"] == 0

    browser_params[0].profile_archive_dir = None
    browser_params[0].seed_tar = tar_path
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    cs = CommandSequence(f"{server.base}/simple_b.html")
    cs.get()
    cs.append_command(AssertProfileCommand(visited_url))
    manager.execute_command_sequence(cs)
    manager.close()
    rows = db_utils.query_db(
        db,
        "SELECT command_status, error FROM crawl_history"
        " WHERE command = 'AssertProfileCommand'",
    )
    assert [tuple(row) for row in rows] == [("ok", None)]


@pytest.mark.pyonly
@pytest.mark.parametrize("wal,saved", [(b"", True), (b"unwritten", False)])
def test_dump_requires_closed_databases(tmp_path, wal, saved):
    """geckodriver kills a Firefox that takes too long to exit, and reports success"""
    profile_path = tmp_path / "profile"
    profile_path.mkdir()
    for name in ("cookies", "places", "storage"):
        (profile_path / f"{name}.sqlite").touch()
    (profile_path / "places.sqlite-wal").write_bytes(wal)
    tar_path = tmp_path / "profile.tar.gz"
    browser_params = BrowserParamsInternal(browser_id=BrowserId(1))
    browser_params.profile_path = profile_path

    with subprocess.Popen(["sleep", "60"]) as firefox:

        def kill(command):
            assert command == Command.QUIT
            firefox.kill()
            firefox.wait()

        webdriver = MagicMock()
        webdriver.capabilities = {"moz:processID": firefox.pid}
        webdriver.execute = kill
        expectation = (
            contextlib.nullcontext()
            if saved
            else pytest.raises(RuntimeError, match=f"not saved to {tar_path}")
        )
        with expectation:
            DumpProfileCommand(tar_path, True).execute(
                webdriver, browser_params, MagicMock(), MagicMock()
            )
    assert tar_path.exists() == saved


@pytest.mark.pyonly
@pytest.mark.parametrize("older", [None, b"older archive"])
@pytest.mark.parametrize("failure", ["missing_file", "disk_full"])
def test_failed_dump_leaves_no_archive(monkeypatch, tmp_path, failure, older):
    """An incomplete archive must not be mistaken for a good one"""
    profile_path = tmp_path / "profile"
    profile_path.mkdir()
    for name in ("cookies", "places"):
        (profile_path / f"{name}.sqlite").touch()
    if failure == "disk_full":
        (profile_path / "storage.sqlite").touch()
        add = tarfile.TarFile.add

        def add_and_fail(self, name, *args, **kwargs):
            add(self, name, *args, **kwargs)
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(tarfile.TarFile, "add", add_and_fail)

    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    tar_path = archive_dir / "profile.tar.gz"
    if older:
        tar_path.write_bytes(older)
    with pytest.raises((RuntimeError, OSError)):
        dump_profile(
            profile_path, tar_path, True, BrowserParamsInternal(browser_id=BrowserId(1))
        )
    assert list(archive_dir.iterdir()) == ([tar_path] if older else [])
    if older:
        assert tar_path.read_bytes() == older


def test_archive_of_killed_firefox_is_reported(
    default_params, task_manager_creator, server
):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    archive_dir = manager_params.data_directory / "browser_profile"
    browser_params[0].profile_archive_dir = archive_dir
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base)
    manager.browsers[0].command_thread.join()
    geckodriver = psutil.Process(manager.browsers[0].geckodriver_pid)
    for process in geckodriver.children():
        process.kill()
    manager.close()
    assert (archive_dir / "profile.tar.gz").is_file()
    log = manager_params.log_path.read_text()
    assert "Firefox did not shut down cleanly" in log


def test_load_tar_file(tmp_path):
    """Test that load_profile does not delete or modify the tar file."""
    tar_path = Path("profile.tar.gz")
    profile_path = tmp_path / "browser_profile"
    browser_params = BrowserParamsInternal(browser_id=BrowserId(1))
    modified_time_before_load = tar_path.stat().st_mtime
    load_profile(profile_path, browser_params, tar_path)
    assert modified_time_before_load == tar_path.stat().st_mtime


def test_crash_during_init(default_params, task_manager_creator):
    """Test that no profile is saved when Task Manager initialization crashes."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].profile_archive_dir = (
        manager_params.data_directory / "browser_profile"
    )
    # This will cause the browser launch to fail
    browser_params[0].seed_tar = Path("/tmp/NOTREAL")
    with pytest.raises(ProfileLoadError):
        manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    tar_path = browser_params[0].profile_archive_dir / "profile.tar.gz"
    assert not tar_path.is_file()


@pytest.mark.parametrize(
    "stateful,seed_tar",
    [(True, None), (True, Path("profile.tar.gz")), (False, Path("profile.tar.gz"))],
    ids=[
        "stateful-without_seed_tar",
        "stateful-with_seed_tar",
        "stateless-with_seed_tar",
    ],
)
@pytest.mark.parametrize(
    "testcase",
    ["on_normal_operation", "on_crash", "on_crash_during_launch", "on_timeout"],
)
# Use -k to run this test for a specific set of parameters. For example:
# pytest -vv test_profile.py::test_profile_recovery -k on_crash-stateful-with_seed_tar
def test_profile_recovery(
    monkeypatch,
    default_params,
    task_manager_creator,
    server,
    testcase,
    stateful,
    seed_tar,
):
    """Test browser profile recovery in various scenarios."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].seed_tar = seed_tar
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base, reset=not stateful)

    if testcase == "normal_operation":
        pass
    elif testcase == "on_crash":
        # Cause a selenium crash to force browser to restart
        manager.get("example.com", reset=not stateful)
    elif testcase == "on_crash_during_launch":
        # Cause a selenium crash to force browser to restart
        manager.get("example.com", reset=not stateful)
        # This will cause browser restarts to fail
        monkeypatch.setenv("FIREFOX_BINARY", "/tmp/NOTREAL")

        # Let the launch succeed after some failed launch attempts
        def undo_monkeypatch():
            time.sleep(5)  # This should be smaller than _SPAWN_TIMEOUT
            monkeypatch.undo()

        Thread(target=undo_monkeypatch).start()
    elif testcase == "on_timeout":
        # Set a very low timeout to cause a restart
        manager.get("about:config", reset=not stateful, timeout=0.1)

    cs = CommandSequence("about:config", reset=not stateful)
    expected_value = True if seed_tar else False
    cs.append_command(AssertConfigSetCommand("test_pref", expected_value))
    if seed_tar:
        cs.append_command(AssertSeedExtensionRunsCommand(server.base))
    tar_directory = manager_params.data_directory / "browser_profile"
    tar_path = tar_directory / "profile.tar.gz"
    cs.dump_profile(tar_path, True)
    manager.execute_command_sequence(cs)
    manager.close()

    # Check that a consistent profile is used for stateful crawls but
    # not for stateless crawls
    with tarfile.open(tar_path) as tar:
        tar.extractall(tar_directory)
    ff_db = tar_directory / "places.sqlite"
    rows = db_utils.query_db(ff_db, "SELECT url FROM moz_places")
    places = [url for (url,) in rows]
    if stateful:
        assert server.base in places
    else:
        assert server.base not in places

    # Check if seed_tar was loaded on restart
    rows = db_utils.query_db(
        db,
        "SELECT command, command_status FROM crawl_history"
        " WHERE command LIKE 'Assert%'",
    )
    assert len(rows) == (2 if seed_tar else 1)
    assert all(row["command_status"] == "ok" for row in rows), [tuple(r) for r in rows]


def test_copy_profile_keeps_files_as_they_are(tmp_path):
    source, destination = tmp_path / "old", tmp_path / "new"
    (source / "cache2").mkdir(parents=True)
    (source / "cache2" / "entry").write_bytes(b"cached")
    (source / "lock").symlink_to("127.0.0.1:+1")
    os.utime(source / "cache2" / "entry", ns=(1, 1_234_567_890_123_456_789))
    os.utime(source / "cache2", ns=(1, 1_000_000_000_000_000_001))
    (source / "cache2").chmod(0o700)
    with socket.socket(socket.AF_UNIX) as sock, contextlib.chdir(source):
        sock.bind("socket")  # A full path may be too long for a socket
    os.mkfifo(source / "pipe")
    destination.mkdir()

    copy_profile(source, destination, 1)

    assert sorted(p.name for p in destination.iterdir()) == ["cache2", "lock"]
    assert os.readlink(destination / "lock") == "127.0.0.1:+1"
    assert (destination / "cache2" / "entry").read_bytes() == b"cached"
    for name in ("cache2", "cache2/entry"):
        before, after = (source / name).stat(), (destination / name).stat()
        assert after.st_mtime_ns == before.st_mtime_ns
        assert stat.S_IMODE(after.st_mode) == stat.S_IMODE(before.st_mode)


def test_copy_profile_falls_back_if_reflink_fails(monkeypatch, tmp_path):
    source, destination = tmp_path / "old", tmp_path / "new"
    source.mkdir()
    (source / "entry").write_bytes(b"cached")
    os.utime(source / "entry", ns=(1, 1_000_000_000_000_000_001))
    reflink = MagicMock(side_effect=OSError(errno.EAGAIN, "Try again"))
    monkeypatch.setattr(Path, "copy", reflink)

    copy_profile(source, destination, 1)

    reflink.assert_called_once()
    assert (destination / "entry").read_bytes() == b"cached"
    assert (destination / "entry").stat().st_mtime_ns == 1_000_000_000_000_000_001


def test_failed_copy_profile_leaves_nothing(monkeypatch, caplog, tmp_path):
    source, destination = tmp_path / "old", tmp_path / "new"
    source.mkdir()
    for i in range(4):
        (source / str(i)).write_bytes(b"cached")
    destination.mkdir()
    copied: list[bytes] = []
    copy2 = shutil.copy2

    def copy_until_full(src, dst, **kwargs):  # Path.copy takes preserve_metadata
        if len(copied) == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        copy2(src, dst)
        copied.append(Path(dst).read_bytes())

    monkeypatch.setattr(Path, "copy", copy_until_full)
    monkeypatch.setattr(shutil, "copy2", copy_until_full)

    with pytest.raises(ProfileLoadError) as error:
        copy_profile(source, destination, 1)

    assert copied == [b"cached"] * 2
    assert f"[Errno {errno.ENOSPC}]" in str(error.value.__context__)
    assert "No space left on device" in caplog.text
    assert not destination.exists()
    assert len(list(source.iterdir())) == 4
