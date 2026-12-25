# This is code adapted from KU Leuven crawler code written by
# Gunes Acar and Marc Juarez

import os
import time
from glob import glob
from pathlib import Path


def tmp_sqlite_files_exist(path: Path) -> bool:
    """Check if temporary sqlite files(wal, shm) exist in a given path."""
    return bool(glob(os.path.join(path, "*-wal")) or glob(os.path.join(path, "*-shm")))


def sleep_until_sqlite_checkpoint(profile_dir: Path, timeout: int = 60) -> None:
    """
    We wait until all the shm and wal files are checkpointed to DB.
    https://www.sqlite.org/wal.html#ckpt.
    """
    while timeout > 0 and tmp_sqlite_files_exist(profile_dir):
        time.sleep(1)
        timeout -= 1
    print(  # noqa: T201
        "Waited for %s seconds for sqlite checkpointing" % (60 - timeout)
    )
