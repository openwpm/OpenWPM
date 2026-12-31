"""scripts/unknown_prefs.py, which update.py runs on a new Firefox."""

import importlib.util
from pathlib import Path

from openwpm.utilities.platform_utils import get_firefox_binary_path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "unknown_prefs.py"


def load_script():
    spec = importlib.util.spec_from_file_location("unknown_prefs", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_without_default():
    known = [
        "browser.newtabpage.enabled",  # bool
        "security.OCSP.enabled",  # int
        "media.gmp-manager.url",  # string
    ]
    unknown = [
        "openwpm.test.no_such_pref",
        # Marionette's recommended prefs would give it a default
        "app.update.disabledForTesting",
    ]
    binary = get_firefox_binary_path()
    assert load_script().without_default(binary, known + unknown) == unknown
