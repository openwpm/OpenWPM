#!/usr/bin/env python3
"""Regenerate ``test/profile.tar.gz``, the seed profile of ``test/test_profile.py``.

It checks that a Firefox can load a profile, and run the extension in it,
written by the previous one. So run this with the Firefox installed *before*
a bump, see docs/Release-Checklist.md.
"""

import json
import re
import sys
import tarfile
import tempfile
import threading
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.support.wait import WebDriverWait

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from openwpm.commands.utils.firefox_profile import quit_firefox
from openwpm.utilities.platform_utils import get_firefox_binary_path

EXTENSION_SOURCE = REPO_ROOT / "test" / "seed_extension"
OUTPUT_TAR = REPO_ROOT / "test" / "profile.tar.gz"

# Caches, telemetry (which describes the machine), lock files and geckodriver's
# user.js
EXCLUDED = {
    ".parentlock",
    # Remote Settings' copy of the lists that ship with Firefox, 11 MB
    "3870112724rsegmnoittet-es.sqlite",
    "cache2",
    "crashes",
    "datareporting",
    "favicons.sqlite",
    "lock",
    "minidumps",
    "safebrowsing",
    "shader-cache",
    "startupCache",
    "user.js",
}


def build_xpi(xpi_path: Path) -> None:
    """Zips the extension, byte for byte the same on every run"""
    with zipfile.ZipFile(xpi_path, "w") as xpi:
        for source in sorted(EXTENSION_SOURCE.iterdir()):
            info = zipfile.ZipInfo(source.name)  # Dated 1980-01-01
            info.external_attr = 0o644 << 16
            xpi.writestr(info, source.read_bytes())


def anonymize(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if Path(member.name).name in EXCLUDED:
        return None
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


def dump_profile(profile_dir: Path, tar_path: Path) -> None:
    # Names the directory Firefox is installed in, often below a home directory
    compatibility = profile_dir / "compatibility.ini"
    compatibility.write_text(
        re.sub(
            r"^(Last(?:Platform|App)Dir)=.*?(/browser)?$",
            r"\1=/firefox\2",
            compatibility.read_text(),
            flags=re.MULTILINE,
        )
    )
    with tarfile.open(tar_path, "w:gz") as tar:
        tar.add(profile_dir, arcname="", filter=anonymize)


def create_profile(profile_dir: Path, xpi_path: Path, url: str) -> None:
    options = Options()
    options.binary_location = get_firefox_binary_path()
    options.add_argument("-profile")
    options.add_argument(str(profile_dir))
    options.add_argument("--headless")
    # test/test_profile.py expects this pref in the loaded profile
    options.set_preference("test_pref", True)
    options.set_preference("xpinstall.signatures.required", False)

    driver = webdriver.Firefox(options=options)
    try:
        driver.install_addon(str(xpi_path), temporary=False)
        driver.get(url)
        WebDriverWait(driver, 10).until(
            lambda d: d.execute_script(
                "return document.documentElement.dataset.seedExtension"
            )
        )
        quit_firefox(driver, profile_dir)
    finally:
        driver.quit()


def main() -> None:
    manifest = json.loads((EXTENSION_SOURCE / "manifest.json").read_text())
    # The profile records its own path, which TMPDIR might put below a home directory
    with tempfile.TemporaryDirectory(prefix="seed_profile_", dir="/tmp") as work_dir:
        work = Path(work_dir)
        profile_dir = work / "profile"
        profile_dir.mkdir()
        xpi_path = work / f"{manifest['browser_specific_settings']['gecko']['id']}.xpi"
        build_xpi(xpi_path)
        # A page for the extension to run on, which also ends up in the history
        (work / "index.html").write_text("<!doctype html><title>seed</title>")
        handler = partial(SimpleHTTPRequestHandler, directory=work_dir)
        with ThreadingHTTPServer(("localhost", 0), handler) as server:
            threading.Thread(target=server.serve_forever).start()
            try:
                create_profile(
                    profile_dir, xpi_path, f"http://localhost:{server.server_port}/"
                )
            finally:
                server.shutdown()
        dump_profile(profile_dir, OUTPUT_TAR)
    print(f"Wrote {OUTPUT_TAR} ({OUTPUT_TAR.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
