import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict

import dill
import pytest

from openwpm import mp_logger
from openwpm.socket_interface import ClientSocket
from openwpm.utilities.multiprocess_utils import Process

CHILD_INFO_STR_1 = "Child %d - INFO1"
CHILD_INFO_STR_2 = "Child %d - INFO2"
CHILD_DEBUG_STR = "Child %d - DEBUG"
CHILD_ERROR_STR = "Child %d - ERROR"
CHILD_CRITICAL_STR = "Child %d - CRITICAL"
CHILD_WARNING_STR = "Child %d - WARNING"
CHILD_EXCEPTION_STR = "Child %d - Test Exception!"
PARENT_INFO_STR_1 = "Parent - INFO1"
PARENT_INFO_STR_2 = "Parent - INFO2"
PARENT_DEBUG_STR = "Parent - DEBUG"
PARENT_ERROR_STR = "Parent - ERROR"
PARENT_CRITICAL_STR = "Parent - CRITICAL"
PARENT_WARNING_STR = "Parent - WARNING"
PARENT_EXCEPTION_STR = "Parent - Test Exception!"
NAMED_LOGGER_INFO_1 = "Named Logger 1 Parent - INFO"
NAMED_LOGGER_INFO_2 = "Named Logger 2 Parent - INFO"
logger = logging.getLogger("openwpm")


def child_proc(index):
    logger = logging.getLogger("openwpm")
    logger.info(CHILD_INFO_STR_1 % index)
    logger.info(CHILD_INFO_STR_2 % index)
    logger.debug(CHILD_DEBUG_STR % index)
    time.sleep(1)
    logger.error(CHILD_ERROR_STR % index)
    logger.critical(CHILD_CRITICAL_STR % index)
    logger.warning(CHILD_WARNING_STR % index)
    return


def child_proc_with_exception(index):
    def test_func():
        print("test")

    class TestClass(object):
        def __init__(self):
            return

        def test_method(self):
            return

    class TestSubClass(TestClass):
        def test_method(self):
            print("test method")
            return

    logger = logging.getLogger("openwpm")
    logger.info(CHILD_INFO_STR_1 % index)
    logger.info(CHILD_INFO_STR_2 % index)
    test_class = TestClass()
    test_subclass = TestSubClass()
    raise IOError(
        CHILD_EXCEPTION_STR % index,
        ("blah", 1, test_func, test_class, test_subclass, TestClass, TestSubClass),
    )


def child_proc_logging_exception():
    logger = logging.getLogger("openwpm")
    try:
        raise Exception("This is my generic Test Exception")
    except Exception:
        logger.error(
            "I'm logging an exception",
            exc_info=True,
        )


def get_logfile_path(directory):
    return os.path.join(directory, "mplogger.log")


def get_logfile_contents(logfile):
    with open(logfile, "r") as f:
        content = f.read().strip()
    return content


def test_multiprocess(tmpdir):
    # Set up loggingserver
    log_file = get_logfile_path(str(tmpdir))
    openwpm_logger = mp_logger.MPLogger(log_file)

    child_process_1 = Process(target=child_proc, args=(0,))
    child_process_1.daemon = True
    child_process_1.start()
    child_process_2 = Process(target=child_proc, args=(1,))
    child_process_2.daemon = True
    child_process_2.start()

    # Send some sample logs
    logger.info(PARENT_INFO_STR_1)
    logger.error(PARENT_ERROR_STR)
    logger.critical(PARENT_CRITICAL_STR)
    logger.debug(PARENT_DEBUG_STR)
    logger.warning(PARENT_WARNING_STR)

    logger1 = logging.getLogger("test1")
    logger2 = logging.getLogger("test2")
    logger1.info(NAMED_LOGGER_INFO_1)
    logger2.info(NAMED_LOGGER_INFO_2)

    # Close the logging server
    time.sleep(2)  # give some time for logs to be sent
    child_process_1.join()
    child_process_2.join()
    print("Child processes joined...")
    openwpm_logger.close()

    log_content = get_logfile_contents(log_file)
    for child in range(2):
        assert log_content.count(CHILD_INFO_STR_1 % child) == 1
        assert log_content.count(CHILD_INFO_STR_2 % child) == 1
        assert log_content.count(CHILD_ERROR_STR % child) == 1
        assert log_content.count(CHILD_CRITICAL_STR % child) == 1
        assert log_content.count(CHILD_DEBUG_STR % child) == 1
        assert log_content.count(CHILD_WARNING_STR % child) == 1
    assert log_content.count(PARENT_INFO_STR_1) == 1
    assert log_content.count(PARENT_ERROR_STR) == 1
    assert log_content.count(PARENT_CRITICAL_STR) == 1
    assert log_content.count(PARENT_DEBUG_STR) == 1
    assert log_content.count(PARENT_WARNING_STR) == 1


def test_multiple_instances(tmpdir):
    os.makedirs(str(tmpdir) + "-1")
    test_multiprocess(str(tmpdir) + "-1")
    os.makedirs(str(tmpdir) + "-2")
    test_multiprocess(str(tmpdir) + "-2")


def test_child_process_with_exception(tmpdir):
    log_file = get_logfile_path(str(tmpdir))
    openwpm_logger = mp_logger.MPLogger(log_file)

    child_process_1 = Process(target=child_proc_with_exception, args=(0,))
    child_process_1.daemon = True
    child_process_1.start()
    child_process_2 = Process(target=child_proc_with_exception, args=(1,))
    child_process_2.daemon = True
    child_process_2.start()

    # Close the logging server
    time.sleep(2)  # give some time for logs to be sent

    child_process_1.join()
    child_process_2.join()
    print("Child processes joined...")
    openwpm_logger.close()

    log_content = get_logfile_contents(log_file)
    for child in range(2):
        assert log_content.count(CHILD_INFO_STR_1 % child) == 1
        assert log_content.count(CHILD_INFO_STR_2 % child) == 1
        assert log_content.count(CHILD_EXCEPTION_STR % child) == 1


def test_child_process_logging(tmpdir):
    log_file = get_logfile_path(str(tmpdir))
    openwpm_logger = mp_logger.MPLogger(log_file)
    child_process = Process(target=child_proc_logging_exception())
    child_process.daemon = True
    child_process.start()
    child_process.join()
    openwpm_logger.close()
    log_content = get_logfile_contents(log_file)
    assert "I'm logging an exception" in log_content


class TwoArgumentError(Exception):
    """pickle.loads calls it with the one argument that super() got"""

    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


def close_with_timeout(openwpm_logger: mp_logger.MPLogger) -> None:
    closer = threading.Thread(target=openwpm_logger.close, daemon=True)
    closer.start()
    closer.join(20)
    assert not closer.is_alive(), "close() hangs"


@pytest.mark.pyonly
def test_malformed_records_do_not_stop_logging(tmp_path: Path) -> None:
    log_file = tmp_path / "openwpm.log"
    openwpm_logger = mp_logger.MPLogger(log_file)
    client = ClientSocket()
    client.connect(*openwpm_logger.logger_address)
    client.send(["EXT", json.dumps({"msg": "no level"})])
    client.send(5)
    client.close()
    logger.info("bad argument: %s", TwoArgumentError("the argument", "detail"))
    try:
        raise TwoArgumentError("the exception", "detail")
    except TwoArgumentError:
        logger.error("bad exception", exc_info=True)
    logger.info("still logging")
    close_with_timeout(openwpm_logger)

    log_content = log_file.read_text()
    assert log_content.count("Malformed log record") == 2
    assert "no level" in log_content
    assert "bad argument: the argument" in log_content
    assert "TwoArgumentError: the exception" in log_content
    assert "still logging" in log_content


class HostileRecord(Dict[str, Any]):
    def __len__(self) -> int:
        raise ValueError("no length")

    def __repr__(self) -> str:
        raise ValueError("no repr")


@pytest.mark.pyonly
def test_unprintable_record_does_not_raise(tmp_path: Path) -> None:
    log_file = tmp_path / "openwpm.log"
    openwpm_logger = mp_logger.MPLogger(log_file)
    openwpm_logger._process_record(HostileRecord())
    assert "Malformed log record: <HostileRecord>" in log_file.read_text()


@pytest.mark.pyonly
def test_unformattable_record_is_in_the_log(tmp_path: Path) -> None:
    log_file = tmp_path / "openwpm.log"
    openwpm_logger = mp_logger.MPLogger(log_file)
    record = logging.makeLogRecord({"msg": "%d apples", "args": ("three",)})
    obj = {**record.__dict__, "args": dill.dumps(record.args)}
    openwpm_logger._process_record(obj)
    log_content = log_file.read_text()
    assert "Malformed log record" in log_content
    assert "%d apples" in log_content


@pytest.mark.pyonly
def test_close_gives_up_on_a_stuck_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mp_logger, "CLOSE_TIMEOUT", 0.1)
    stuck, release = threading.Event(), threading.Event()

    def block(*_: Any) -> None:
        console_lock = logger.handlers[0].lock
        assert console_lock is not None
        with console_lock:
            stuck.set()
            release.wait()

    monkeypatch.setattr(mp_logger.MPLogger, "_process_record", block)
    openwpm_logger = mp_logger.MPLogger(tmp_path / "openwpm.log")
    logger.info("a record")
    try:
        assert stuck.wait(10)
        close_with_timeout(openwpm_logger)
    finally:
        release.set()
    assert "The log is incomplete" in capsys.readouterr().err
