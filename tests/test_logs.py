# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the log file."""

# pylint: disable=missing-function-docstring

import io
import logging
import logging.handlers
import re

import pytest

from s2k import logs
from s2k.logs import (
    QUIET_LIBRARY_LOGGERS,
    RolloverFileHandler,
    configure_logging,
    parse_log_level,
    resolve_log_file,
)


@pytest.fixture(name="isolated_logging")
def fixture_isolated_logging():
    """Undo the root logger changes made by configure_logging()."""

    root_logger = logging.getLogger()
    saved_handlers, saved_level = root_logger.handlers[:], root_logger.level
    yield
    for handler in root_logger.handlers[:]:
        handler.close()
        root_logger.removeHandler(handler)
    root_logger.handlers[:] = saved_handlers
    root_logger.setLevel(saved_level)
    for name in QUIET_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)


def test_resolve_log_file_prefers_directory_with_existing_klipper_log(
    tmp_path, monkeypatch
):
    fake_home = tmp_path / "home"
    logs_dir = fake_home / "klipper_logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "moonraker.log").write_text("existing log\n", encoding="utf-8")

    def fake_expanduser(path):
        if path.startswith("~/"):
            return str(fake_home / path[2:])
        return path

    monkeypatch.setattr(logs.os.path, "expanduser", fake_expanduser)

    assert resolve_log_file() == str(logs_dir / "spoolman2klipper.log")
    assert resolve_log_file("/var/log/s2k.log") == "/var/log/s2k.log"


@pytest.mark.usefixtures("isolated_logging")
def test_configure_logging_writes_timestamped_log_file(tmp_path):
    log_file = tmp_path / "logs" / "spoolman2klipper.log"

    configure_logging(str(log_file), stderr=io.StringIO())
    logging.info("file logging smoke test")

    log_text = log_file.read_text(encoding="utf-8")
    assert "INFO file logging smoke test" in log_text
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", log_text)


@pytest.mark.usefixtures("isolated_logging")
def test_configure_logging_rotates_daily_like_moonraker_log(tmp_path):
    log_file = tmp_path / "spoolman2klipper.log"
    configure_logging(
        str(log_file), stderr=io.StringIO(), header_info={"moonraker_url": "ws://m"}
    )
    logging.info("first message")

    (handler,) = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.TimedRotatingFileHandler)
    ]
    # Same as moonraker.log: rotate at midnight, keep 2 days, no size limit.
    assert (handler.when, handler.backupCount) == ("MIDNIGHT", 2)
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"-{20} Log Start \| .+ -{20}", lines[0])
    assert lines[1].startswith("platform: ")
    assert lines[2] == "moonraker_url: ws://m"
    assert lines[3].endswith("INFO first message")


def test_rollover_starts_new_file_with_moonraker_style_header(tmp_path):
    log_file = tmp_path / "spoolman2klipper.log"
    handler = RolloverFileHandler(str(log_file), {"spoolman_url": "s"})
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.emit(logging.makeLogRecord({"msg": "yesterday", "levelname": "INFO"}))
    handler.doRollover()
    handler.emit(logging.makeLogRecord({"msg": "today", "levelname": "INFO"}))
    handler.close()

    (backup,) = [path for path in tmp_path.iterdir() if path != log_file]
    assert "yesterday" in backup.read_text(encoding="utf-8")
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"-{20} Log Start \| .+ -{20}", lines[0])
    assert lines[1].startswith("platform: ")
    assert lines[2:] == ["spoolman_url: s", "INFO today"]


@pytest.mark.parametrize(
    "value, expected",
    [("debug", logging.DEBUG), ("ERROR", logging.ERROR), ("verbose", None), (10, None)],
)
def test_parse_log_level(value, expected):
    assert parse_log_level(value) == expected


@pytest.mark.usefixtures("isolated_logging")
@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_library_debug_noise_stays_out_of_the_log(tmp_path, level):
    log_file = tmp_path / "spoolman2klipper.log"
    configure_logging(str(log_file), stderr=io.StringIO(), level=level)

    logging.debug("our own detail")
    logging.getLogger("aiohttp").debug("library debug noise")

    log_text = log_file.read_text(encoding="utf-8")
    assert ("our own detail" in log_text) is (level == logging.DEBUG)
    assert "library debug noise" not in log_text  # libraries stay at INFO
