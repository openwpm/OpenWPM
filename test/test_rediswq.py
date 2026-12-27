from unittest import mock

import pytest

from openwpm.utilities.rediswq import RedisWQ


@pytest.mark.pyonly
def test_only_the_owner_renews_a_lease() -> None:
    leases: dict[str, bytes] = {}
    db = mock.Mock(get=leases.get)
    db.setex = lambda key, _, session: leases.update({key: session.encode()})
    with mock.patch("redis.Redis", return_value=db):
        owner, other = RedisWQ("queue"), RedisWQ("queue")
    key = owner._lease_key_prefix + owner._itemkey(b"job")
    assert not owner.renew_lease(b"job")
    db.setex(key, 60, owner.sessionID())
    assert owner.renew_lease(b"job")
    assert not other.renew_lease(b"job")
    assert leases[key] == owner.sessionID().encode()
