"""Tests for storage vectors (profile cookies).

NOTE: These tests are very basic and should be expanded
on to check for completeness and correctness.
"""

from openwpm import command_sequence
from openwpm.utilities import db_utils

from .conftest import FullConfig, TaskManagerCreator
from .utilities import BASE_TEST_URL_DOMAIN, ServerUrls

expected_js_cookie = (
    "set",  # operation
    "explicit",  # change_cause
    0,  # is_http_only
    1,  # is_host_only
    0,  # is_session
    "%s" % BASE_TEST_URL_DOMAIN,  # host
    0,  # is_secure
    "test_cookie",  # key
    "/",  # path
    None,  # old_value
    "Test-0123456789",  # new_value
    "unspecified",  # same_site
)


def test_js_profile_cookies(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
) -> None:
    """Check that profile cookies set by JS are saved"""
    # Run the test crawl
    manager_params, browser_params = default_params
    for browser_param in browser_params:
        browser_param.storage_instrument = True
    manager, db = task_manager_creator((manager_params, browser_params))
    url = server.base + "/js_cookie.html"
    cs = command_sequence.CommandSequence(url)
    cs.get(sleep=3, timeout=120)
    manager.execute_command_sequence(cs)
    manager.close()
    # Check that the JS cookie we stored is recorded
    qry_res = db_utils.query_db(
        db,
        (
            "SELECT operation, change_cause, is_http_only, "
            "is_host_only, is_session, host, is_secure, key, path, "
            "old_value, new_value, same_site FROM storage_changes "
            "WHERE storage_type = 'cookie'"
        ),
        as_tuple=True,
    )
    assert len(qry_res) == 1  # we store only one cookie
    cookies = qry_res[0]  # take the first cookie
    # compare URL, domain, name, value, origin, path
    assert cookies == expected_js_cookie
