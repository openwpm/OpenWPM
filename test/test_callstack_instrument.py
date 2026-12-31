import socket
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlencode

import pytest
from selenium.webdriver import Firefox
from selenium.webdriver.support.expected_conditions import title_is
from selenium.webdriver.support.ui import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParams, ManagerParamsInternal
from openwpm.socket_interface import ClientSocket
from openwpm.utilities import db_utils

from .conftest import FullConfig, TaskManagerCreator
from .utilities import ServerUrls

# Mirror MAX_FRAMES, MAX_STACK_LENGTH and FITTING in stackDump/api.js.
MAX_FRAMES = 64
MAX_STACK_LENGTH = 131072
MAX_LENGTH = 4096


def _crawl_callstacks(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    *page_urls: str,
    sleep: int = 10,
) -> dict[str, list[str]]:
    """Visit page_urls in one browser and return every captured call stack
    keyed by request URL."""
    manager_params, browser_params = default_params
    for browser_param in browser_params:
        browser_param.http_instrument = True
        browser_param.callstack_instrument = True

    manager, db = task_manager_creator((manager_params, browser_params))
    for page_url in page_urls:
        manager.get(page_url, index=0, sleep=sleep)
    manager.close()
    return _callstacks_by_url(db)


def _callstacks_by_url(db: Path) -> dict[str, list[str]]:
    orphans = db_utils.query_db(
        db,
        "SELECT c.request_id, c.call_stack FROM callstacks c"
        "   LEFT JOIN http_requests hr"
        "   ON c.request_id=hr.request_id"
        "      AND c.visit_id= hr.visit_id"
        "      AND c.browser_id = hr.browser_id"
        "   WHERE hr.request_id IS NULL;",
    )
    assert [tuple(row) for row in orphans] == []
    rows = db_utils.query_db(
        db,
        "SELECT hr.url, c.call_stack"
        "   FROM callstacks c"
        "   JOIN http_requests hr"
        "   ON c.request_id=hr.request_id"
        "      AND c.visit_id= hr.visit_id"
        "      AND c.browser_id = hr.browser_id;",
    )
    stacks: dict[str, list[str]] = {}
    for row in rows:
        print(row["url"], repr(row["call_stack"]))
        stacks.setdefault(row["url"], []).append(row["call_stack"])
    for url, url_stacks in stacks.items():
        for stack in url_stacks:
            # Firefox's own code (e.g. the favicon loader) must not be attributed.
            assert "resource://" not in stack and "chrome://" not in stack, url
    return stacks


WRAP_SEND = [
    {
        "object": "XMLHttpRequest",
        "instrumentedName": "XMLHttpRequest",
        "depth": 0,
        "logSettings": {
            "propertiesToInstrument": ["send"],
            "nonExistingPropertiesToInstrument": [],
            "excludedProperties": [],
            "overwrittenProperties": [],
            "logCallStack": False,
            "logFunctionsAsStrings": False,
            "logFunctionGets": False,
        },
    }
]


@pytest.mark.parametrize("stealth", [False, True])
def test_http_stacktrace(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    stealth: bool,
) -> None:
    """<script>, fetch and XHR issued from an onload handler.

    All three open their channel on the JS stack. A wrapper of the stealth
    instrument adds no frame to it.
    """
    for browser_param in default_params[1]:
        browser_param.stealth_js_instrument = stealth
        browser_param.stealth_js_instrument_settings = WRAP_SEND if stealth else None
    page_url = server.base + "/http_stacktrace.html"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url)

    assert stacks[server.base + "/shared/inject_pixel.js"] == [
        f"inject_js@{page_url}:11:28;null\n"
        f"inject_all@{page_url}:22:7;null\n"
        f"onload@{page_url}:1:1;null"
    ]
    assert stacks[server.base + "/shared/test_script.js"] == [
        f"inject_fetch@{page_url}:14:12;null\n"
        f"inject_all@{page_url}:23:7;null\n"
        f"onload@{page_url}:1:1;null"
    ]
    assert stacks[server.base + "/shared/test_image_2.png"] == [
        f"inject_xhr@{page_url}:19:11;null\n"
        f"inject_all@{page_url}:24:7;null\n"
        f"onload@{page_url}:1:1;null"
    ]
    calls = db_utils.query_db(
        default_params[0].data_directory / "crawl-data.sqlite",
        "SELECT 1 FROM javascript WHERE symbol = 'XMLHttpRequest.send'",
    )
    assert bool(calls) == stealth


def test_http_stacktrace_off_stack(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Requests whose channel is not opened on the initiating JS stack.

    A worker's fetch opens its channel on the content process main thread with
    no JS on the stack, and a WebSocket's HTTP channel lives only in the parent
    process. Both are only attributable through the
    network-monitor-alternate-stack notification.
    """
    page_url = server.base + "/http_stacktrace_async.html"
    worker_url = server.base + "/shared/stacktrace_worker.js"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url)

    assert stacks[server.base + "/shared/test_script_2.js?from_worker"] == [
        f"worker_fetch@{worker_url}:2:8;null\nnull@{worker_url}:4:1;null"
    ]
    assert stacks[f"ws://{server.domain}:{server.port}/stacktrace_ws"] == [
        f"open_websocket@{page_url}:11:5;null\n"
        f"run_all@{page_url}:24:5;null\n"
        f"onload@{page_url}:1:1;null"
    ]
    assert stacks[worker_url] == [
        f"start_worker@{page_url}:8:5;null\n"
        f"run_all@{page_url}:23:5;null\n"
        f"onload@{page_url}:1:1;null"
    ]
    # Opened on the JS stack, but Firefox only records async parent frames for
    # debuggees, so the stack starts at the timer callback / await resumption.
    assert stacks[server.base + "/shared/test_script.js?after_timeout"] == [
        f"timeout_cb@{page_url}:15:12;null"
    ]
    assert stacks[server.base + "/shared/test_script.js?after_await"] == [
        f"fetch_after_await@{page_url}:20:10;null"
    ]
    assert server.base + "/shared/test_favicon.ico" not in stacks


def test_http_stacktrace_style_flush(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """A script that only reads layout did not initiate what CSS names."""
    page_url = server.base + "/http_stacktrace_flush.html"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url)

    assert sorted(stacks) == [
        f"{server.base}/shared/stacktrace_flush_frame.html",
        f"{server.base}/shared/test_image.png?input",
        f"{server.base}/shared/test_image.png?svg",
    ]
    requested = _requested_urls(default_params)
    for name in [
        "font?flush",
        "test_image.png?background",
        "test_image.png?body",
        "test_image.png?poster&no_store",
        "test_image.png?content",
        "test_image.png?list",
        "mask.svg",
        "use.svg",
    ]:
        assert f"{server.base}/shared/{name}" in requested


def test_http_stacktrace_same_process_iframe(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """A same-origin iframe shares the content process with its parent; its
    request must still produce exactly one row. So must a redirect, and a
    document that a script navigates to. The content of data: URLs is stripped."""
    page_url = server.base + "/http_stacktrace_iframe.html"
    child_url = server.base + "/shared/stacktrace_iframe_child.html"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url)

    assert stacks[server.base + "/shared/inject_pixel.js?from_iframe"] == [
        f"inject_from_iframe@{child_url}:8:19;null\nonload@{child_url}:1:1;null"
    ]
    (redirected,) = stacks[server.base + "/shared/test_script.js?redirected"]
    assert redirected.startswith(f"redirect@{page_url}:")
    (frame,) = stacks[server.base + "/simple_a.html?from_script"]
    assert frame.startswith(f"add_frame@{page_url}:")
    (from_data,) = stacks[server.base + "/shared/test_script.js?from_data"]
    assert from_data.startswith("from_data@data:text/javascript,<data-stripped>:")


def test_http_stacktrace_hostile_page(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Page-controlled function names cannot inject frames or break storage,
    and depth and length are capped."""
    page_url = server.base + "/http_stacktrace_hostile.html"
    next_url = server.base + "/http_stacktrace.html"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url, next_url)

    (forged,) = stacks[server.base + "/shared/test_script.js?forged"]
    assert forged.splitlines() == [
        f"x\\u000aforged\\u0040https://forged.example/f.js:1:1;null@{page_url}:8:12;null",
        f"run_all@{page_url}:24:12;null",
        f"onload@{page_url}:1:1;null",
    ]

    (deep,) = stacks[server.base + "/shared/test_script.js?deep"]
    frames = deep.splitlines()
    assert len(frames) == MAX_FRAMES
    assert frames[0] == f"recurse@{page_url}:18:12;null"

    (surrogate,) = stacks[server.base + "/shared/test_script.js?surrogate"]
    assert surrogate.splitlines() == [
        f"löne\\ud800名@{page_url}:13:12;null",
        f"run_all@{page_url}:26:15;null",
        f"onload@{page_url}:1:1;null",
    ]

    (long,) = stacks[server.base + "/shared/test_script.js?long"]
    long_name = "n" + "😀" * (MAX_LENGTH - 2) + "\\u0040"
    assert long.splitlines() == [
        f"{long_name}@{page_url}:39:14;null",
        f"run_all@{page_url}:27:20;null",
        f"onload@{page_url}:1:1;null",
    ]
    (long_deep,) = stacks[server.base + "/shared/test_script.js?long_deep"]
    # In UTF-16 units, without line breaks.
    lengths = [len(f.encode("utf-16-le")) // 2 for f in long_deep.splitlines()]
    assert sum(lengths[:-1]) <= MAX_STACK_LENGTH < sum(lengths)

    (long_file,) = stacks[server.base + "/test_script_2.js?from_worker"]
    file = f"{server.base}/shared/stacktrace_worker.js?".ljust(MAX_LENGTH, "q")
    assert long_file.splitlines() == [
        f"worker_fetch@{file}:2:8;null",
        f"null@{file}:4:1;null",
    ]

    # An unencodable string must not drop the extension's storage connection,
    # which would lose every later record.
    assert server.base + "/shared/inject_pixel.js" in stacks


class NavigateDuringSyncXhr(BaseCommand):
    def __init__(self, url: str) -> None:
        self.url = url

    def __repr__(self) -> str:
        return f"NavigateDuringSyncXhr({self.url})"

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParams,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        webdriver.execute_script("start()")
        WebDriverWait(webdriver, 30).until(title_is("blocked"))
        webdriver.get(self.url)


def test_http_stacktrace_during_sync_xhr(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Other requests opened while a synchronous XHR has the page's frames on
    the JS stack are not attributed to it."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].callstack_instrument = True
    page_url = server.base + "/http_stacktrace_sync_xhr.html"
    next_url = server.base + "/simple_a.html"
    worker_url = server.base + "/shared/stacktrace_xhr_worker.js"

    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    sequence = CommandSequence(page_url)
    sequence.get()
    sequence.append_command(NavigateDuringSyncXhr(next_url), timeout=60)
    manager.execute_command_sequence(sequence)
    manager.close()
    stacks = _callstacks_by_url(db)

    (blocking,) = [url for url in stacks if "/CHUNKED/" in url]
    assert stacks[blocking] == [f"block@{page_url}:14:11;null"]
    assert stacks[server.base + "/shared/test_script.js?worker_xhr"] == [
        f"worker_xhr@{worker_url}:3:7;null\nonmessage@{worker_url}:12:3;null"
    ]
    assert stacks[server.base + "/shared/test_script.js?worker_sync_xhr"] == [
        f"worker_sync_xhr@{worker_url}:8:7;null\nonmessage@{worker_url}:13:3;null"
    ]
    # Loaded by WebDriver.
    assert next_url not in stacks
    assert db_utils.query_db(
        db, "SELECT 1 FROM http_requests WHERE url = ?", (next_url,)
    )


def _requested_urls(params: FullConfig) -> set[str]:
    db = params[0].data_directory / "crawl-data.sqlite"
    rows = db_utils.query_db(db, "SELECT url FROM http_requests", as_tuple=True)
    return {row[0] for row in rows}


@pytest.mark.parametrize("how", ["xhr", "alert"])
def test_http_stacktrace_during_blocked_script(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    how: str,
) -> None:
    """Requests of the page, a frame and a popup do not get frames of a script
    that a synchronous XHR or a dialog blocks, even if its stack is cut."""
    for browser_param in default_params[1]:
        browser_param.prefs["dom.disable_open_during_load"] = False
    page_url = f"{server.base}/http_stacktrace_blocked.html?{how}"
    shared = server.base + "/shared"
    frame_url = shared + "/stacktrace_blocked_frame.html"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url)

    without_stack = {
        shared + "/test_style.css?imported",
        shared + "/test_script.js?imported",
        shared + "/test_style.css?frame",
        shared + "/test_script.js?frame",
        shared + "/test_image.png?frame",
    }
    assert without_stack <= _requested_urls(default_params)
    assert not without_stack & stacks.keys()

    assert stacks[shared + "/test_script_2.js?frame_fetch"] == [
        f"frame_script@{frame_url}:9:10;null\nnull@{frame_url}:14:3;null"
    ]
    assert stacks[shared + "/test_script_2.js?frame_script"] == [
        f"frame_script@{frame_url}:12:19;null\nnull@{frame_url}:14:3;null"
    ]
    popup_url = shared + "/stacktrace_popup.html"
    popup_stacks = stacks[shared + "/test_script_2.js?popup"]
    assert set(popup_stacks) == {f"tick@{popup_url}:9:19;null"}
    # Started by the blocked script.
    assert stacks[shared + "/test_script.js?before"] == [
        f"run_all@{page_url}:16:10;null"
    ]
    assert stacks[shared + "/stacktrace_import.css"] == [
        f"add@{page_url}:8:19;null\nrun_all@{page_url}:11:8;null"
    ]
    blocking = [stack for url in stacks if "/CHUNKED/" in url for stack in stacks[url]]
    assert len(blocking) == (how == "xhr")
    for stack in blocking:
        frames = stack.splitlines()
        assert len(frames) == MAX_FRAMES
        assert frames[0] == f"block@{shared}/stacktrace_block.js:12:9;null"


def test_http_stacktrace_during_sync_xhr_of_loading_page(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Markup that arrives while an async script is blocked does not get its
    stack."""
    script_url = server.base + "/shared/stacktrace_block_now.js"
    script = server.base + "/shared/test_script.js?late"
    style = server.base + "/shared/test_style.css?late"
    image = server.base + "/shared/test_image.png?late"
    parts = [
        f"<!doctype html><script async src='{script_url}'></script>",
        *["<p>"] * 4,
        f"<script src='{script}'></script><link rel=stylesheet href='{style}'>"
        f"<img src='{image}'>",
        *["<p>"] * 8,
    ]
    page_url = f"{server.base_nopath}/CHUNKED/?{urlencode({'part': parts}, True)}"
    stacks = _crawl_callstacks(default_params, task_manager_creator, page_url)

    assert {script, style, image} <= _requested_urls(default_params)
    assert list(stacks.values()) == [
        [f"block_now@{script_url}:4:7;null\nnull@{script_url}:6:1;null"]
    ]


def _websocket_stacks(server: ServerUrls, n: int) -> dict[str, list[str]]:
    origin = f"127.0.0.{n}:{server.port}"
    child_url = f"http://{origin}/test_pages/shared/stacktrace_ws_child.html?n={n}"
    worker_url = f"http://{origin}/test_pages/shared/stacktrace_ws_worker.js?n={n}"
    return {
        f"ws://{origin}/stacktrace_ws_{n}": [
            f"open_ws_{n}@{child_url}:9:7;null\n"
            f"run_all@{child_url}:13:17;null\n"
            f"onload@{child_url}:1:1;null"
        ],
        f"ws://{origin}/stacktrace_ws_worker_{n}": [
            f"worker_ws_{n}@{worker_url}:5:5;null\nnull@{worker_url}:8:13;null"
        ],
    }


def test_http_stacktrace_websockets_cross_site_iframes(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """WebSockets opened concurrently from several content processes are each
    attributed to their own stack."""
    stacks = _crawl_callstacks(
        default_params,
        task_manager_creator,
        server.base + "/http_stacktrace_websockets.html",
    )
    for n in range(2, 8):
        for url, expected in _websocket_stacks(server, n).items():
            assert stacks.get(url) == expected, url


def test_http_stacktrace_websockets_sequential_visits(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """A WebSocket is not attributed to a stack captured in an earlier visit."""
    ns = range(2, 6)
    stacks = _crawl_callstacks(
        default_params,
        task_manager_creator,
        *(
            f"http://127.0.0.{n}:{server.port}/test_pages/shared/"
            f"stacktrace_ws_child.html?n={n}"
            for n in ns
        ),
    )
    for n in ns:
        for url, expected in _websocket_stacks(server, n).items():
            assert stacks.get(url) == expected, url


@pytest.fixture
def stalled_host() -> Iterator[str]:
    """A listener that completes the TCP handshake and never answers."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.9", 0))
        listener.listen()
        host, port = listener.getsockname()
        yield f"{host}:{port}"


def test_http_stacktrace_websocket_queued_behind_stalled_connection(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    stalled_host: str,
) -> None:
    """Firefox connects one WebSocket per host at a time, so stall_2's request
    only opens once stall_1 times out. Its stack, sent at `new WebSocket()`,
    must still be attributed."""
    open_timeout_s = 8
    for browser_param in default_params[1]:
        browser_param.prefs["network.websocket.timeout.open"] = open_timeout_s
    page_url = (
        f"{server.base}/http_stacktrace_websockets_stalled.html?stalled={stalled_host}"
    )
    stacks = _crawl_callstacks(
        default_params, task_manager_creator, page_url, sleep=open_timeout_s + 10
    )

    for name, line in [("stall_1", 11), ("stall_2", 12)]:
        assert stacks.get(f"ws://{stalled_host}/{name}") == [
            f"open_stalled@{page_url}:8:5;null\n"
            f"run_all@{page_url}:{line}:17;null\n"
            f"onload@{page_url}:1:1;null"
        ], name
    assert stacks.get(f"ws://{server.domain}:{server.port}/control_ws") == [
        f"run_all@{page_url}:13:5;null\n" f"onload@{page_url}:1:1;null"
    ]


@pytest.mark.parametrize("stealth", [False, True])
def test_beacon(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    stealth: bool,
) -> None:
    """Beacons, also from pagehide in a closed tab (the page) and in a removed
    cross-site frame, whose process shuts down."""
    for browser_param in default_params[1]:
        browser_param.stealth_js_instrument = stealth
    frame = f"127.0.0.2:{server.port}"
    stacks = _crawl_callstacks(
        default_params,
        task_manager_creator,
        f"{server.base}/http_stacktrace_beacon.html?frame={frame}",
        f"{server.base}/simple_a.html",
        sleep=5,
    )
    for host, query in [
        (f"{server.domain}:{server.port}", f"?frame={frame}"),
        (frame, ""),
    ]:
        page_url = f"http://{host}/test_pages/http_stacktrace_beacon.html{query}"
        assert stacks[f"http://{host}/stacktrace_beacon?load"] == [
            f"send@{page_url}:7:15;null\n"
            f"on_load@{page_url}:14:9;null\n"
            f"onload@{page_url}:1:1;null"
        ]
        pagehide_url = f"http://{host}/stacktrace_beacon?pagehide"
        # On busy cores Firefox may cut the frame's handler off before it sends.
        if host != frame or pagehide_url in _requested_urls(default_params):
            assert stacks[pagehide_url] == [
                f"send@{page_url}:7:15;null\non_pagehide@{page_url}:10:9;null"
            ]


def test_late_send_headers_keeps_its_visit(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """A request's events from onBeforeSendHeaders on arrive in the next visit."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].callstack_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = """
        const held = [];
        browser.webRequest.onBeforeRequest.addListener(
          ({ url }) => {
            if (url.endsWith("simple_a.html")) {
              held.splice(0).forEach((deliver) => deliver());
            }
          },
          { urls: ["<all_urls>"] },
        );
        for (const name of ["onBeforeSendHeaders", "onCompleted"]) {
          const event = browser.webRequest[name];
          const add = event.addListener.bind(event);
          event.addListener = (listener, ...rest) =>
            add((details) => {
              if (details.url.endsWith("test_script.js")) {
                held.push(() => listener(details));
              } else {
                listener(details);
              }
            }, ...rest);
        }
        """
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base + "/http_stacktrace.html", sleep=3)
    manager.get(server.base + "/simple_a.html", sleep=3)
    manager.close()
    # Asserts that every row has its request in the same visit.
    assert server.base + "/shared/test_script.js" in _callstacks_by_url(db)


def test_late_stack_keeps_its_visit(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Stacks of the first visit only arrive during the second one."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].callstack_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = """
        const { onStackAvailable } = browser.stackDump;
        const add = onStackAvailable.addListener.bind(onStackAvailable);
        onStackAvailable.addListener = (listener) =>
          add((...args) => setTimeout(listener, 9000, ...args));
        """
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(server.base + "/http_stacktrace.html")
    manager.get(server.base + "/simple_a.html", sleep=15)
    manager.close()
    # Asserts that every row has its request in the same visit.
    assert server.base + "/shared/inject_pixel.js" in _callstacks_by_url(db)
