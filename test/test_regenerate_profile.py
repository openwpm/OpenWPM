import importlib.util
import tarfile
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.pyonly


@pytest.fixture(name="script", scope="module")
def script_fixture():
    # scripts/ is not a package, and the file name has dashes
    path = Path(__file__).parents[1] / "scripts" / "regenerate-test-profile.py"
    spec = importlib.util.spec_from_file_location("regenerate_test_profile", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_xpi_is_reproducible(script, tmp_path):
    first, second = tmp_path / "first.xpi", tmp_path / "second.xpi"
    script.build_xpi(first)
    script.build_xpi(second)
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as xpi:
        assert xpi.namelist() == ["background.js", "content.js", "manifest.json"]


def test_dump_leaves_out_caches_and_names(script, tmp_path):
    profile = tmp_path / "profile"
    (profile / "datareporting").mkdir(parents=True)
    (profile / "datareporting" / "state.json").touch()
    (profile / "prefs.js").touch()
    (profile / "compatibility.ini").write_text(
        "LastVersion=1.0\n"
        "LastPlatformDir=/home/someone/firefox\n"
        "LastAppDir=/home/someone/firefox/browser\n"
    )

    script.dump_profile(profile, tmp_path / "profile.tar.gz")

    with tarfile.open(tmp_path / "profile.tar.gz") as tar:
        assert sorted(tar.getnames()) == ["", "compatibility.ini", "prefs.js"]
        assert {(m.uid, m.gid, m.uname, m.gname) for m in tar} == {(0, 0, "", "")}
        compatibility = tar.extractfile("compatibility.ini")
        assert compatibility
        assert compatibility.read() == (
            b"LastVersion=1.0\n"
            b"LastPlatformDir=/firefox\n"
            b"LastAppDir=/firefox/browser\n"
        )
