import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from multiprocess import Process

from openwpm.deploy_browsers.selenium_firefox import FirefoxLogInterceptor
from openwpm.types import BrowserId


@pytest.mark.pyonly
def test_log_output_can_be_written_without_a_reader() -> None:
    interceptor = FirefoxLogInterceptor(BrowserId(0))
    interceptor._reader.close()
    with interceptor.log_output as log_output:
        os.write(log_output.fileno(), b"line\n")  # no BrokenPipeError


@pytest.mark.pyonly
def test_writer_gone_before_the_reader_runs_is_logged_up_to_eof() -> None:
    interceptor = FirefoxLogInterceptor(BrowserId(0))
    interceptor.logger = Mock()
    with interceptor.log_output as log_output:
        os.write(log_output.fileno(), b"not \xff utf-8\n")

    interceptor.start()
    interceptor.join(5)
    assert not interceptor.is_alive()
    interceptor.logger.debug.assert_called_once_with(
        "BROWSER 0: driver: not \ufffd utf-8"
    )


def _write_fatal_line_and_exit(log: Path) -> None:
    logger = logging.getLogger("openwpm")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(logging.FileHandler(log))
    interceptor = FirefoxLogInterceptor(BrowserId(0))
    interceptor.start()
    with interceptor.log_output as log_output:
        subprocess.run(
            [sys.executable, "-c", "print('fatal')"],
            stdout=log_output,
            check=True,
            timeout=20,
        )
    interceptor.join(5)


@pytest.mark.pyonly
def test_driver_output_of_a_process_that_exits_is_logged(tmp_path: Path) -> None:
    log = tmp_path / "driver.log"
    process = Process(target=_write_fatal_line_and_exit, args=(log,), daemon=True)
    process.start()
    process.join(30)
    assert process.exitcode == 0
    assert "driver: fatal" in log.read_text()
