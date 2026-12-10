"""Log levels that change while the service runs, from one SSM parameter (Phase 6 plan, Part A).

    <CRA_SECRET_PREFIX>/app/log-level     e.g. /team22-cra/app/log-level, a String parameter

Its value is JSON: a level for any logger names, and an end time, after which every level goes
back to normal (root at CRA_LOG_LEVEL, the rest inheriting from it):

    {"connectors.jenkins": "DEBUG", "until": "2026-12-12T05:00:00Z"}
    {"root": "WARNING", "until": "2026-12-12T05:00:00Z"}

`until` is required and at most 24 hours ahead, so a forgotten DEBUG can't fill the disk or log
more than it should for long. The service checks the parameter every minute. A value it can't use
is ignored, with one warning, and the levels already in place stay; no parameter means normal.

Set and clear it from a laptop signed in to AWS (the same checks run before anything is stored):

    python -m log_levels set connectors.jenkins=DEBUG --minutes 30
    python -m log_levels show
    python -m log_levels clear
"""
import argparse
import json
import logging
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import logging_setup
from secret_store import check_prefix

PARAMETER = "app/log-level"
CHECK_SECONDS = 60
MAX_HOURS = 24
MAX_LOGGERS = 20
_LOGGER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,9}")

log = logging.getLogger(__name__)


class InvalidSetting(ValueError):
    pass


@dataclass(frozen=True)
class Setting:
    levels: dict[str, str] = field(default_factory=dict)   # logger name ("root" for the root) -> level
    until: datetime | None = None


def parse(text: str, now: datetime) -> Setting:
    """The setting in a parameter value, or InvalidSetting saying what's wrong (safe to log)."""
    try:
        data = json.loads(text)
    except ValueError:
        raise InvalidSetting("the value isn't JSON") from None
    if not isinstance(data, dict):
        raise InvalidSetting("the value isn't a JSON object")
    data = dict(data)
    until_text = data.pop("until", None)
    if not isinstance(until_text, str):
        raise InvalidSetting('"until" is required, as a UTC time like 2026-12-12T05:00:00Z')
    try:
        until = datetime.strptime(until_text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise InvalidSetting('"until" must look like 2026-12-12T05:00:00Z') from None
    if until > now + timedelta(hours=MAX_HOURS):
        raise InvalidSetting(f'"until" is more than {MAX_HOURS} hours away')
    if not data or len(data) > MAX_LOGGERS:
        raise InvalidSetting(f"name between 1 and {MAX_LOGGERS} loggers")
    levels = {}
    for name, level in data.items():
        if not isinstance(name, str) or not (name == "root" or _LOGGER_NAME.fullmatch(name)):
            raise InvalidSetting("a logger name isn't valid")
        if not isinstance(level, str) or level.upper() not in logging_setup.LEVELS:
            raise InvalidSetting(f"{name}'s level must be one of {', '.join(logging_setup.LEVELS)}")
        levels[name] = level.upper()
    return Setting(levels, until)


class LogLevels:
    """Applies the parameter's levels, and puts everything back when they end or are removed.

    `read` returns the parameter's value, or None when there's no parameter. It may raise; a
    failed read changes nothing."""

    def __init__(self, read: Callable[[], str | None], baseline: str,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._read = read
        self._baseline = baseline
        self._clock = clock
        self._applied: Setting = Setting()
        self._bad_text: str | None = None   # a value already found unusable, and warned about
        self._read_failing = False          # warned that reads fail; warn again only once they work
        self._lock = threading.Lock()

    @property
    def applied(self) -> Setting:
        return self._applied

    def check(self) -> None:
        """Read the parameter once and apply what it says."""
        with self._lock:
            now = self._clock()
            # First, and whatever the read below brings: a setting past its end time is undone even
            # if the parameter can't be read or now holds a value we can't use
            ended = self._applied.until
            if ended is not None and now >= ended:
                self._apply(Setting(), f"the log-level setting ended at {ended:%Y-%m-%dT%H:%M:%SZ}")
            try:
                text = self._read()
            except Exception as error:  # a read can fail many ways (network, throttling, IAM)
                if not self._read_failing:
                    self._read_failing = True
                    log.warning("Couldn't read the log-level parameter (%s); keeping the current levels",
                                type(error).__name__)
                return
            if self._read_failing:
                self._read_failing = False
                log.warning("Reading the log-level parameter works again")
            if text is None:
                self._bad_text = None
                self._apply(Setting(), "no log-level parameter")
                return
            if text == self._bad_text:
                return
            try:
                setting = parse(text, now)
            except InvalidSetting as problem:
                self._bad_text = text
                log.warning("Ignoring the log-level parameter: %s; keeping the current levels", problem)
                return
            self._bad_text = None
            if setting.until is not None and now >= setting.until:
                self._apply(Setting(), f"the log-level setting ended at {setting.until:%Y-%m-%dT%H:%M:%SZ}")
            else:
                self._apply(setting, "the log-level parameter changed")

    def _apply(self, setting: Setting, reason: str) -> None:
        if setting == self._applied:
            return
        for name in self._applied.levels:
            if name != "root":
                logging.getLogger(name).setLevel(logging.NOTSET)
        logging.getLogger().setLevel(self._baseline)
        for name, level in setting.levels.items():
            (logging.getLogger() if name == "root" else logging.getLogger(name)).setLevel(level)
        self._applied = setting
        # WARNING, so the change shows even when root has just been raised above INFO
        if setting.levels:
            log.warning("Log levels now %s until %s (%s)", json.dumps(setting.levels, sort_keys=True),
                        f"{setting.until:%Y-%m-%dT%H:%M:%SZ}", reason)
        else:
            log.warning("Log levels back to normal: root %s (%s)", self._baseline, reason)


def ssm_reader(prefix: str, region: str | None) -> Callable[[], str | None]:
    import boto3

    client = boto3.client("ssm", region_name=region)
    name = f"{check_prefix(prefix)}/{PARAMETER}"

    def read() -> str | None:
        try:
            return client.get_parameter(Name=name)["Parameter"]["Value"]
        except client.exceptions.ParameterNotFound:
            return None
    return read


def start(stop: threading.Event | None = None) -> LogLevels | None:
    """Check the parameter now and then every CHECK_SECONDS, in a background thread. Does nothing
    without CRA_SECRET_PREFIX (local runs and tests), or with CRA_LOCAL_SECRETS (no SSM)."""
    prefix = os.environ.get("CRA_SECRET_PREFIX")
    if not prefix or os.environ.get("CRA_LOCAL_SECRETS"):
        return None
    try:
        reader = ssm_reader(prefix, os.environ.get("AWS_REGION"))
    except Exception as error:  # a bad prefix or no boto3 must not stop the service
        log.warning("Runtime log levels are off (%s)", type(error).__name__)
        return None
    levels = LogLevels(reader, logging.getLevelName(logging.getLogger().level))
    stop = stop or threading.Event()

    def loop() -> None:
        while True:
            levels.check()
            if stop.wait(CHECK_SECONDS):
                return
    threading.Thread(target=loop, name="log-levels", daemon=True).start()
    return levels


# --- Command line, for people signed in to AWS ------------------------------------------------

def _parameter_name(prefix: str) -> str:
    return f"{check_prefix(prefix)}/{PARAMETER}"


def main(argv: list[str] | None = None, client: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m log_levels", description=__doc__.split("\n\n")[0])
    parser.add_argument("--prefix", default=os.environ.get("CRA_SECRET_PREFIX", "/team22-cra"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-2"))
    commands = parser.add_subparsers(dest="command", required=True)
    set_command = commands.add_parser("set", help="set levels, e.g. connectors.jenkins=DEBUG root=INFO")
    set_command.add_argument("levels", nargs="+", metavar="LOGGER=LEVEL")
    set_command.add_argument("--minutes", type=int, default=30, help="how long, at most 24 hours (default 30)")
    commands.add_parser("show", help="print the stored setting")
    commands.add_parser("clear", help="remove the setting, so every level goes back to normal")
    args = parser.parse_args(argv)

    if client is None:
        import boto3
        client = boto3.client("ssm", region_name=args.region)
    name = _parameter_name(args.prefix)

    if args.command == "show":
        try:
            print(client.get_parameter(Name=name)["Parameter"]["Value"])
        except client.exceptions.ParameterNotFound:
            print("(not set: normal levels)")
        return 0
    if args.command == "clear":
        try:
            client.delete_parameter(Name=name)
        except client.exceptions.ParameterNotFound:
            pass
        print(f"Cleared {name}; the server returns to normal levels within {CHECK_SECONDS} s")
        return 0

    if not 1 <= args.minutes <= MAX_HOURS * 60:
        print(f"Not stored: --minutes must be between 1 and {MAX_HOURS * 60}", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc).replace(microsecond=0)
    value: dict[str, str] = {}
    for item in args.levels:
        logger_name, _, level = item.partition("=")
        value[logger_name] = level
    value["until"] = f"{now + timedelta(minutes=args.minutes):%Y-%m-%dT%H:%M:%SZ}"
    text = json.dumps(value, sort_keys=True)
    try:
        parse(text, now)
    except InvalidSetting as problem:
        print(f"Not stored: {problem}", file=sys.stderr)
        return 2
    client.put_parameter(Name=name, Value=text, Type="String", Overwrite=True,
                         Description="Runtime log levels for the CRA service (log_levels.py)")
    print(f"Stored {name} = {text}\nThe server applies it within {CHECK_SECONDS} s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
