"""Unit tests for scripts/firefox_version.py and scripts/install-firefox.sh."""

import hashlib
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.pyonly

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def test_update_rewrites_tag_and_checksums(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "firefox_version", SCRIPTS / "firefox_version.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    script = tmp_path / "install-firefox.sh"
    script.write_text((SCRIPTS / "install-firefox.sh").read_text())
    monkeypatch.setattr(module, "INSTALL_SCRIPT", script)
    monkeypatch.setattr(
        module, "fetch_latest", lambda: ("FIREFOX_999_0_RELEASE", "a" * 40)
    )
    monkeypatch.setattr(module, "fetch_checksum", lambda node, platform: platform)
    monkeypatch.setattr(module, "_update_manifest_min_version", lambda major: None)

    assert module.update_if_needed()
    lines = script.read_text().splitlines()
    assert f"TAG='{'a' * 40}' # FIREFOX_999_0_RELEASE" in lines
    assert "SHA256_LINUX='linux64'" in lines
    assert "SHA256_MACOSX='macosx64'" in lines


@pytest.mark.parametrize(
    "archive,taskcluster,used",
    [
        ("good", "good", ["archive"]),
        (None, "good", ["archive", "taskcluster"]),
        ("tampered", "good", ["archive", "taskcluster"]),
        ("tampered", "tampered", None),
        (None, None, None),
    ],
)
def test_install_falls_back_to_taskcluster(tmp_path, archive, taskcluster, used):
    (tmp_path / "firefox").mkdir()
    (tmp_path / "firefox" / "firefox-bin").write_text("new")
    subprocess.run(["tar", "cJf", "good", "firefox"], cwd=tmp_path, check=True)
    (tmp_path / "tampered").write_text("not Firefox")
    (tmp_path / "firefox-bin").mkdir()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wget = bin_dir / "wget"
    wget.write_text(f"""#!/bin/bash
url="${{@: -1}}"
case "$url" in
*github.com/openwpm/firefox-builds*) echo archive >> requests; src="{archive or ''}" ;;
*) echo taskcluster >> requests; src="{taskcluster or ''}" ;;
esac
[ -n "$src" ] && cp "$src" target.tar.xz
""")
    wget.chmod(0o755)
    uname = bin_dir / "uname"
    uname.write_text("#!/bin/bash\necho Linux\n")
    uname.chmod(0o755)

    checksum = hashlib.sha256((tmp_path / "good").read_bytes()).hexdigest()
    script = (SCRIPTS / "install-firefox.sh").read_text().splitlines()
    script = [
        f"SHA256_LINUX='{checksum}'" if line.startswith("SHA256_LINUX=") else line
        for line in script
    ]
    (tmp_path / "install-firefox.sh").write_text("\n".join(script))

    result = subprocess.run(
        ["bash", "install-firefox.sh"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert not (tmp_path / "target.tar.xz").exists()
    if used is None:
        assert result.returncode == 1
        assert not (tmp_path / "firefox-bin" / "firefox-bin").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "requests").read_text().split() == used
        assert (tmp_path / "firefox-bin" / "firefox-bin").read_text() == "new"
