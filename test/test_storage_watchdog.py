import logging
import os
import time
from pathlib import Path

import pytest

from openwpm.utilities.storage_watchdog import (
    StorageLogger,
    profile_size_exceeds_max_size,
    total_folder_size,
)

pytestmark = pytest.mark.pyonly


@pytest.fixture
def dir_with_vanishing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "firefox.kept").write_bytes(b"x" * 100)
    (tmp_path / "firefox.gone").write_bytes(b"x" * 100)
    getsize = os.path.getsize

    def delete_first(path: str) -> int:
        if path.endswith(".gone"):
            os.unlink(path)
        return getsize(path)

    monkeypatch.setattr(os.path, "getsize", delete_first)
    return tmp_path


def test_profile_size_ignores_vanished_files(dir_with_vanishing_file: Path) -> None:
    assert profile_size_exceeds_max_size(dir_with_vanishing_file, 100)
    assert not profile_size_exceeds_max_size(dir_with_vanishing_file, 101)


@pytest.mark.parametrize("startup", [True, False])
def test_folder_size_ignores_vanished_files(
    dir_with_vanishing_file: Path, startup: bool
) -> None:
    message = total_folder_size(startup, str(dir_with_vanishing_file))
    assert "100.0 B" in message


def test_periodic_size_counts_profiles_but_not_foreign_files(tmp_path: Path) -> None:
    profile = tmp_path / "firefox_profile_abc"
    archive = tmp_path / "openwpm_profile_archive_abc"
    foreign = tmp_path / "other"
    for directory in (profile, archive, foreign):
        directory.mkdir()
    for name in ("cookies.sqlite", "places.sqlite", "prefs.js"):
        (profile / name).write_bytes(b"x" * 100)
    (archive / "profile.tar").write_bytes(b"x" * 100)
    (foreign / "cookies.sqlite").write_bytes(b"x" * 100)

    assert "500.0 B" in total_folder_size(True, str(tmp_path))
    assert "400.0 B" in total_folder_size(False, str(tmp_path))


def test_logger_keeps_measuring_its_directory(
    dir_with_vanishing_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Stop(BaseException):
        pass

    pauses = 0

    def sleep(_: float) -> None:
        nonlocal pauses
        (dir_with_vanishing_file / "firefox.gone").touch()
        pauses += 1
        if pauses == 3:
            raise Stop

    monkeypatch.setattr(time, "sleep", sleep)
    caplog.set_level(logging.INFO, logger="openwpm")
    with pytest.raises(Stop):
        StorageLogger(dir_with_vanishing_file).run()
    assert [m for m in caplog.messages if "100.0 B" in m] == caplog.messages[1:]
    assert len(caplog.messages) == 4  # Start, first measurement, two updates
