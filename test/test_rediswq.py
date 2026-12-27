import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import redis

from openwpm.utilities.rediswq import RedisWQ

pytestmark = pytest.mark.pyonly

JOB = b"1,http://example.com"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[dict[str, Any]]:
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    command = f"redis-server --bind 127.0.0.1 --port {port} --dir".split()
    with subprocess.Popen(
        [*command, str(tmp_path), "--save", ""], stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stdout
            assert any("Ready to accept" in line for line in process.stdout)
            redis.Redis(port=port).rpush("queue", JOB)
            yield {"name": "queue", "port": port}
        finally:
            process.terminate()


def test_job_and_lease_are_taken_in_one_step(server: dict[str, Any]) -> None:
    worker, other = RedisWQ(**server), RedisWQ(**server)
    in_script = []
    with redis.Redis(port=server["port"]).monitor() as monitor:
        assert worker.lease() == JOB
        other.check_expired_leases()
        for command in monitor.listen():
            name = command["command"].split()[0]
            if command["client_type"] == "lua":
                in_script.append(name)
            elif name == "EXISTS":  # The last one of check_expired_leases()
                break
    assert in_script == ["RPOPLPUSH", "SETEX"]
    assert other.lease() is None


def test_only_the_owner_renews_a_lease(server: dict[str, Any]) -> None:
    owner, other = RedisWQ(**server), RedisWQ(**server)
    assert not owner.renew_lease(JOB)
    assert owner.lease(lease_secs=60) == JOB
    assert owner.renew_lease(JOB, lease_secs=1000)
    assert not other.renew_lease(JOB, lease_secs=5000)
    key = owner._lease_key(JOB)
    assert 60 < redis.Redis(port=server["port"]).ttl(key) <= 1000


def test_expired_job_can_be_leased_again(server: dict[str, Any]) -> None:
    worker, other = RedisWQ(**server), RedisWQ(**server)
    assert worker.lease() == JOB
    db = redis.Redis(port=server["port"])
    assert db.delete(worker._lease_key(JOB)) == 1
    other.check_expired_leases()
    assert other.lease() == JOB
    assert not worker.renew_lease(JOB)
    other.complete(JOB)
    assert other.empty()


def test_job_leased_after_the_check_stays_leased(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, slow = RedisWQ(**server), RedisWQ(**server)
    redis.Redis(port=server["port"]).rpoplpush("queue", "queue:processing")
    lease_exists = slow._lease_exists

    def lease_exists_before_worker_takes_it(job: bytes) -> Any:
        monkeypatch.undo()
        exists = lease_exists(job)
        worker.check_expired_leases()
        assert worker.lease() == JOB
        return exists

    monkeypatch.setattr(slow, "_lease_exists", lease_exists_before_worker_takes_it)
    slow.check_expired_leases()
    assert slow.lease() is None
    assert worker.renew_lease(JOB)


@pytest.mark.parametrize(
    "job",
    [
        "2,http://exämple.com/a b?c=%20&d=*[x]{y}".encode(),
        b"3,http://example.com/" + b"x" * 100_000,
        b"\x00\xff\r\n",
        b"",
    ],
    ids=["special", "long", "binary", "empty"],
)
def test_any_job_can_be_leased(server: dict[str, Any], job: bytes) -> None:
    worker, other = RedisWQ(**server), RedisWQ(**server)
    assert worker.lease() == JOB
    db = redis.Redis(port=server["port"])
    db.rpush("queue", job)
    assert worker.lease() == job
    other.check_expired_leases()
    assert other.lease() is None
    assert worker.renew_lease(job)
    worker.complete(job)
    worker.complete(JOB)
    assert other.empty() and db.keys() == []


def test_late_complete_keeps_the_lease_of_another_worker(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    late, other = RedisWQ(**server), RedisWQ(**server)
    assert late.lease() == JOB
    redis.Redis(port=server["port"]).delete(late._lease_key(JOB))
    other.check_expired_leases()
    leased = []
    lrem = late._db.lrem

    def lrem_before_other_leases(*args: Any) -> Any:
        removed = lrem(*args)
        leased.append(other.lease())
        return removed

    # Not called if the commands are sent as one transaction
    monkeypatch.setattr(late._db, "lrem", lrem_before_other_leases)
    late.complete(JOB)
    assert leased or other.lease() == JOB
    assert other.renew_lease(JOB)


def test_lease_is_found_with_any_encoding(server: dict[str, Any]) -> None:
    server = {**server, "name": "café", "encoding": "latin-1"}
    worker = RedisWQ(**server)
    redis.Redis(port=server["port"], encoding="latin-1").rpush("café", JOB)
    assert worker.lease() == JOB
    assert worker.renew_lease(JOB)
