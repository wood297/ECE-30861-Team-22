"""Logging for the deployed service: one line per message with its time, level and logger.

gunicorn.conf.py calls configure() in each worker, so tests and local runs keep Python's defaults.
Without it Python prints only warnings and errors, as bare text with no time or logger name.

    CRA_LOG_LEVEL   DEBUG, INFO (the default), WARNING or ERROR
"""
import logging
import os
import sys
import time

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_LEVEL = "INFO"
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


class _Handler(logging.StreamHandler):
    """Marks the handler this module added, so calling configure() again replaces it."""


def configure(level_name: str | None = None, stream=None) -> str:
    """Send every logger's messages at `level_name` (else CRA_LOG_LEVEL, else INFO) and above to
    `stream` (stderr by default). Returns the level in use. An unknown level falls back to INFO
    with one warning, so a typo in the settings never stops the service."""
    requested = (level_name if level_name is not None else os.environ.get("CRA_LOG_LEVEL", "")).strip().upper()
    level = requested if requested in LEVELS else DEFAULT_LEVEL

    handler = _Handler(stream if stream is not None else sys.stderr)
    formatter = logging.Formatter(FORMAT, DATE_FORMAT)
    formatter.converter = time.gmtime   # times in UTC, matching the server and CloudWatch
    handler.setFormatter(formatter)
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, _Handler)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)

    if requested and requested != level:
        logging.getLogger(__name__).warning("Unknown log level %r; using %s", requested[:20], level)
    return level
