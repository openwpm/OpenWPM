import sqlite3
from pathlib import Path
from typing import Optional

import pytest

from openwpm.utilities.db_utils import (
    get_javascript_entries,
    legacy_symbol,
    query_db,
)

pytestmark = pytest.mark.pyonly


@pytest.mark.parametrize(
    "symbol,receiver,expected",
    [
        ("AudioNode.connect", "GainNode", "GainNode.connect"),
        (
            "[AudioContext|OfflineAudioContext].createGain",
            "OfflineAudioContext",
            "OfflineAudioContext.createGain",
        ),
        (
            "EventTarget.addEventListener",
            "HTMLDivElement",
            "HTMLDivElement.addEventListener",
        ),
        # Owner is the receiver's own interface.
        ("GainNode.gain", "GainNode", "GainNode.gain"),
        # Legacy rows.
        ("GainNode.connect", None, "GainNode.connect"),
        # Instance paths.
        ("window.document.cookie", "HTMLDocument", "window.document.cookie"),
        ("window.name", "Window", "window.name"),
        ("window.navigator.userAgent", "Navigator", "window.navigator.userAgent"),
        # Inherited by Window.
        ("EventTarget.addEventListener", "Window", "window.addEventListener"),
        # Called without ``this``.
        ("CanvasRenderingContext2D.arc", "Window", "CanvasRenderingContext2D.arc"),
        # Not an interface label.
        ("[audioContext].createGain", "AudioContext", "[audioContext].createGain"),
        ("[AudioContext|].createGain", "AudioContext", "[AudioContext|].createGain"),
        ("connect", "GainNode", "connect"),
    ],
)
def test_legacy_symbol(symbol: str, receiver: Optional[str], expected: str) -> None:
    assert legacy_symbol(symbol, receiver) == expected


@pytest.mark.parametrize("as_tuple", [True, False])
def test_as_tuple_accepts_a_bool_variable(tmp_path: Path, as_tuple: bool) -> None:
    """mypy checks these calls against the overloads."""
    db = tmp_path / "crawl.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE javascript (symbol TEXT)")
        con.execute("INSERT INTO javascript VALUES ('a')")

    expected = tuple if as_tuple else sqlite3.Row
    for rows in (
        query_db(db, "SELECT * FROM javascript", None, as_tuple),
        get_javascript_entries(db, True, as_tuple),
    ):
        assert [type(row) for row in rows] == [expected]
    assert get_javascript_entries(db, True, True) == [("a",)]
