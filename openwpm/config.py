import random
import tempfile
from dataclasses import dataclass, field
from json import JSONEncoder
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Literal,
    NoReturn,
    Optional,
    Tuple,
    Union,
)

from dataclasses_json import DataClassJsonMixin
from dataclasses_json import config as DCJConfig

from .errors import ConfigError
from .js_instrumentation import (
    clean_js_instrumentation_settings,
    clean_stealth_js_instrumentation_settings,
)
from .types import BrowserId

BOOL_TYPE_VALIDATION_LIST = [True, False]
DISPLAY_MODE_VALIDATION_LIST = ["native", "headless", "xvfb"]
SUPPORTED_BROWSER_LIST = [
    "firefox"
]  # Using List instead of a str type to future proof the logic as OpenWPM may add support for more browsers in future
TP_COOKIES_OPTIONALS_LIST = ["always", "never", "from_visited"]
LOG_EXTENSION_TYPE_LIST = [".log"]
CONFIG_ERROR_STRING = (
    "Found {value} as value for {parameter_name} in BrowserParams. "
    "Supported values are {value_list}. Please look at "
    "docs/Configuration.md#browser-configuration-options for more information"
)
EXTENSION_ERROR_STRING = (
    "Found {extension} extension for {parameter_name} in ManagerParams "
    "supported extensions are {value_list}. Please look at "
    "docs/Configuration.md#platform-configuration-options for more information"
)
GENERAL_ERROR_STRING = (
    "Found invalid value `{value}` for {parameter_name} in {params_type}. "
    "Please look at docs/Configuration.md for more information"
)

COOKIE_INSTRUMENT_ERROR = (
    "{name} does not exist. Use {replacement} instead: cookies are now recorded "
    "in the storage_changes table, together with web storage."
)

ALL_RESOURCE_TYPES = {
    "beacon",
    "csp_report",
    "font",
    "image",
    "imageset",
    "main_frame",
    "media",
    "object",
    "object_subrequest",
    "ping",
    "script",
    "stylesheet",
    "sub_frame",
    "web_manifest",
    "websocket",
    "xml_dtd",
    "xmlhttprequest",
    "xslt",
    "other",
}


def str_to_path(string: Optional[str]) -> Optional[Path]:
    if string is not None:
        return Path(string)
    return None


def path_to_str(path: Optional[Path]) -> Optional[str]:
    if path is not None:
        return str(path.resolve())
    return None


def _reject_cookie_instrument(*_: Any) -> NoReturn:
    raise ConfigError(
        COOKIE_INSTRUMENT_ERROR.format(
            name="BrowserParams.cookie_instrument",
            replacement="BrowserParams.storage_instrument",
        )
    )


@dataclass
class BrowserParams(DataClassJsonMixin):
    """
    Configuration that might differ per browser

    OpenWPM allows you to run multiple browsers with different
    configurations in parallel and this class allows you
    to customize behaviour of an individual browser
    """

    storage_instrument: bool = True
    storage_value_inline_limit: Optional[int] = None
    """Longest localStorage or sessionStorage value, in UTF-8 bytes, that
    ``storage_changes`` holds inline. A longer one goes to the unstructured
    storage provider, under the hash in ``old_value_hash`` or
    ``new_value_hash``. ``LevelDbProvider`` suits many small to medium values.
    ``None`` keeps every value inline, cut to 65536 characters. Cookies are
    always inline and complete.

    Any limit, however small, makes large writes slower for the page, which can
    measure it: values then leave its process in full, which blocks its main
    thread for about 5 ms per write of a 1M character value over another one,
    against 0.3 ms with ``None``."""
    js_instrument: bool = False
    js_instrument_settings: List[Union[str, dict]] = field(
        default_factory=lambda: ["collection_fingerprinting"]
    )
    http_instrument: bool = False
    stealth_js_instrument: bool = False
    stealth_js_instrument_settings: Optional[List[Dict[str, Any]]] = None
    """Custom instrumentation surface for ``stealth_js_instrument``.

    When ``None`` (the default) the stealth instrument uses its bundled
    fingerprinting set (``Extension/src/stealth/settings.ts``), so behaviour is
    unchanged out of the box. To customise the surface, supply a list of
    stealth-shaped settings objects validated against
    ``schemas/stealth_js_instrument_settings.schema.json``. Unlike the legacy
    ``js_instrument_settings`` (which uses a dotted ``window['X'].prototype``
    path), stealth resolves ``object`` as a BARE global name, e.g.
    ``"CanvasRenderingContext2D"``, ``"Navigator"``, or ``"document"``."""
    navigation_instrument: bool = False
    save_content: Union[bool, str] = False
    callstack_instrument: bool = False
    dns_instrument: bool = False
    seed_tar: Optional[Path] = field(
        default=None, metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path)
    )
    display_mode: Literal["native", "headless", "xvfb"] = "native"
    browser: str = "firefox"
    prefs: dict = field(default_factory=dict)
    tp_cookies: str = "always"
    bot_mitigation: bool = False
    profile_archive_dir: Optional[Path] = field(
        default=None, metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path)
    )

    tmp_profile_dir: Path = field(
        default=Path(tempfile.gettempdir()),
        metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path),
    )
    """
    The tmp_profile_dir defaults to the OS's temporary file folder (typically /tmp) and is where the generated 
    browser profiles and residual files are stored.
    """

    maximum_profile_size: Optional[int] = None
    """
    The total amount of on disk space the generated 
    browser profiles and residual files are allowed to consume in bytes.
    If this option is not set, no checks will be performed

    Rationale
    ---------
    This option can serve as a happy medium between killing a browser after each
    crawl and allowing the application to still perform quickly.

    Used as a way to save space
    in a limited environment with minimal detriment to speed.

    If the maximum_profile_size is exceeded after a CommandSequence
    is completed, the browser will be shut down and a new one will
    be created. **Even with this setting you may temporarily have
    more disk usage than the sum of all maximum_profile_sizes**
    However, this will also ensure that a CommandSequence is
    allowed to complete without undue interruptions.

    Sample values
    -------------
    * 1073741824: 1GB
    * 20971520:  20MB - for testing purposes
    * 52428800:  50MB
    * 73400320:  70MB
    * 104857600: 100MB - IDEAL for 10+ browsers

    """

    donottrack: bool = False
    tracking_protection: bool = False
    custom_params: Dict[Any, Any] = field(default_factory=lambda: {})

    echo_mode: bool = False
    """Test-only, single-process socket-echo mode. When set, the WebExtension
    skips all instruments and instead emits a fixed set of synthetic payloads
    over the storage socket to exercise the extension->Python wire protocol end
    to end (see ``test/test_socket_echo.py``). This field rides ``to_dict()``
    into ``browser_params.json`` like any other flag; ``deploy_firefox`` needs
    no change.

    This mode is INCOMPATIBLE with ``BrowserManager``: the single-process test
    harness calls ``deploy_firefox`` directly and binds the sockets in-process.
    Running it through the normal multi-process crawl path (``BrowserManager``)
    is a hard error -- it produces no useful records and there is no
    StorageController to consume them. Default ``False``."""

    # Permanent, not leftover deprecation code: Python and the JSON decoder
    # ignore unknown names silently, so without this an old config's choice about
    # recording cookies would be lost. mypy rejects the name by itself.
    if not TYPE_CHECKING:

        def __new__(cls, *args, **kwargs):
            if "cookie_instrument" in kwargs:
                _reject_cookie_instrument()
            return super().__new__(cls)

        def __setstate__(self, state):
            """Unpickling and copying bypass everything else here."""
            if "cookie_instrument" in state:
                _reject_cookie_instrument()
            self.__dict__.update(state)

        cookie_instrument = property(
            _reject_cookie_instrument, _reject_cookie_instrument
        )

        @classmethod
        def from_dict(cls, kvs, *, infer_missing=False):
            if isinstance(kvs, dict) and "cookie_instrument" in kvs:
                _reject_cookie_instrument()
            return super().from_dict(kvs, infer_missing=infer_missing)


@dataclass
class ManagerParams(DataClassJsonMixin):
    """
    Configuration for the TaskManager
    The configuration will be the same for all browsers running on the same
    TaskManager.
    It can be used to control storage locations or which watchdogs should
    run
    """

    data_directory: Path = field(
        default=Path.home() / "openwpm",
        metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path),
    )
    """The directory into which screenshots and page dumps will be saved"""
    log_path: Path = field(
        default=Path.home() / "openwpm" / "openwpm.log",
        metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path),
    )
    """The path to the file in which OpenWPM will log. The
    directory given will be created if it does not exist."""
    testing: bool = False
    """A platform wide flag that can be used to only run certain functionality
    while testing. For example, the Javascript instrumentation"""
    memory_watchdog: bool = False
    """A watchdog that tries to ensure that no Firefox instance takes up too much memory.
    It is mostly useful for long running cloud crawls"""
    process_watchdog: bool = False
    """It is used to create another thread that kills off `GeckoDriver` (or `Xvfb`)
    instances that haven't been spawned by OpenWPM. (GeckoDriver is used by
    Selenium to control Firefox and Xvfb a "virtual display" so we simulate having graphics when running on a server).
    """

    num_browsers: int = 1
    tracing: bool = False
    """Send OpenTelemetry traces to a collector on this machine. See the Tracing
    section of docs/Configuration.md."""
    _failure_limit: Optional[int] = None
    """The number of command failures the platform will tolerate before raising a
        `CommandExecutionError` exception. Otherwise the default is set to 2 x the
         number of browsers plus 10. The failure counter is reset at the end of each
         successfully completed command sequence.
       For non-blocking command sequences that cause the number of failures to
         exceed `failure_limit` the `CommandExecutionError` is raised when
         attempting to execute the next command sequence."""

    @property
    def failure_limit(self) -> int:
        if self._failure_limit is None:
            return 2 * self.num_browsers + 10
        return self._failure_limit

    @failure_limit.setter
    def failure_limit(self, value: int) -> None:
        self._failure_limit = value


@dataclass
class BrowserParamsInternal(BrowserParams):
    browser_id: Optional[BrowserId] = None
    profile_path: Optional[Path] = None
    recovery_profile: Optional[Path] = None
    cleaned_js_instrument_settings: Optional[List[Dict[str, Any]]] = None
    cleaned_stealth_js_instrument_settings: Optional[List[Dict[str, Any]]] = None


@dataclass
class ManagerParamsInternal(ManagerParams):
    storage_controller_address: Optional[Tuple[str, int]] = None
    logger_address: Optional[Tuple[str, ...]] = None
    screenshot_path: Optional[Path] = field(
        default=None, metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path)
    )
    source_dump_path: Optional[Path] = field(
        default=None, metadata=DCJConfig(encoder=path_to_str, decoder=str_to_path)
    )


def validate_browser_params(browser_params: BrowserParams) -> None:
    if BrowserParams() == browser_params:
        return
    try:
        if browser_params.display_mode.lower() not in DISPLAY_MODE_VALIDATION_LIST:
            raise ConfigError(
                CONFIG_ERROR_STRING.format(
                    value=browser_params.display_mode,
                    value_list=DISPLAY_MODE_VALIDATION_LIST,
                    parameter_name="display_mode",
                )
            )

        if browser_params.browser.lower() not in SUPPORTED_BROWSER_LIST:
            raise ConfigError(
                CONFIG_ERROR_STRING.format(
                    value=browser_params.browser,
                    value_list=SUPPORTED_BROWSER_LIST,
                    parameter_name="browser",
                )
            )

        if browser_params.tp_cookies.lower() not in TP_COOKIES_OPTIONALS_LIST:
            raise ConfigError(
                CONFIG_ERROR_STRING.format(
                    value=browser_params.tp_cookies,
                    value_list=TP_COOKIES_OPTIONALS_LIST,
                    parameter_name="tp_cookies",
                )
            )

        if browser_params.echo_mode:
            raise ConfigError(
                "echo_mode is a single-process, test-only socket echo mode "
                "that makes the WebExtension skip all instruments and emit "
                "synthetic payloads. It cannot be used with a "
                "TaskManager/BrowserManager crawl. See test/test_socket_echo.py, "
                "which drives deploy_firefox directly."
            )

        if browser_params.callstack_instrument:
            raise ConfigError(
                "The callstacks instrument currently doesn't work "
                "as it is requires intricate machinery that broke "
                "in one of the previous Firefox versions."
            )

        if browser_params.callstack_instrument and not browser_params.js_instrument:
            raise ConfigError(
                "The callstacks instrument currently doesn't work without "
                "the JS instrument enabled. see: "
                "https://github.com/openwpm/OpenWPM/issues/557"
            )

        if browser_params.stealth_js_instrument and browser_params.js_instrument:
            raise ConfigError(
                "stealth_js_instrument and js_instrument cannot both be enabled. "
                "Use stealth_js_instrument for undetectable instrumentation or "
                "js_instrument for legacy instrumentation, but not both."
            )

        # Without Fission, pages can load into a content process that started
        # before the extension was installed, where the stealth actor never runs.
        if (
            browser_params.stealth_js_instrument
            and browser_params.prefs.get("fission.autostart", True) is False
        ):
            raise ConfigError(
                "stealth_js_instrument requires Fission: with "
                "fission.autostart=False, pages loaded into a content process "
                "started before the extension was installed record no JS calls."
            )

        limit = browser_params.storage_value_inline_limit
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit < 0
        ):
            raise ConfigError(
                "BrowserParams.storage_value_inline_limit must be None or a "
                f"non-negative number of bytes, not {limit!r}."
            )

        if not isinstance(browser_params.save_content, bool) and not isinstance(
            browser_params.save_content, str
        ):
            raise ConfigError(
                GENERAL_ERROR_STRING.format(
                    value=browser_params.save_content,
                    parameter_name="save_content",
                    params_type="BrowserParams",
                )
            )

        if browser_params.save_content:
            if isinstance(browser_params.save_content, str):
                configured_types = set(browser_params.save_content.split(","))
                if not configured_types.issubset(ALL_RESOURCE_TYPES):
                    diff = configured_types.difference(ALL_RESOURCE_TYPES)
                    raise ConfigError(
                        "Unrecognized resource types provided "
                        "in browser_params.save_content (%s)" % diff
                    )

    except ConfigError:
        # Re-raise our explicit validation errors
        raise
    except Exception:
        raise ConfigError(
            "Something went wrong while validating BrowserParams. "
            "Please check values provided for BrowserParams are of expected types"
        )


def validate_manager_params(manager_params: ManagerParams) -> None:
    if ManagerParams() == manager_params:
        return

    try:
        log_file_extension = manager_params.log_path.suffix
        if log_file_extension.lower() not in LOG_EXTENSION_TYPE_LIST:
            raise ConfigError(
                EXTENSION_ERROR_STRING.format(
                    extension=log_file_extension or "no",
                    value_list=LOG_EXTENSION_TYPE_LIST,
                    parameter_name="log_file",
                )
            )
    except (TypeError, AttributeError):
        raise ConfigError(
            GENERAL_ERROR_STRING.format(
                value=manager_params.log_path,
                parameter_name="log_file",
                params_type="ManagerParams",
            )
        )

    # This check is necessary to not cause any internal error
    if not isinstance(manager_params.failure_limit, int):
        raise ConfigError(
            GENERAL_ERROR_STRING.format(
                value=manager_params.failure_limit,
                parameter_name="failure_limit",
                params_type="ManagerParams",
            ).replace(
                "Please look at docs/Configuration.md for more information",
                "failure_limit must be of type `int` or `None`",
            )
        )


def validate_crawl_configs(
    manager_params: ManagerParams, browser_params: List[BrowserParams]
) -> None:
    validate_manager_params(manager_params)
    for bp in browser_params:
        validate_browser_params(bp)

    if len(browser_params) != manager_params.num_browsers:
        raise ConfigError(
            "Number of BrowserParams instances is not the same "
            "as manager_params.num_browsers. Make sure you are assigning number of browsers "
            "to be used to manager_params.num_browsers in your entry file"
        )


def prepare_params(
    manager_params: ManagerParams, browser_params: List[BrowserParams]
) -> Tuple[ManagerParamsInternal, List[BrowserParamsInternal]]:
    """Validates the parameters, completes copies of them and creates the data
    directories. The addresses of the storage controller and the logger are
    still missing afterwards."""
    validate_crawl_configs(manager_params, browser_params)
    manager = ManagerParamsInternal.from_dict(manager_params.to_dict())
    browsers = [BrowserParamsInternal.from_dict(bp.to_dict()) for bp in browser_params]

    manager.screenshot_path = manager.data_directory / "screenshots"
    manager.source_dump_path = manager.data_directory / "sources"
    manager.screenshot_path.mkdir(parents=True, exist_ok=True)
    manager.source_dump_path.mkdir(parents=True, exist_ok=True)

    for browser in browsers:
        # Parquet's partitioned dataset reader only supports integer partition
        # columns up to 32 bits.
        browser.browser_id = BrowserId(random.getrandbits(32))
        browser.cleaned_js_instrument_settings = clean_js_instrumentation_settings(
            browser.js_instrument_settings
        )
        # None selects the extension's bundled default
        # (Extension/src/stealth/settings.ts). With stealth off, a custom
        # surface is inert and must not be processed.
        stealth_settings = browser.stealth_js_instrument_settings
        if browser.stealth_js_instrument and stealth_settings is not None:
            browser.cleaned_stealth_js_instrument_settings = (
                clean_stealth_js_instrumentation_settings(stealth_settings)
            )
    return manager, browsers


class ConfigEncoder(JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Path):
            return str(obj.resolve())
        return JSONEncoder.default(self, obj)
