import copy
import dataclasses
import json
import os
import pickle
import subprocess
import sys
from pathlib import Path

import dill
import pytest

from openwpm.config import (
    BrowserParams,
    BrowserParamsInternal,
    ManagerParams,
    prepare_params,
    validate_browser_params,
    validate_crawl_configs,
    validate_manager_params,
)
from openwpm.errors import ConfigError
from openwpm.utilities.platform_utils import get_configuration_string


def test_display_mode():
    browser_params = BrowserParams()

    browser_params.display_mode = "something unsupported"
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)

    browser_params.display_mode = []
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)

    browser_params.display_mode = "native"
    validate_browser_params(browser_params)


def test_browser_type():
    browser_params = BrowserParams()

    browser_params.browser = "something unsupported"
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)

    browser_params.browser = "firefox"
    validate_browser_params(browser_params)


def test_tp_cookies_opt():
    browser_params = BrowserParams()

    browser_params.tp_cookies = "something unsupported"
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)

    browser_params.tp_cookies = "never"
    validate_browser_params(browser_params)


def test_save_content_type():
    browser_params = BrowserParams()

    browser_params.save_content = []
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)

    browser_params.save_content = "something unsupported"
    with pytest.raises(ConfigError) as info:
        validate_browser_params(browser_params)
    assert str(info.value) == (
        "Unrecognized resource types provided "
        "in browser_params.save_content ({'something unsupported'})"
    )

    browser_params.save_content = False
    validate_browser_params(browser_params)

    browser_params.save_content = "script"
    validate_browser_params(browser_params)


def test_echo_mode():
    browser_params = BrowserParams()

    browser_params.echo_mode = True
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)

    browser_params.echo_mode = False
    validate_browser_params(browser_params)


def test_log_file_extension():
    manager_params = ManagerParams()

    manager_params.log_path = "something.unsupported"
    with pytest.raises(ConfigError):
        validate_manager_params(manager_params)

    manager_params.log_path = []
    with pytest.raises(ConfigError):
        validate_manager_params(manager_params)


def test_failure_limit():
    manager_params = ManagerParams()

    manager_params.failure_limit = "not None and not int"
    with pytest.raises(ConfigError):
        validate_manager_params(manager_params)

    manager_params.failure_limit = None  # when failure_limit is set to None
    validate_manager_params(manager_params)

    manager_params.failure_limit = 2  # when failure_limit is set to int
    validate_manager_params(manager_params)


def test_num_browser_crawl_config():
    manager_params = ManagerParams(num_browsers=2)
    browser_params = [BrowserParams()]

    with pytest.raises(ConfigError):
        validate_crawl_configs(manager_params, browser_params)

    browser_params.append(BrowserParams())
    validate_crawl_configs(manager_params, browser_params)


def test_stealth_and_legacy_instrument_mutual_exclusion():
    browser_params = BrowserParams()
    browser_params.stealth_js_instrument = True
    browser_params.js_instrument = True
    with pytest.raises(ConfigError):
        validate_browser_params(browser_params)


def test_stealth_requires_fission():
    browser_params = BrowserParams()
    browser_params.stealth_js_instrument = True
    browser_params.prefs = {"fission.autostart": False}
    with pytest.raises(ConfigError, match="Fission"):
        validate_browser_params(browser_params)
    browser_params.prefs = {"fission.autostart": True}
    validate_browser_params(browser_params)


@pytest.mark.parametrize("value", [True, False, None])
@pytest.mark.parametrize("cls", [BrowserParams, BrowserParamsInternal])
def test_cookie_instrument_is_rejected(cls, value):
    old = {"cookie_instrument": value}
    both = {**old, "storage_instrument": value}
    for use in (
        lambda: setattr(cls(), "cookie_instrument", value),
        lambda: cls().cookie_instrument,
        lambda: cls(**old),
        lambda: cls(**both),
        lambda: dataclasses.replace(cls(), **old),
        lambda: cls.from_dict(old),
        lambda: cls.from_dict(both),
        lambda: cls.from_json(json.dumps(old)),
    ):
        with pytest.raises(ConfigError) as error:
            use()
        assert "Use BrowserParams.storage_instrument" in str(error.value)
        assert "storage_changes" in str(error.value)


@pytest.mark.parametrize("cls", [BrowserParams, BrowserParamsInternal])
def test_browser_params_can_be_copied(cls):
    params = cls(storage_instrument=False, prefs={"a": 1})
    for duplicate in (
        copy.copy(params),
        copy.deepcopy(params),
        pickle.loads(pickle.dumps(params)),
        dill.loads(dill.dumps(params)),
        dataclasses.replace(params),
        cls(**dataclasses.asdict(params)),
        cls.from_dict(params.to_dict()),
        cls.from_json(params.to_json()),
    ):
        assert type(duplicate) is cls
        assert duplicate == params
        assert duplicate.storage_instrument is False


@pytest.mark.parametrize("cls", [BrowserParams, BrowserParamsInternal])
def test_old_objects_with_cookie_instrument_are_rejected(cls):
    old = cls()
    old.__dict__["cookie_instrument"] = False
    for load in (
        copy.copy,
        copy.deepcopy,
        lambda params: pickle.loads(pickle.dumps(params)),
        lambda params: dill.loads(dill.dumps(params)),
    ):
        with pytest.raises(ConfigError, match="Use BrowserParams.storage_instrument"):
            load(old)


@pytest.mark.parametrize("value", ["0", "1"])
def test_crawler_rejects_cookie_instrument(value):
    crawler = Path(__file__).parent.parent / "crawler.py"
    result = subprocess.run(
        [sys.executable, crawler],
        env={**os.environ, "COOKIE_INSTRUMENT": value},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ConfigError: The environment variable COOKIE_INSTRUMENT" in result.stderr
    assert "Use STORAGE_INSTRUMENT" in result.stderr


@pytest.mark.parametrize("limit", [-1, True, 1.5, "10"])
def test_invalid_storage_value_inline_limit(limit):
    with pytest.raises(ConfigError, match="storage_value_inline_limit"):
        validate_browser_params(BrowserParams(storage_value_inline_limit=limit))


@pytest.mark.parametrize("limit", [None, 0, 1024])
def test_valid_storage_value_inline_limit(limit):
    validate_browser_params(BrowserParams(storage_value_inline_limit=limit))


@pytest.mark.pyonly
def test_prepare_params(tmp_path: Path) -> None:
    surface = [
        {
            "object": "Navigator",
            "instrumentedName": "Navigator",
            "depth": 0,
            "logSettings": {
                "propertiesToInstrument": [],
                "nonExistingPropertiesToInstrument": [],
                "excludedProperties": [],
                "overwrittenProperties": [],
                "logCallStack": False,
                "logFunctionsAsStrings": False,
                "logFunctionGets": False,
            },
        }
    ]
    given = [
        BrowserParams(
            stealth_js_instrument=stealth, stealth_js_instrument_settings=surface
        )
        for stealth in (True, False)
    ]
    manager_params, browser_params = prepare_params(
        ManagerParams(num_browsers=2, data_directory=tmp_path / "data"), given
    )

    assert manager_params.screenshot_path == tmp_path / "data" / "screenshots"
    assert manager_params.source_dump_path == tmp_path / "data" / "sources"
    assert manager_params.screenshot_path.is_dir()
    assert manager_params.source_dump_path.is_dir()
    stealth, plain = browser_params
    assert stealth.browser_id != plain.browser_id
    assert stealth.cleaned_js_instrument_settings
    assert stealth.cleaned_stealth_js_instrument_settings == surface
    assert plain.cleaned_stealth_js_instrument_settings is None
    assert given[0] == BrowserParams(
        stealth_js_instrument=True, stealth_js_instrument_settings=surface
    )


@pytest.mark.pyonly
def test_configuration_string(tmp_path: Path) -> None:
    manager_params, browser_params = prepare_params(
        ManagerParams(num_browsers=2, data_directory=tmp_path),
        [BrowserParams(), BrowserParams()],
    )
    config = get_configuration_string(manager_params, browser_params, ("1", "2"))
    for params in browser_params:
        assert str(params.browser_id) in config
