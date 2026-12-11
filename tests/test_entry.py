# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the entry point and stopping the service."""

# pylint: disable=missing-function-docstring,protected-access,too-few-public-methods

import asyncio
import logging
import os
import signal
import sys

import pytest

import spoolman2klipper
from s2k.config import Settings
from s2k.service import Spoolman2Klipper
from tests.fakes import config


class FakeService:
    """Records the settings main() starts the service with."""

    started = []

    def __init__(self, settings):
        self.settings = settings

    def run(self):
        FakeService.started.append(self.settings)


@pytest.fixture(name="entry")
def fixture_entry(monkeypatch):
    """Run main() with a command line, without touching the real logging."""

    headers = []
    FakeService.started = []
    monkeypatch.setattr(spoolman2klipper, "Spoolman2Klipper", FakeService)
    monkeypatch.setattr(
        spoolman2klipper,
        "configure_logging",
        lambda log_file, level, header_info: headers.append(
            (log_file, level, header_info)
        ),
    )

    def run(*argv):
        code = spoolman2klipper.main(list(argv))
        started = FakeService.started[-1] if FakeService.started else None
        return code, headers[-1], started

    return run


def write_config(folder, text):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "spoolman2klipper.cfg"
    path.write_text("[spoolman2klipper]\n" + text, encoding="utf-8")
    return str(path)


def test_main_uses_the_folders_it_is_given(entry, tmp_path, caplog):
    config_dir, log_dir = tmp_path / "config", tmp_path / "logs"
    path = write_config(
        config_dir,
        'spoolman_url = "http://spoolman:7912/api"\nlog_level = "debug"\n'
        'spoolman_ulr = "typo"\n',
    )
    with caplog.at_level(logging.INFO):
        code, (log_file, level, header), settings = entry(
            "--config-dir", str(config_dir), "--log-dir", str(log_dir)
        )

    assert code == 0
    assert (log_file, level) == (str(log_dir / "spoolman2klipper.log"), logging.DEBUG)
    assert header["config_file"] == path
    assert settings.spoolman_url == "http://spoolman:7912/api"
    assert "Ignoring unknown setting 'spoolman_ulr'" in caplog.text


def test_log_file_setting_wins_over_log_dir(entry, tmp_path):
    config_dir = tmp_path / "config"
    write_config(config_dir, 'log_file = "/tmp/s2k-test.log"\n')

    _, (log_file, _, _), _ = entry(
        "--config-dir", str(config_dir), "--log-dir", str(tmp_path / "logs")
    )

    assert log_file == "/tmp/s2k-test.log"


def test_main_defaults_to_printer_data(entry, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))

    with caplog.at_level(logging.INFO):
        code, (log_file, level, header), settings = entry()

    expected_config = tmp_path / "printer_data" / "config" / "spoolman2klipper.cfg"
    assert code == 0 and level == logging.INFO and settings == Settings()
    assert log_file == str(tmp_path / "printer_data" / "logs" / "spoolman2klipper.log")
    assert header["config_file"] == f"{expected_config} (not read)"
    assert f"No config file at {expected_config}; using defaults" in caplog.text


def test_empty_config_file_counts_as_read(entry, tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    path = config_dir / "spoolman2klipper.cfg"
    path.write_text("", encoding="utf-8")

    _, (_, _, header), settings = entry("--config-dir", str(config_dir))

    assert header["config_file"] == str(path)
    assert settings == Settings()


def test_unreadable_config_is_reported_and_defaults_used(entry, tmp_path, caplog):
    config_dir = tmp_path / "config"
    write_config(config_dir, 'broken = "unterminated\n')

    with caplog.at_level(logging.ERROR):
        code, _, settings = entry("--config-dir", str(config_dir))

    assert code == 0 and settings == Settings()
    assert "Failed to load config from" in caplog.text


def test_main_refuses_an_unsupported_python(entry, tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(spoolman2klipper, "MIN_PYTHON", (99, 0))

    with caplog.at_level(logging.ERROR):
        code, _, started = entry("--config-dir", str(tmp_path))

    assert code == 1 and started is None
    assert "needs Python 99.0 or newer" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM handler there")
@pytest.mark.asyncio
async def test_sigterm_stops_the_service_cleanly(caplog, monkeypatch):
    service = Spoolman2Klipper(config())
    running = asyncio.Event()

    async def run_forever():
        running.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(service, "run_async", run_forever)
    stopping = asyncio.create_task(service._run_until_stopped())
    await running.wait()
    # Only send the signal once the service's handler replaced the default,
    # which would end the test run.
    assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL

    with caplog.at_level(logging.INFO):
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(stopping, 5)

    assert "Stopping spoolman2klipper" in caplog.text
