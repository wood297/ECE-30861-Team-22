import json
import logging
import threading
from datetime import datetime, timedelta, timezone

import boto3
import pytest

import log_levels
from log_levels import InvalidSetting, LogLevels, parse
from test_tenant_store import aws_env  # noqa: F401  # a fixture (same import path as the other tests, for mypy)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
PREFIX = "/team22-cra-test"
NAME = f"{PREFIX}/app/log-level"


def value(minutes=30, **levels):
    return json.dumps({**levels, "until": f"{NOW + timedelta(minutes=minutes):%Y-%m-%dT%H:%M:%SZ}"})


@pytest.fixture(autouse=True)
def restore_levels():
    names = ["connectors.jenkins", "connectors.github", "artifact_pipeline"]
    saved = {name: logging.getLogger(name).level for name in names}
    root = logging.getLogger().level
    logging.getLogger().setLevel(logging.INFO)
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)
    logging.getLogger().setLevel(root)


class Parameter:
    """A stand-in for SSM: a value, None for no parameter, or an exception to raise."""

    def __init__(self, current=None):
        self.current = current

    def __call__(self):
        if isinstance(self.current, Exception):
            raise self.current
        return self.current


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def make(current=None):
    parameter, clock = Parameter(current), Clock()
    return LogLevels(parameter, "INFO", clock), parameter, clock


def level(name):
    return logging.getLogger(name).getEffectiveLevel()


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "log_levels" and r.levelno == logging.WARNING]


# --- Reading a value ---

def test_a_value_names_loggers_levels_and_an_end_time():
    setting = parse(value(**{"connectors.jenkins": "debug", "root": "WARNING"}), NOW)
    assert setting.levels == {"connectors.jenkins": "DEBUG", "root": "WARNING"}
    assert setting.until == NOW + timedelta(minutes=30)


@pytest.mark.parametrize("text, problem", [
    ("not json", "isn't JSON"),
    ('["DEBUG"]', "isn't a JSON object"),
    ('{"connectors.jenkins": "DEBUG"}', '"until" is required'),
    ('{"connectors.jenkins": "DEBUG", "until": "tomorrow"}', '"until" must look like'),
    (value(minutes=25 * 60, root="DEBUG"), "more than 24 hours"),
    (value(), "between 1 and 20 loggers"),
    (value(**{f"logger{i}": "INFO" for i in range(21)}), "between 1 and 20 loggers"),
    (value(**{"connectors.jenkins": "LOUD"}), "level must be one of"),
    (value(**{"connectors..jenkins": "DEBUG"}), "logger name isn't valid"),
    (value(**{"x" * 5 + " y": "DEBUG"}), "logger name isn't valid"),
])
def test_unusable_values_say_why(text, problem):
    with pytest.raises(InvalidSetting, match=problem):
        parse(text, NOW)


# --- Applying it ---

def test_one_logger_goes_to_debug_and_nothing_else_changes():
    levels, _, _ = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    assert level("connectors.jenkins") == logging.DEBUG
    assert level("connectors.github") == logging.INFO and level("") == logging.INFO


def test_levels_go_back_to_normal_when_the_end_time_passes(caplog):
    levels, _, clock = make(value(**{"connectors.jenkins": "DEBUG", "root": "WARNING"}))
    levels.check()
    assert level("artifact_pipeline") == logging.WARNING
    clock.now = NOW + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="log_levels"):
        levels.check()
        levels.check()
    assert level("connectors.jenkins") == logging.INFO and level("artifact_pipeline") == logging.INFO
    assert sum("back to normal" in m and "ended at" in m for m in warnings(caplog)) == 1


def test_removing_the_parameter_puts_everything_back():
    levels, parameter, _ = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    parameter.current = None
    levels.check()
    assert level("connectors.jenkins") == logging.INFO and levels.applied.levels == {}


def test_a_new_value_replaces_the_old_one_completely():
    levels, parameter, _ = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    parameter.current = value(**{"connectors.github": "DEBUG"})
    levels.check()
    assert level("connectors.jenkins") == logging.INFO and level("connectors.github") == logging.DEBUG


def test_a_bad_value_keeps_the_current_levels_and_warns_once(caplog):
    levels, parameter, _ = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    parameter.current = value(**{"connectors.jenkins": "LOUD"})
    with caplog.at_level(logging.WARNING, logger="log_levels"):
        for _ in range(3):
            levels.check()
    assert level("connectors.jenkins") == logging.DEBUG
    assert [m for m in warnings(caplog) if "Ignoring" in m] == [
        "Ignoring the log-level parameter: connectors.jenkins's level must be one of DEBUG, INFO, WARNING, "
        "ERROR; keeping the current levels"]


def test_a_failed_read_keeps_the_levels_and_warns_once_until_it_works(caplog):
    levels, parameter, _ = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    good = parameter.current
    parameter.current = ConnectionError("network down, token=SECRET")
    with caplog.at_level(logging.WARNING, logger="log_levels"):
        for _ in range(3):
            levels.check()
        parameter.current = good
        levels.check()
    assert level("connectors.jenkins") == logging.DEBUG
    messages = warnings(caplog)
    assert sum("Couldn't read" in m for m in messages) == 1
    assert "Reading the log-level parameter works again" in messages
    assert not any("SECRET" in m for m in messages)   # only the error's type is logged


def test_debug_still_ends_on_time_after_reads_failed_in_between():
    levels, parameter, clock = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    good = parameter.current
    parameter.current = TimeoutError()
    levels.check()
    parameter.current, clock.now = good, NOW + timedelta(hours=1)
    levels.check()
    assert level("connectors.jenkins") == logging.INFO


@pytest.mark.parametrize("then", ["not json", ConnectionError()])
def test_a_bad_value_or_failed_reads_cant_keep_debug_on_past_its_end_time(then, caplog):
    levels, parameter, clock = make(value(**{"connectors.jenkins": "DEBUG"}))
    levels.check()
    parameter.current = then
    levels.check()
    assert level("connectors.jenkins") == logging.DEBUG   # before the end time: kept
    clock.now = NOW + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="log_levels"):
        levels.check()
        levels.check()
    assert level("connectors.jenkins") == logging.INFO
    assert sum("ended at 2026-12-11T12:30:00Z" in m for m in warnings(caplog)) == 1


def test_debug_lines_really_appear_and_then_stop():
    levels, _, clock = make(value(**{"connectors.jenkins": "DEBUG"}))
    jenkins = logging.getLogger("connectors.jenkins")
    seen: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: seen.append(record.getMessage())  # type: ignore[method-assign]
    jenkins.addHandler(handler)
    try:
        jenkins.debug("before")
        levels.check()
        jenkins.debug("during")
        clock.now = NOW + timedelta(minutes=31)
        levels.check()
        jenkins.debug("after")
    finally:
        jenkins.removeHandler(handler)
    assert seen == ["during"]


# --- Starting it, and SSM ---

def test_nothing_starts_without_a_prefix_or_with_local_secrets(monkeypatch):
    monkeypatch.delenv("CRA_SECRET_PREFIX", raising=False)
    assert log_levels.start() is None
    monkeypatch.setenv("CRA_SECRET_PREFIX", PREFIX)
    monkeypatch.setenv("CRA_LOCAL_SECRETS", "/some/file.json")
    assert log_levels.start() is None


def test_start_checks_right_away_in_the_background(monkeypatch):
    monkeypatch.setenv("CRA_SECRET_PREFIX", PREFIX)
    monkeypatch.delenv("CRA_LOCAL_SECRETS", raising=False)
    applied = threading.Event()
    future = datetime.now(timezone.utc) + timedelta(minutes=5)

    def read():
        applied.set()
        return json.dumps({"connectors.jenkins": "DEBUG", "until": f"{future:%Y-%m-%dT%H:%M:%SZ}"})
    monkeypatch.setattr(log_levels, "ssm_reader", lambda prefix, region: read)
    stop = threading.Event()
    try:
        levels = log_levels.start(stop)
        assert levels is not None and applied.wait(5)
        for _ in range(50):
            if levels.applied.levels:
                break
            stop.wait(0.05)
        assert level("connectors.jenkins") == logging.DEBUG
    finally:
        stop.set()


def test_the_reader_gets_the_parameter_or_none(aws_env):  # noqa: F811
    read = log_levels.ssm_reader(PREFIX, "us-east-2")
    assert read() is None
    boto3.client("ssm", region_name="us-east-2").put_parameter(Name=NAME, Value="{}", Type="String")
    assert read() == "{}"


def test_the_command_line_sets_shows_and_clears(aws_env, capsys):  # noqa: F811
    client = boto3.client("ssm", region_name="us-east-2")
    args = ["--prefix", PREFIX]
    assert log_levels.main([*args, "set", "connectors.jenkins=DEBUG", "--minutes", "15"], client) == 0
    stored = json.loads(client.get_parameter(Name=NAME)["Parameter"]["Value"])
    until = datetime.strptime(stored.pop("until"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert stored == {"connectors.jenkins": "DEBUG"}
    assert timedelta(minutes=14) < until - datetime.now(timezone.utc) <= timedelta(minutes=15)
    log_levels.main([*args, "show"], client)
    assert '"connectors.jenkins": "DEBUG"' in capsys.readouterr().out
    assert log_levels.main([*args, "clear"], client) == 0
    log_levels.main([*args, "show"], client)
    assert "not set" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [["connectors.jenkins=LOUD"], ["root=DEBUG", "--minutes", "2000"],
                                   ["root=DEBUG", "--minutes", "0"]])
def test_the_command_line_stores_nothing_it_cant_use(aws_env, extra):  # noqa: F811
    client = boto3.client("ssm", region_name="us-east-2")
    assert log_levels.main(["--prefix", PREFIX, "set", *extra], client) == 2
    with pytest.raises(client.exceptions.ParameterNotFound):
        client.get_parameter(Name=NAME)
