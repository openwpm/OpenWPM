import atexit
import json
import logging
import os
import signal
import sys
import time
import typing
from pathlib import Path
from threading import Event, Lock, Thread
from types import FrameType
from typing import Callable, List, Literal, Optional

import redis
import sentry_sdk
from rediswq import RedisWQ

from openwpm import mp_logger
from openwpm.command_sequence import CommandSequence
from openwpm.config import COOKIE_INSTRUMENT_ERROR, BrowserParams, ManagerParams
from openwpm.errors import ConfigError
from openwpm.storage.cloud_storage.gcp_storage import (
    GcsStructuredProvider,
    GcsUnstructuredProvider,
)
from openwpm.storage.cloud_storage.s3_storage import (
    S3StructuredProvider,
    S3UnstructuredProvider,
)
from openwpm.storage.storage_providers import (
    StructuredStorageProvider,
    UnstructuredStorageProvider,
)
from openwpm.task_manager import TaskManager

# Permanent: ignoring the old name would silently change what is recorded.
if "COOKIE_INSTRUMENT" in os.environ:
    raise ConfigError(
        COOKIE_INSTRUMENT_ERROR.format(
            name="The environment variable COOKIE_INSTRUMENT",
            replacement="STORAGE_INSTRUMENT",
        )
    )

# Configuration via environment variables
# Crawler specific config
REDIS_HOST = os.getenv("REDIS_HOST", "redis-box")
REDIS_QUEUE_NAME = os.getenv("REDIS_QUEUE_NAME", "crawl-queue")
MAX_JOB_RETRIES = int(os.getenv("MAX_JOB_RETRIES", "2"))
DWELL_TIME = int(os.getenv("DWELL_TIME", "10"))
TIMEOUT = int(os.getenv("TIMEOUT", "60"))

# Storage Provider Params
CRAWL_DIRECTORY = os.getenv("CRAWL_DIRECTORY", "crawl-data")
GCS_BUCKET = os.getenv("GCS_BUCKET") or "openwpm-crawls"
GCP_PROJECT = os.getenv("GCP_PROJECT", "")
AUTH_TOKEN = os.getenv("GCP_AUTH_TOKEN") or "cloud"
S3_BUCKET = os.getenv("S3_BUCKET") or "openwpm-crawls"
# Only needed for S3-compatible servers other than AWS
S3_ENDPOINT = os.getenv("S3_ENDPOINT") or None

USE_GCS = any(map(os.getenv, ["GCS_BUCKET", "GCP_PROJECT", "GCP_AUTH_TOKEN"]))
USE_S3 = any(map(os.getenv, ["S3_BUCKET", "S3_ENDPOINT"]))
if USE_GCS == USE_S3:
    sys.exit(
        f"{'Both GCS and S3 are' if USE_S3 else 'Neither GCS nor S3 is'} configured. "
        "Any of GCS_BUCKET, GCP_PROJECT and GCP_AUTH_TOKEN selects GCS, "
        "S3_BUCKET or S3_ENDPOINT selects S3."
    )
BUCKET = S3_BUCKET if USE_S3 else GCS_BUCKET

# Browser Params
DISPLAY_MODE = os.getenv("DISPLAY_MODE", "headless")
assert DISPLAY_MODE in ["headless", "xvfb", "native"]
DISPLAY_MODE = typing.cast(Literal["headless", "xvfb", "native"], DISPLAY_MODE)
HTTP_INSTRUMENT = os.getenv("HTTP_INSTRUMENT", "1") == "1"
STORAGE_INSTRUMENT = os.getenv("STORAGE_INSTRUMENT", "1") == "1"
NAVIGATION_INSTRUMENT = os.getenv("NAVIGATION_INSTRUMENT", "1") == "1"
JS_INSTRUMENT = os.getenv("JS_INSTRUMENT", "1") == "1"
CALLSTACK_INSTRUMENT = os.getenv("CALLSTACK_INSTRUMENT", "0") == "1"
JS_INSTRUMENT_SETTINGS = json.loads(
    os.getenv("JS_INSTRUMENT_SETTINGS", '["collection_fingerprinting"]')
)

SAVE_CONTENT = os.getenv("SAVE_CONTENT", "")
PREFS = os.getenv("PREFS", None)


SENTRY_DSN = os.getenv("SENTRY_DSN", None)
LOGGER_SETTINGS = mp_logger.parse_config_from_env()

# How long a job of a crashed worker stays with it. Renewed while the worker runs.
LEASE_TIME = TIMEOUT + DWELL_TIME + 30
# A worker that takes longer hangs. The limits of all commands, of the answer from
# storage, of closing the browser, and of 4 attempts to start it in 6 steps, plus 30
# minutes for the rest.
MAX_VISIT_TIME = (10 + TIMEOUT + 30 + 75 + 30) + 300 + 60 + 4 * (6 * 120 + 60) + 1800

# Loads the default manager params
# We can't use more than one browser per instance because the job management
# code below requires blocking commands. For more context see:
# https://github.com/openwpm/OpenWPM/issues/470
NUM_BROWSERS = 1
manager_params = ManagerParams(num_browsers=NUM_BROWSERS)
browser_params = [BrowserParams() for _ in range(NUM_BROWSERS)]

# Browser configuration
for i in range(NUM_BROWSERS):
    browser_params[i].display_mode = DISPLAY_MODE
    browser_params[i].http_instrument = HTTP_INSTRUMENT
    browser_params[i].storage_instrument = STORAGE_INSTRUMENT
    browser_params[i].navigation_instrument = NAVIGATION_INSTRUMENT
    browser_params[i].callstack_instrument = CALLSTACK_INSTRUMENT
    browser_params[i].js_instrument = JS_INSTRUMENT
    browser_params[i].js_instrument_settings = JS_INSTRUMENT_SETTINGS
    if SAVE_CONTENT == "1":
        browser_params[i].save_content = True
    elif SAVE_CONTENT == "0":
        browser_params[i].save_content = False
    else:
        browser_params[i].save_content = SAVE_CONTENT
    if PREFS:
        browser_params[i].prefs = json.loads(PREFS)

# Manager configuration
manager_params.data_directory = Path.home() / "Desktop" / CRAWL_DIRECTORY
manager_params.log_path = manager_params.data_directory / "openwpm.log"

structured: StructuredStorageProvider
unstructured: UnstructuredStorageProvider
if USE_S3:
    structured = S3StructuredProvider(
        bucket_name=S3_BUCKET,
        base_path=CRAWL_DIRECTORY,
        endpoint_url=S3_ENDPOINT,
    )
    unstructured = S3UnstructuredProvider(
        bucket_name=S3_BUCKET,
        base_path=CRAWL_DIRECTORY + "/data",
        endpoint_url=S3_ENDPOINT,
    )
else:
    structured = GcsStructuredProvider(
        project=GCP_PROJECT,
        bucket_name=GCS_BUCKET,
        base_path=CRAWL_DIRECTORY,
        token=AUTH_TOKEN,
    )
    unstructured = GcsUnstructuredProvider(
        project=GCP_PROJECT,
        bucket_name=GCS_BUCKET,
        base_path=CRAWL_DIRECTORY + "/data",
        token=AUTH_TOKEN,
    )
# Instantiates the measurement platform
# Commands time out by default after 60 seconds
manager = TaskManager(
    manager_params,
    browser_params,
    structured,
    unstructured,
    logger_kwargs=LOGGER_SETTINGS,
)

# At this point, Sentry should be initiated
if SENTRY_DSN:
    # Add crawler.py-specific context
    scope = sentry_sdk.get_isolation_scope()
    # tags generate breakdown charts and search filters
    scope.set_tag("CRAWL_DIRECTORY", CRAWL_DIRECTORY)
    scope.set_tag("S3_BUCKET" if USE_S3 else "GCS_BUCKET", BUCKET)
    scope.set_tag("DISPLAY_MODE", DISPLAY_MODE)
    scope.set_tag("HTTP_INSTRUMENT", HTTP_INSTRUMENT)
    scope.set_tag("STORAGE_INSTRUMENT", STORAGE_INSTRUMENT)
    scope.set_tag("NAVIGATION_INSTRUMENT", NAVIGATION_INSTRUMENT)
    scope.set_tag("JS_INSTRUMENT", JS_INSTRUMENT)
    scope.set_tag("JS_INSTRUMENT_SETTINGS", JS_INSTRUMENT_SETTINGS)
    scope.set_tag("CALLSTACK_INSTRUMENT", CALLSTACK_INSTRUMENT)
    scope.set_tag("SAVE_CONTENT", SAVE_CONTENT)
    scope.set_tag("DWELL_TIME", DWELL_TIME)
    scope.set_tag("TIMEOUT", TIMEOUT)
    scope.set_tag("MAX_JOB_RETRIES", MAX_JOB_RETRIES)
    scope.set_tag("CRAWL_REFERENCE", "%s/%s" % (BUCKET, CRAWL_DIRECTORY))
    # context adds addition information that may be of interest
    if PREFS:
        scope.set_context("PREFS", json.loads(PREFS))
    scope.set_context(
        "crawl_config",
        {
            "REDIS_QUEUE_NAME": REDIS_QUEUE_NAME,
        },
    )
    # Send a sentry error message (temporarily - to easily be able
    # to compare error frequencies to crawl worker instance count)
    sentry_sdk.capture_message("Crawl worker started")

queue_logger = logging.getLogger("rediswq")
queue_logger.setLevel(manager.logger.level)
for handler in manager.logger.handlers:
    queue_logger.addHandler(handler)
job_queue = RedisWQ(name=REDIS_QUEUE_NAME, host=REDIS_HOST, max_retries=MAX_JOB_RETRIES)

unsaved_jobs: List[bytes] = list()
unsaved_jobs_lock = Lock()
# Their data is saved, but Redis failed when they were to leave the queue. Still in
# unsaved_jobs, so that their leases are renewed.
uncompleted_jobs: List[bytes] = list()

shutting_down = False
crawl_finished = Event()


def on_shutdown(signum: int, _: Optional[FrameType]) -> None:
    global shutting_down
    if shutting_down or manager.closing:
        return
    shutting_down = True
    # Closing the manager in here could deadlock on a lock that the
    # interrupted code holds, so unwind the stack first.
    sys.exit(f"Got interrupted by {signal.Signals(signum).name}, shutting down")


def get_job_completion_callback(
    logger: logging.Logger,
    unsaved_jobs_lock: Lock,
    job_queue: RedisWQ,
    job: bytes,
) -> Callable[[bool], None]:
    def callback(success: bool) -> None:
        with unsaved_jobs_lock:
            if success:
                logger.info("Job %r is done", job)
                try:
                    job_queue.complete(job)
                except redis.RedisError:
                    logger.error("Cannot complete %r yet", job, exc_info=True)
                    uncompleted_jobs.append(job)
                    return
            else:
                logger.warning("Job %r got interrupted", job)
            unsaved_jobs.remove(job)

    return callback


def renew_leases() -> None:
    """Keeps other workers from repeating a visit until its data is saved"""
    hangs = False
    started = time.monotonic()
    while True:
        # A failed round can take a minute. The minimum leaves the lock to others.
        elapsed = time.monotonic() - started
        if crawl_finished.wait(max(LEASE_TIME / 4 - elapsed, LEASE_TIME / 20)):
            return
        started = time.monotonic()
        reported = hangs
        # Without unsaved jobs, it only waits for other workers
        hangs = bool(unsaved_jobs) and (
            time.monotonic() - last_progress > MAX_VISIT_TIME
        )
        if hangs:
            if not reported:
                manager.logger.error("Crawler hangs, not renewing: %s", unsaved_jobs)
            continue
        with unsaved_jobs_lock:
            manager.logger.debug("Currently unfinished jobs are: %s", unsaved_jobs)
            try:
                for unsaved_job in unsaved_jobs:
                    if not job_queue.renew_lease(unsaved_job, LEASE_TIME):
                        manager.logger.error("Unsaved job: %s timed out", unsaved_job)
                # Last, as an error ends the round
                while uncompleted_jobs:
                    job_queue.complete(uncompleted_jobs[0])
                    unsaved_jobs.remove(uncompleted_jobs.pop(0))
            except redis.RedisError:
                # Not the next job at once: each can take a minute, with the lock held
                manager.logger.error("Cannot update the queue", exc_info=True)


def stop_lease_renewal() -> None:
    crawl_finished.set()
    if lease_renewal.is_alive():  # A signal may have come before the start
        lease_renewal.join()


try:
    for sig in [signal.SIGTERM, signal.SIGINT]:
        signal.signal(sig, on_shutdown)

    manager.logger.info("Worker with sessionID: %s" % job_queue.sessionID())
    manager.logger.info("Initial queue state: empty=%s" % job_queue.empty())

    last_progress = time.monotonic()
    lease_renewal = Thread(target=renew_leases, name="Lease-Renewal", daemon=True)
    # A thread that writes while the interpreter shuts down can abort it. Not before
    # exit, as the manager has to be closed first, also if the crawl is aborted.
    atexit.register(stop_lease_renewal)
    lease_renewal.start()

    # Crawl sites specified in job queue until empty
    while not job_queue.empty():
        job_queue.check_expired_leases()
        job = job_queue.lease(lease_secs=LEASE_TIME)
        if job is None:
            manager.logger.info("Waiting for work")
            time.sleep(5)
            continue

        last_progress = time.monotonic()
        unsaved_jobs.append(job)
        retry_number = job_queue.get_retry_number(job)
        site_rank, site = job.decode("utf-8").split(",", 1)
        if "://" not in site.split("?", 1)[0]:
            site = "http://" + site
        manager.logger.info("Visiting %s..." % site)
        callback = get_job_completion_callback(
            manager.logger, unsaved_jobs_lock, job_queue, job
        )
        command_sequence = CommandSequence(
            site,
            blocking=True,
            reset=True,
            retry_number=retry_number,
            callback=callback,
            site_rank=int(site_rank),
        )
        command_sequence.get(sleep=DWELL_TIME, timeout=TIMEOUT)
        manager.execute_command_sequence(command_sequence)
    manager.logger.info("Job queue finished, exiting.")
    shutting_down = True
except BaseException:
    shutting_down = True
    # An unclosed manager's threads would keep the process alive
    if not manager.closing:
        manager.logger.error("Crawl aborted, shutting down", exc_info=True)
        try:
            manager.close(relaxed=False)
        except Exception:
            manager.logger.error("Failed to shut down cleanly", exc_info=True)
    raise
manager.close()

if SENTRY_DSN:
    sentry_sdk.capture_message("Crawl worker finished")
