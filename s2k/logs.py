# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Moonraker-style rotating log file."""

import logging
import logging.handlers
import os
import platform
import sys
import time
from typing import Any, Dict, Optional, TextIO

LOG_FILE = "spoolman2klipper.log"
# Same retention as Moonraker's moonraker.log: daily rotation, 2 old files kept.
LOG_BACKUP_COUNT = 2
LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}
# Third-party loggers stay at INFO or above even in debug mode, so "debug"
# only adds this service's own detail (e.g. every Spoolman spool update).
QUIET_LIBRARY_LOGGERS = ("aiohttp", "asyncio", "jsonrpc_base", "jsonrpc_websocket")
LOG_MARKER_FILES = ("klippy.log", "moonraker.log", "crowsnest.log")
LOG_DIR_CANDIDATES = (
    "~/printer_data/logs",
    "~/klipper_logs",
    "~/logs",
)


def resolve_log_file(configured_log_file: Optional[str] = None) -> str:
    """Resolve the log file path into Klipper's visible log directory."""

    if configured_log_file:
        return os.path.expanduser(configured_log_file)

    for log_dir in LOG_DIR_CANDIDATES:
        expanded_dir = os.path.expanduser(log_dir)
        if any(
            os.path.exists(os.path.join(expanded_dir, marker_file))
            for marker_file in LOG_MARKER_FILES
        ):
            return os.path.join(expanded_dir, LOG_FILE)

    return os.path.join(os.path.expanduser(LOG_DIR_CANDIDATES[0]), LOG_FILE)


class RolloverFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Rotate the log the same way Moonraker rotates moonraker.log.

    The file rolls over at midnight and the last LOG_BACKUP_COUNT days are
    kept (as ``spoolman2klipper.log.YYYY-MM-DD``); there is no size limit.
    Like moonraker.log, a "Log Start" header with the platform and the
    service's settings is written at startup and at the top of every new
    file, so each day's file is self-contained.
    """

    def __init__(self, filename: str, header_info: Optional[Dict[str, Any]] = None):
        super().__init__(
            filename, when="midnight", backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
        self.header_info = dict(header_info or {})

    def doRollover(self) -> None:  # pylint: disable=invalid-name
        super().doRollover()
        self.write_header()

    def write_header(self) -> None:
        """Write Moonraker's style of log header straight to the file."""

        if self.stream is None:
            return
        strtime = time.asctime(time.gmtime())
        lines = [
            f"{'-' * 20} Log Start | {strtime} {'-' * 20}",
            f"platform: {platform.platform(terse=True)}",
        ]
        lines.extend(f"{key}: {value}" for key, value in self.header_info.items())
        self.stream.write("\n".join(lines) + "\n")
        self.flush()


def parse_log_level(value: Any) -> Optional[int]:
    """Map a log_level config value to a logging level, or None if invalid."""

    if not isinstance(value, str):
        return None
    return LOG_LEVELS.get(value.strip().lower())


def configure_logging(
    log_file: str,
    stderr: TextIO = sys.stderr,
    header_info: Optional[Dict[str, Any]] = None,
    level: int = logging.INFO,
) -> None:
    """Send timestamped logs to a printer-web-UI-visible file and stderr."""

    log_dir = os.path.dirname(log_file)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RolloverFileHandler(log_file, header_info)
    file_handler.setFormatter(formatter)
    file_handler.write_header()

    stream_handler = logging.StreamHandler(stderr)
    stream_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()
    root_logger.setLevel(level)
    for name in QUIET_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.INFO))
    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)
