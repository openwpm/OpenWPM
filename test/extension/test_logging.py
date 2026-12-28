from openwpm.utilities import db_utils


def test_extension_logging(task_manager_creator, default_params, tmp_path):
    test_msg = "This is a test message from the extension"
    log_path = tmp_path / "openwpm.log"
    manager_params, browser_params = default_params
    manager_params.log_path = log_path
    for browser_param in browser_params:
        browser_param.custom_params["pre_instrumentation_code"] = f"""
            // Weird name needed due to webpack name mangling
            loggingDB.logWarn("{test_msg}"); 
        """

    task_manager, _ = task_manager_creator((manager_params, browser_params))
    task_manager.close()
    log_list = []
    with open(log_path, "r") as log_file:
        for log_line in log_file:
            if test_msg in log_line:
                log_list.append(log_line)
    # We expect to see it once when printing the config and once when printing the log message
    assert len(log_list) == 2 * manager_params.num_browsers


def test_failure_of_the_cookie_listener_is_logged(
    task_manager_creator, default_params, server
):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].storage_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = """
        const { onChanged } = browser.cookies;
        const addListener = onChanged.addListener.bind(onChanged);
        onChanged.addListener = (listener) =>
          addListener((changeInfo) => listener({ ...changeInfo, cookie: null }));
        """
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    manager.get(f"{server.base}/simple_a.html", sleep=1)
    manager.close()

    assert not db_utils.any_command_failed(db)
    assert "cookies.onChanged handler failed" in manager_params.log_path.read_text()
