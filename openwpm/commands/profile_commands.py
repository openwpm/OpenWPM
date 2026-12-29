import logging
import os
import shutil
import stat
import tarfile
from pathlib import Path

from selenium.webdriver import Firefox

from openwpm.config import BrowserParamsInternal, ManagerParamsInternal

from ..errors import ProfileLoadError
from ..socket_interface import ClientSocket
from .types import BaseCommand
from .utils.firefox_profile import quit_firefox

logger = logging.getLogger("openwpm")

REQUIRED_PROFILE_ITEMS = [
    "cookies.sqlite",  # cookies
    "places.sqlite",  # history
    "storage.sqlite",  # localStorage
]


def dump_profile(
    browser_profile_path: Path,
    tar_path: Path,
    compress: bool,
    browser_params: BrowserParamsInternal,
) -> None:
    """Dumps a browser profile to a tar file.

    Should only be called when the browser is closed, to prevent
    database corruption in the archived profile (see section 1.2
    of https://www.sqlite.org/howtocorrupt.html).

    If it fails, an existing file at tar_path is left alone.
    """
    assert browser_params.browser_id is not None

    # Creating the folders if need be
    tar_path.parent.mkdir(exist_ok=True, parents=True)

    logger.debug(
        "BROWSER %i: Backing up full profile from %s to %s"
        % (browser_params.browser_id, browser_profile_path, tar_path)
    )
    # What a killed process leaves behind must not look like an archive
    partial_path = tar_path.with_name(
        f"{tar_path.name}.{browser_params.browser_id}.partial"
    )
    try:
        with tarfile.open(partial_path, "w:gz" if compress else "w") as tar:
            tar.add(browser_profile_path, arcname="")
            archived_items = tar.getnames()
        for item in REQUIRED_PROFILE_ITEMS:
            if item not in archived_items:
                logger.critical(
                    "BROWSER %i: %s NOT FOUND IN profile folder"
                    % (browser_params.browser_id, item)
                )
                raise RuntimeError("Profile dump not successful")
        partial_path.replace(tar_path)
    finally:
        partial_path.unlink(missing_ok=True)


def _copy_file(source: str, destination: str) -> None:
    try:
        # Unlike shutil, Path.copy reflinks with conda's Python too
        Path(source).copy(destination, preserve_metadata=True)
    except OSError:
        # A failed reflink is not always caught there, e.g. EAGAIN on ZFS
        shutil.copy2(source, destination)


def _special_files(directory: str, names: list[str]) -> list[str]:
    """Sockets cannot be copied, and reading a pipe blocks"""
    modes = {n: os.lstat(Path(directory, n)).st_mode for n in names}
    return [
        n
        for n, m in modes.items()
        if not (stat.S_ISREG(m) or stat.S_ISDIR(m) or stat.S_ISLNK(m))
    ]


def copy_profile(source: Path, destination: Path, browser_id: int) -> None:
    """Copies the profile of a closed browser into the directory of a new one.

    The source is left alone, so that a failed launch can be retried.
    """
    logger.debug(
        "BROWSER %i: Copying profile from %s to %s" % (browser_id, source, destination)
    )
    try:
        shutil.copytree(
            source,
            destination,
            symlinks=True,
            ignore=_special_files,
            copy_function=_copy_file,
            dirs_exist_ok=True,
        )
    except OSError as ex:  # shutil.Error is one
        # Every retry would leave another partial copy, on a disk that may be full
        shutil.rmtree(destination, ignore_errors=True)
        logger.critical(
            "BROWSER %i: Error: %s while attempting to copy profile" % (browser_id, ex)
        )
        raise ProfileLoadError("Profile Load not successful")


class DumpProfileCommand(BaseCommand):
    """
    Dumps a browser profile currently stored in <browser_params.profile_path> to
    <tar_path>.
    """

    def __init__(
        self, tar_path: Path, close_webdriver: bool, compress: bool = True
    ) -> None:
        self.tar_path = tar_path
        self.close_webdriver = close_webdriver
        self.compress = compress

    def __repr__(self) -> str:
        return "DumpProfileCommand({},{},{})".format(
            self.tar_path, self.close_webdriver, self.compress
        )

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        assert browser_params.profile_path is not None
        if self.close_webdriver:
            try:
                quit_firefox(webdriver, browser_params.profile_path)
            except Exception as e:
                raise RuntimeError(
                    "Firefox did not shut down cleanly, its profile was not saved "
                    f"to {self.tar_path}"
                ) from e

        dump_profile(
            browser_params.profile_path,
            self.tar_path,
            self.compress,
            browser_params,
        )


def load_profile(
    browser_profile_path: Path,
    browser_params: BrowserParamsInternal,
    tar_path: Path,
) -> None:
    """
    Loads a zipped cookie-based profile stored at <tar_path> and unzips
    it to <browser_profile_path>. The tar will remain unmodified.
    """
    assert browser_params.browser_id is not None
    try:
        assert tar_path.is_file()
        # Untar the loaded profile
        if tar_path.name.endswith("tar.gz"):
            f = tarfile.open(tar_path, "r:gz", errorlevel=1)
        else:
            f = tarfile.open(tar_path, "r", errorlevel=1)
        f.extractall(browser_profile_path)
        f.close()
        logger.debug("BROWSER %i: Tarfile extracted" % browser_params.browser_id)

    except Exception as ex:
        logger.critical(
            "BROWSER %i: Error: %s while attempting to load profile"
            % (browser_params.browser_id, str(ex))
        )
        raise ProfileLoadError("Profile Load not successful")
