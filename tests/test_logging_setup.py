import datetime
import io
import logging
import runpy
from pathlib import Path

import pytest
from gunicorn.config import Config
from gunicorn.glogging import Logger

import logging_setup

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def restore_root_logger():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def test_info_lines_carry_time_level_and_logger():
    out = io.StringIO()
    assert logging_setup.configure("INFO", out) == "INFO"
    logging.getLogger("artifact_pipeline").info("prd-88 v1.5-jenkins Test Logs: RETRIEVED")
    line = out.getvalue().strip()
    assert line.endswith("INFO artifact_pipeline: prd-88 v1.5-jenkins Test Logs: RETRIEVED")
    datetime.datetime.strptime(line.split()[0], "%Y-%m-%dT%H:%M:%SZ")


def test_configuring_twice_keeps_one_handler():
    out = io.StringIO()
    logging_setup.configure("INFO", out)
    logging_setup.configure("INFO", out)
    logging.getLogger("x").info("once")
    assert out.getvalue().count("once") == 1


def test_the_level_comes_from_the_environment(monkeypatch):
    out = io.StringIO()
    monkeypatch.setenv("CRA_LOG_LEVEL", "warning")
    assert logging_setup.configure(stream=out) == "WARNING"
    logging.getLogger("x").info("hidden")
    logging.getLogger("x").warning("shown")
    assert "hidden" not in out.getvalue() and "shown" in out.getvalue()


def test_an_unknown_level_falls_back_to_info_with_one_warning():
    out = io.StringIO()
    assert logging_setup.configure("LOUD", out) == "INFO"
    assert out.getvalue().count("Unknown log level 'LOUD'; using INFO") == 1


def access_line(script_name, path, query):
    """The line gunicorn would write for one request, using our gunicorn.conf.py."""
    settings = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    cfg = Config()
    cfg.set("accesslog", settings["accesslog"])
    cfg.set("access_log_format", settings["access_log_format"])
    # As gunicorn sees it after wsgi.py's dispatcher has moved the prefix into SCRIPT_NAME
    environ = {"REQUEST_METHOD": "GET", "SCRIPT_NAME": script_name, "PATH_INFO": path, "QUERY_STRING": query,
               "RAW_URI": f"{script_name}{path}?{query}", "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "127.0.0.1",
               "HTTP_REFERER": f"https://example.org{path}?{query}"}
    headers = [("X-FORWARDED-FOR", "203.0.113.7"), ("REFERER", environ["HTTP_REFERER"])]
    response = type("Response", (), {"status": "302 FOUND", "sent": 0, "headers": []})()
    request = type("Request", (), {"headers": headers})()
    atoms = Logger(cfg).atoms(response, request, environ, datetime.timedelta(milliseconds=42))
    return settings["access_log_format"] % atoms


def test_access_lines_leave_out_the_query_string_and_referer():
    line = access_line("/system", "/auth/callback", "code=SECRET-CODE&state=SECRET-STATE")
    assert line == '203.0.113.7 "GET /system/auth/callback" 302 0 42ms'
    assert "SECRET" not in line


def test_access_lines_keep_the_mount_prefix_so_system_and_tester_differ():
    assert '"GET /tester/health"' in access_line("/tester", "/health", "")
    assert '"GET /"' in access_line("", "/", "")


def test_the_config_turns_on_the_access_log_and_configures_workers():
    settings = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    assert settings["accesslog"] == "-"
    assert callable(settings["post_worker_init"])
