import gzip
import shutil
import time
import zipfile
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import plyvel
import pytest
from pyarrow.parquet import ParquetDataset
from selenium.webdriver import Firefox
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from openwpm.command_sequence import CommandSequence
from openwpm.commands.browser_commands import CloseWindowsCommand
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParams, ManagerParams, ManagerParamsInternal
from openwpm.deploy_browsers import deploy_firefox
from openwpm.deploy_browsers.configure_firefox import optimize_prefs
from openwpm.deploy_browsers.deploy_firefox import EXTENSION_PATH
from openwpm.errors import ConfigError
from openwpm.socket_interface import ClientSocket
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.local_storage import LocalArrowProvider, LocalGzipProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_providers import (
    StructuredStorageProvider,
    UnstructuredStorageProvider,
)
from openwpm.task_manager import TaskManager
from openwpm.utilities import db_utils
from openwpm.utilities.platform_utils import get_firefox_binary_path

from .test_stealth import (
    DEAD_REALM_PAGE,
    NATIVE_PARITY_PAGE,
    ExposeWindowNuking,
    _collect_results,
)
from .utilities import ServerUrls

PAGE = "/storage_changes.html"
FRAME = "/storage_changes_frame.html"
UNLOAD_PAGE = "/storage_changes_unload.html"
# OpenWPM's default, tp_cookies="always", does not partition.
PARTITIONING = {"network.cookie.cookieBehavior": 5}

# (operation, key, old_value, new_value) of writes() in PAGE
WRITES: List[Tuple[str, Optional[str], Optional[str], Optional[str]]] = [
    ("set", "prop", None, "1"),
    ("set", "bracket", None, "2"),
    ("set", "call", None, "3"),
    ("set", "call", "3", "4"),
    ("remove", "prop", "1", None),
    ("remove", "bracket", "2", None),
    ("set", "näme", None, "\U0001f600 \\ud800 \0end"),
    ("set", "constructor", None, "shadowed"),
    ("clear", None, None, None),
]
WRITTEN_KEYS = {key for _, key, _, _ in WRITES}

Row = Dict[str, Any]


def _params(
    data_dir: Path, **browser: Any
) -> Tuple[ManagerParams, List[BrowserParams]]:
    manager_params = ManagerParams(
        num_browsers=1,
        data_directory=data_dir,
        log_path=data_dir / "openwpm.log",
        testing=True,
    )
    return manager_params, [BrowserParams(display_mode="headless", **browser)]


def _web_storage_rows(data_dir: Path) -> List[Row]:
    rows = db_utils.query_db(
        data_dir / "crawl-data.sqlite",
        "SELECT * FROM storage_changes WHERE storage_type != 'cookie' "
        "ORDER BY event_ordinal",
    )
    return [dict(row) for row in rows]


class Navigate(BaseCommand):
    """Leaves the current page within the same visit."""

    def __init__(self, url: str) -> None:
        self.url = url

    def __repr__(self) -> str:
        return f"Navigate({self.url})"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        webdriver.get(self.url)
        time.sleep(1)


def _crawl(
    params: Tuple[ManagerParams, List[BrowserParams]],
    provider: StructuredStorageProvider,
    url: str,
    *commands: BaseCommand,
) -> None:
    manager = TaskManager(*params, provider, None)
    sequence = CommandSequence(url)
    sequence.get(sleep=2)
    for command in commands:
        sequence.append_command(command)
    manager.execute_command_sequence(sequence)
    manager.close()


CONFIGS: Dict[str, Dict[str, Any]] = {
    "alone": {"prefs": PARTITIONING},
    "legacy_js": {"js_instrument": True, "prefs": PARTITIONING},
    "stealth_js": {"stealth_js_instrument": True, "prefs": PARTITIONING},
    "no_fission": {"prefs": {**PARTITIONING, "fission.autostart": False}},
}


@pytest.mark.usefixtures("xpi")
class TestWebStorageCapture:
    @pytest.fixture(scope="class", params=CONFIGS)
    def crawl(
        self,
        request: pytest.FixtureRequest,
        tmp_path_factory: pytest.TempPathFactory,
        server: ServerUrls,
    ) -> Tuple[List[Row], Dict]:
        data_dir = tmp_path_factory.mktemp("storage_" + request.param)
        params = _params(data_dir, **CONFIGS[request.param])
        report = _collect_results(params, server.base + PAGE)
        assert report, "the probe page did not report"
        return _web_storage_rows(data_dir), report

    @pytest.mark.parametrize("storage_type", ["local", "session"])
    def test_every_write_form(
        self, crawl: Tuple[List[Row], Dict], server: ServerUrls, storage_type: str
    ) -> None:
        rows = [
            row
            for row in crawl[0]
            if row["storage_type"] == storage_type and row["key"] in WRITTEN_KEYS
        ]
        assert [
            (row["operation"], row["key"], row["old_value"], row["new_value"])
            for row in rows
        ] == WRITES
        for row in rows:
            assert row["visit_id"] > 0
            assert row["document_url"] == server.base + PAGE
            assert row["top_level_url"] == server.base + PAGE
            assert row["origin"] == server.base_nopath
            assert row["partition_key"] == ""
            assert row["frame_id"] == 0
            assert row["tab_id"] > 0
            assert row["window_id"] > 0

    def test_frames(self, crawl: Tuple[List[Row], Dict], server: ServerUrls) -> None:
        rows = {
            (row["storage_type"], row["key"]): row
            for row in crawl[0]
            if row["frame_id"] != 0 and row["key"] != "shared"
        }
        third_origin = f"http://127.0.0.1:{server.port}"
        third_url = f"{third_origin}/test_pages{FRAME}?third"
        first = (server.base_nopath, "")
        expected = {
            ("local", "same"): (server.base + FRAME + "?same", *first),
            ("session", "same"): (server.base + FRAME + "?same", *first),
            ("local", "third"): (third_url, third_origin, "(http,localhost)"),
            ("session", "third"): (third_url, third_origin, "(http,localhost)"),
            ("local", "srcdoc"): ("about:srcdoc", *first),
            ("local", "blank"): ("about:blank", *first),
            ("local", "removed"): ("about:blank", *first),
        }
        assert {
            key: (row["document_url"], row["origin"], row["partition_key"])
            for key, row in rows.items()
        } == expected
        assert {row["top_level_url"] for row in rows.values()} == {server.base + PAGE}
        assert len({row["tab_id"] for row in crawl[0]}) == 1

    def test_one_row_per_change(self, crawl: Tuple[List[Row], Dict]) -> None:
        shared = [row for row in crawl[0] if row["key"] == "shared"]
        assert [(r["old_value"], r["new_value"]) for r in shared] == [
            (None, "child"),
            ("child", "parent"),
        ]
        assert [r["frame_id"] == 0 for r in shared] == [False, True]
        # writes() twice, 7 frame rows, shared twice, pushed
        assert len(crawl[0]) == 2 * len(WRITES) + 7 + 2 + 1

    def test_document_url_follows_push_state(
        self, crawl: Tuple[List[Row], Dict], server: ServerUrls
    ) -> None:
        (row,) = [row for row in crawl[0] if row["key"] == "pushed"]
        assert row["document_url"] == server.base + PAGE + "?pushed"

    def test_opaque_origin_has_no_storage(self, crawl: Tuple[List[Row], Dict]) -> None:
        assert "sandboxed SecurityError" in crawl[1]["messages"]


@pytest.mark.parametrize("page", [PAGE, NATIVE_PARITY_PAGE, DEAD_REALM_PAGE])
def test_unobservable_and_off(
    tmp_path: Path, server: ServerUrls, xpi: None, page: str
) -> None:
    """The page observes the same with the instrument on and off, and off
    records nothing."""
    reports = {}
    for enabled in (True, False):
        data_dir = tmp_path / str(enabled)
        data_dir.mkdir()
        params = _params(
            data_dir,
            storage_instrument=enabled,
            prefs={"dom.disable_open_during_load": False},
        )
        setup = ExposeWindowNuking(page) if page == DEAD_REALM_PAGE else None
        reports[enabled] = _collect_results(params, server.base + page, setup)
        if page == PAGE:
            assert bool(_web_storage_rows(data_dir)) is enabled
            assert {event[0] for event in reports[enabled]["events"]} == {"storage"}
        elif not enabled:
            assert _web_storage_rows(data_dir) == []
    assert reports[True] and reports[True] == reports[False]


def test_third_party_without_partitioning(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    params = _params(tmp_path)
    assert _collect_results(params, server.base + PAGE)
    rows = [row for row in _web_storage_rows(tmp_path) if row["key"] == "third"]
    assert [(row["storage_type"], row["partition_key"]) for row in rows] == [
        ("local", ""),
        ("session", ""),
    ]


@pytest.mark.parametrize("destination", ["same_origin", "cross_site"])
def test_writes_while_leaving(
    tmp_path: Path, server: ServerUrls, xpi: None, destination: str
) -> None:
    host = "localhost" if destination == "same_origin" else "127.0.0.1"
    url = server.base + UNLOAD_PAGE
    _crawl(
        _params(tmp_path),
        SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"),
        url,
        Navigate(f"http://{host}:{server.port}/test_pages/simple_a.html"),
    )
    rows = _web_storage_rows(tmp_path)
    assert {(row["storage_type"], row["key"]) for row in rows} == {
        (storage_type, key)
        for storage_type in ("local", "session")
        for key in ("beforeunload", "pagehide", "unload")
    }
    assert len(rows) == 6
    for row in rows:
        assert row["visit_id"] > 0
        assert (row["document_url"], row["top_level_url"]) == (url, url)
        assert row["origin"] == server.base_nopath
        assert row["tab_id"] > 0


def test_parquet(tmp_path: Path, server: ServerUrls, xpi: None) -> None:
    _crawl(_params(tmp_path), LocalArrowProvider(tmp_path), server.base + PAGE)
    rows = ParquetDataset(tmp_path / "storage_changes").read().to_pylist()
    rows.sort(key=lambda row: row["event_ordinal"])
    for storage_type in ("local", "session"):
        assert [
            (row["operation"], row["key"], row["old_value"], row["new_value"])
            for row in rows
            if row["storage_type"] == storage_type and row["key"] in WRITTEN_KEYS
        ] == WRITES


LARGE = "x" * (3 * 2**20) + "é"
# (operation, key, old_value, new_value) of STORE_VALUES
VALUES: List[Tuple[str, Optional[str], Optional[str], Optional[str]]] = [
    ("set", "a", None, "1234567"),
    ("set", "a", "1234567", "12345678"),
    ("set", "a", "12345678", "123456789"),
    ("set", "b", None, "éééé"),
    ("set", "b", "éééé", "ééééé"),
    ("set", "c", None, "\\ud800ab"),
    ("set", "c", "\\ud800ab", "\\ud800abc"),
    ("set", "d", None, "123456789"),
    ("set", "d", "123456789", ""),
    ("set", "e", None, LARGE),
    ("remove", "a", "123456789", None),
    ("remove", "e", LARGE, None),
    ("clear", None, None, None),
]
STORE_VALUES = """
document.cookie = "long=" + "c".repeat(1000);
for (const storage of [localStorage, sessionStorage]) {
  storage.a = "1234567";
  storage.a = "12345678";
  storage.a = "123456789";
  storage.b = "éééé";
  storage.b = "ééééé";
  storage.c = "\\ud800ab";
  storage.c = "\\ud800abc";
  storage.d = "123456789";
  storage.d = "";
  storage.e = "x".repeat(3 * 2 ** 20) + "é";
  storage.removeItem("a");
  storage.removeItem("e");
  storage.clear();
}
"""


class RunScript(BaseCommand):
    def __init__(self, script: str) -> None:
        self.script = script

    def __repr__(self) -> str:
        return "RunScript"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        webdriver.execute_script(self.script)


class FinalizeAtOnce(CommandSequence):
    def get_commands_with_timeout(self) -> List[Tuple[BaseCommand, int]]:
        commands = super().get_commands_with_timeout()
        return [*commands[:-3], (CloseWindowsCommand(sleep=0), 10), commands[-1]]


class CountingGzipProvider(LocalGzipProvider):
    """Logs the name of each blob it receives."""

    async def store_blob(
        self, filename: str, blob: bytes, overwrite: bool = False
    ) -> None:
        with (self.storage_path / "received").open("a") as f:
            f.write(filename + "\n")
        await super().store_blob(filename, blob, overwrite)


MAX_LENGTH = 65536
CUT_VALUES: List[Tuple[str, str, Optional[int]]] = [
    # (JavaScript expression, recorded text, recorded full length)
    ("'x'.repeat(65536)", "x" * MAX_LENGTH, None),
    ("'x'.repeat(65537)", "x" * MAX_LENGTH, MAX_LENGTH + 1),
    ("'é'.repeat(100000)", "é" * MAX_LENGTH, 100000),
    ("'x'.repeat(65535) + '\U0001f600'", "x" * (MAX_LENGTH - 1), MAX_LENGTH + 1),
    ("'x'.repeat(65534) + '\U0001f600'", "x" * 65534 + "\U0001f600", None),
    ("'\\ufeff' + 'x'.repeat(2000)", "\ufeff" + "x" * 2000, None),
    ("'\\ud800' + 'x'.repeat(70000)", "\\ud800" + "x" * 65535, 70001),
]


def test_long_keys_and_values_are_cut(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    script = "localStorage['k'.repeat(70000)] = '';" + "".join(
        f"localStorage.v = {expression};" for expression, _, _ in CUT_VALUES
    )
    _crawl(
        _params(tmp_path),
        SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"),
        server.base + "/simple_a.html",
        RunScript(script),
        Navigate(server.base + "/simple_b.html"),
    )
    key, *rows = _web_storage_rows(tmp_path)
    assert (key["key"], key["key_full_length"]) == ("k" * MAX_LENGTH, 70000)
    assert key["new_value"] == "" and key["new_value_full_length"] is None
    recorded = [(None, None)] + [(text, length) for _, text, length in CUT_VALUES]
    assert [
        (
            row["key"],
            row["key_full_length"],
            (row["old_value"], row["old_value_full_length"]),
            (row["new_value"], row["new_value_full_length"]),
        )
        for row in rows
    ] == [("v", None, old, new) for old, new in zip(recorded, recorded[1:])]


class MoveTabToNewWindow(BaseCommand):
    def __repr__(self) -> str:
        return "MoveTabToNewWindow"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        with webdriver.context(webdriver.CONTEXT_CHROME):
            # The only tab of a window cannot leave it.
            webdriver.execute_script(
                "const tab = gBrowser.selectedTab;"
                "gBrowser.addTrustedTab('about:blank');"
                "gBrowser.replaceTabWithWindow(tab);"
            )
        time.sleep(5)


def test_window_id_follows_moved_tab(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    _crawl(
        _params(tmp_path),
        SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"),
        server.base + "/simple_a.html",
        RunScript(
            "localStorage.before = 1;"
            "setTimeout(() => { localStorage.after = 1; }, 3000);"
        ),
        MoveTabToNewWindow(),
    )
    before, after = _web_storage_rows(tmp_path)
    assert (before["key"], after["key"]) == ("before", "after")
    assert after["tab_id"] == before["tab_id"] > 0
    assert after["window_id"] > 0
    assert after["window_id"] != before["window_id"]


def test_pdf_viewer_is_not_recorded(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    _crawl(
        _params(tmp_path),
        SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"),
        server.base + "/storage_changes.pdf",
        Navigate(server.base + "/simple_a.html"),
        RunScript("localStorage.after = 1"),
        Navigate(server.base + "/simple_b.html"),
    )
    assert [row["key"] for row in _web_storage_rows(tmp_path)] == ["after"]


COUNT_CHANGES = """
window.storageChanges = [];
Services.ppmm.addMessageListener("openwpm-storage-change", ({ data }) => {
  window.storageChanges.push(data.newValue.data);
});
"""
SET_ADDON_STATE = """
const [state, done] = arguments;
const { AddonManager } = ChromeUtils.importESModule(
  "resource://gre/modules/AddonManager.sys.mjs"
);
AddonManager.getAddonByID("openwpm@mozilla.org")
  .then((addon) => addon[state]())
  .then(() => done(null), (error) => done(String(error)));
"""


def test_extension_restart(server: ServerUrls, xpi: None) -> None:
    """Each change is reported once after a restart, and not at all before it."""
    options = Options()
    options.binary_location = get_firefox_binary_path()
    options.add_argument("-headless")
    optimize_prefs(options)
    options.set_preference("security.allow_unsafe_subscript_loads", True)
    service = Service(
        executable_path=shutil.which("geckodriver"),
        service_args=["--allow-system-access"],
    )
    driver = Firefox(options=options, service=service)

    def changes(value: str) -> List[str]:
        driver.get(server.base + "/simple_a.html")
        driver.execute_script("localStorage.key = arguments[0]", value)
        time.sleep(1)
        with driver.context(driver.CONTEXT_CHROME):
            return driver.execute_script("return window.storageChanges.splice(0)")

    def wait_until_recording(value: str) -> None:
        for i in range(30):
            if changes(f"{value} {i}"):
                return
        pytest.fail("the extension does not record")

    def set_addon_state(state: str) -> None:
        with driver.context(driver.CONTEXT_CHROME):
            assert driver.execute_async_script(SET_ADDON_STATE, state) is None

    try:
        with driver.context(driver.CONTEXT_CHROME):
            driver.execute_script(COUNT_CHANGES)
        driver.install_addon(str(EXTENSION_PATH), temporary=True)
        wait_until_recording("installed")
        assert changes("first run") == ["first run"]
        set_addon_state("disable")
        assert changes("disabled") == []
        set_addon_state("enable")
        wait_until_recording("enabled")
        assert changes("second run") == ["second run"]
        set_addon_state("reload")
        wait_until_recording("reloaded")
        assert changes("third run") == ["third run"]
    finally:
        driver.quit()


def _split(value: Optional[str], limit: int) -> Tuple[Optional[str], Optional[str]]:
    """The expected (value, hash) columns."""
    if value is None or len(value.encode()) <= limit:
        return value, None
    return None, sha256(value.encode()).hexdigest()


@pytest.mark.parametrize("limit", [8, 0])
@pytest.mark.parametrize("backend", ["sqlite_leveldb", "arrow_gzip"])
def test_large_values_in_unstructured_storage(
    tmp_path: Path, server: ServerUrls, xpi: None, backend: str, limit: int
) -> None:
    structured: StructuredStorageProvider
    unstructured: UnstructuredStorageProvider
    if backend == "sqlite_leveldb":
        structured = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
        unstructured = LevelDbProvider(tmp_path / "content.ldb")
    else:
        structured = LocalArrowProvider(tmp_path)
        unstructured = CountingGzipProvider(tmp_path)
    params = _params(tmp_path, storage_value_inline_limit=limit)
    manager = TaskManager(*params, structured, unstructured)
    sequence = FinalizeAtOnce(server.base + "/simple_a.html")
    sequence.get(sleep=2)
    sequence.append_command(RunScript(STORE_VALUES))
    manager.execute_command_sequence(sequence)
    manager.close()

    rows: List[Row]
    if backend == "sqlite_leveldb":
        rows = [
            dict(row)
            for row in db_utils.query_db(
                tmp_path / "crawl-data.sqlite", "SELECT * FROM storage_changes"
            )
        ]
        content: List[Any] = list(db_utils.get_content(tmp_path / "content.ldb"))
        blobs = {name.decode(): blob for name, blob in content}
    else:
        rows = ParquetDataset(tmp_path / "storage_changes").read().to_pylist()
        blobs = {
            path.stem: gzip.decompress(path.read_bytes())
            for path in tmp_path.glob("*.zip")
        }
    rows.sort(key=lambda row: row["event_ordinal"])

    for storage_type in ("local", "session"):
        assert [
            (
                row["operation"],
                row["key"],
                (row["old_value"], row["old_value_hash"]),
                (row["new_value"], row["new_value_hash"]),
                row["old_value_full_length"],
                row["new_value_full_length"],
            )
            for row in rows
            if row["storage_type"] == storage_type
        ] == [
            (operation, key, _split(old, limit), _split(new, limit), None, None)
            for operation, key, old, new in VALUES
        ]
    stored = {
        value.encode()
        for change in VALUES
        for value in change[2:]
        if value is not None and len(value.encode()) > limit
    }
    assert blobs == {sha256(value).hexdigest(): value for value in stored}
    if backend == "arrow_gzip":
        received = (tmp_path / "received").read_text().split()
        assert sorted(received) == sorted(blobs)

    cookies = [row for row in rows if row["storage_type"] == "cookie"]
    assert "c" * 1000 in {row["new_value"] for row in cookies}
    for row in cookies:
        assert row["old_value_hash"] is None and row["new_value_hash"] is None


def test_leveldb_lookup_by_recorded_hash(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    long = "long " * 1000
    scripts = {
        "ascii": f"'{long}'",
        "unicode": f"'{long}é \U0001f600'",
        "surrogate": f"'{long}\\ud800'",
        "repeated": f"'{long}'",
        "short": "'short'",
    }
    texts = {
        "ascii": long,
        "unicode": long + "é \U0001f600",
        "surrogate": long + "\\ud800",
        "repeated": long,
    }
    params = _params(tmp_path, storage_value_inline_limit=100)
    manager = TaskManager(
        *params,
        SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"),
        LevelDbProvider(tmp_path / "content.ldb"),
    )
    sequence = CommandSequence(server.base + "/simple_a.html")
    sequence.get(sleep=2)
    sequence.append_command(
        RunScript("".join(f"localStorage.{k} = {v};" for k, v in scripts.items()))
    )
    manager.execute_command_sequence(sequence)
    manager.close()

    rows = {row["key"]: row for row in _web_storage_rows(tmp_path)}
    assert rows.keys() == scripts.keys()
    assert rows["short"]["new_value"] == "short"
    assert rows["short"]["new_value_hash"] is None
    db = plyvel.DB(str(tmp_path / "content.ldb"), create_if_missing=False)
    try:
        for key, text in texts.items():
            assert rows[key]["new_value"] is None
            assert db.get(rows[key]["new_value_hash"].encode()).decode() == text
        assert rows["repeated"]["new_value_hash"] == rows["ascii"]["new_value_hash"]
        assert len(list(db.iterator())) == 3
    finally:
        db.close()


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "name, value", [("storage_value_inline_limit", 0), ("save_content", "script")]
)
def test_setting_requires_unstructured_storage(
    tmp_path: Path, name: str, value: Any
) -> None:
    params = _params(tmp_path, http_instrument=True, **{name: value})
    provider = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
    with pytest.raises(ConfigError, match=f"{name} requires an unstructured storage"):
        TaskManager(*params, provider, None)


@pytest.mark.pyonly
@pytest.mark.parametrize("storage_instrument", [True, False])
def test_outdated_extension_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage_instrument: bool
) -> None:
    xpi_path = tmp_path / "openwpm.xpi"
    with zipfile.ZipFile(xpi_path, "w") as archive:
        archive.writestr("manifest.json", '{"experiment_apis": {"sockets": {}}}')
    monkeypatch.setattr(deploy_firefox, "EXTENSION_PATH", xpi_path)
    params = _params(tmp_path, storage_instrument=storage_instrument)
    provider = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
    with pytest.raises(ConfigError, match="build-extension.sh"):
        TaskManager(*params, provider, None)


@pytest.mark.pyonly
@pytest.mark.parametrize("callstack_instrument", [True, False])
def test_extension_without_working_callstacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, callstack_instrument: bool
) -> None:
    xpi_path = tmp_path / "openwpm.xpi"
    with zipfile.ZipFile(xpi_path, "w") as archive:
        archive.writestr(
            "manifest.json", '{"experiment_apis": {"storageInstrument": {}}}'
        )
        archive.writestr("privileged/stackDump/OpenWPMStackDumpChild.jsm", "")
    monkeypatch.setattr(deploy_firefox, "EXTENSION_PATH", xpi_path)
    with pytest.raises(ConfigError) if callstack_instrument else nullcontext():
        deploy_firefox.check_extension(callstack_instrument)
