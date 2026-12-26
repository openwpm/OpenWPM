"""Unit tests for scripts/manage-environment.py."""

import runpy
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.pyonly

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "manage-environment.py"


def test_prune_keeps_direct_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = f"tool @ git+https://example.com/owner/tool@{'0123456789' * 4}"
    unpinned = {"dependencies": ["pip", {"pip": ["lib", ref]}]}
    # As `conda env export` writes it.
    exported = {
        "dependencies": [
            "pip=26.0",
            "zlib=1.3",
            {"pip": ["lib==1.0", "other==3.0", "tool==0.3.0"]},
        ],
        "prefix": "/env",
    }
    pinned_path = tmp_path / "environment.yaml"
    prune = runpy.run_path(str(SCRIPT))["cmd_prune"]
    monkeypatch.setitem(
        prune.__globals__, "_resolve_paths", lambda: (pinned_path, None, None)
    )

    assert prune(exported, unpinned, {"dependencies": ["black"]}) == 0
    assert yaml.safe_load(pinned_path.read_text()) == {
        "dependencies": ["pip=26.0", {"pip": ["lib==1.0", ref]}]
    }


def test_check_compares_direct_references() -> None:
    check = runpy.run_path(str(SCRIPT))["cmd_check"]
    old, new = ({"dependencies": [{"pip": [f"tool @ {url}"]}]} for url in ("x", "y"))
    none: dict[str, list[str]] = {"dependencies": []}
    assert check(new, new, none) == 0
    assert check(old, new, none) == 1
