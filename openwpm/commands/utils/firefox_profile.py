from pathlib import Path

import psutil
from selenium.webdriver import Firefox
from selenium.webdriver.remote.command import Command


def is_checkpointed(profile_path: Path) -> bool:
    """Whether Firefox closed its databases, which it does not do when killed.

    It keeps the -wal files of closed databases, but truncates them.
    """
    wals = [profile_path / f"{name}.sqlite-wal" for name in ("cookies", "places")]
    return not any(wal.exists() and wal.stat().st_size for wal in wals)


def quit_firefox(webdriver: Firefox, profile_path: Path, timeout: int = 10) -> None:
    """Raises unless Firefox exits and closes its databases."""
    firefox = psutil.Process(webdriver.capabilities["moz:processID"])
    # Blocks until Firefox has exited, or until geckodriver has lost patience
    # and killed it. webdriver.quit() would also end geckodriver, without which
    # the next command crashes the BrowserManager.
    webdriver.execute(Command.QUIT)
    firefox.wait(timeout)
    if not is_checkpointed(profile_path):
        raise RuntimeError("Firefox left its databases open")
