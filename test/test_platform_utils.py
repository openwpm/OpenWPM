import subprocess
import sys
from pathlib import Path

import pytest

from openwpm.utilities import platform_utils


@pytest.mark.pyonly
def test_openwpm_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def tagged_repository(path: Path, tag: str) -> None:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        for command in (
            ["init", "-q"],
            [*identity, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "test"],
            ["tag", "--no-sign", tag],
        ):
            subprocess.check_call(["git", *command], cwd=path)

    study = tmp_path / "study"
    openwpm = study / "OpenWPM"
    openwpm.mkdir(parents=True)
    (openwpm / "VERSION").write_text("0.39.0\n")
    monkeypatch.setattr(
        platform_utils, "__file__", str(openwpm / "openwpm/utilities/platform_utils.py")
    )
    monkeypatch.setattr(
        platform_utils, "get_firefox_binary_path", lambda: sys.executable
    )
    monkeypatch.chdir(study)

    tagged_repository(study, "v9.9.9")
    assert platform_utils.get_version()[0] == "0.39.0"

    tagged_repository(openwpm, "v0.38.0")
    assert platform_utils.get_version()[0] == b"v0.38.0"

    monkeypatch.setenv("PATH", str(tmp_path))  # no git
    assert platform_utils.get_version()[0] == "0.39.0"
