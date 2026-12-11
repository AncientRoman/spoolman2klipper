# SPDX-FileCopyrightText: 2026 BlueBell-XA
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
    """Run main() with a given config, without touching the real logging."""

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

    def run(loaded):
        monkeypatch.setattr(spoolman2klipper, "load_config", lambda: loaded)
        return spoolman2klipper.main(), headers[-1], FakeService.started[-1]

    return run


def test_main_starts_the_service_with_the_config(entry, caplog):
    loaded = (
        config(log_level="debug", log_file="/tmp/s2k-test.log", spoolman_ulr="typo"),
        "/home/pi/printer_data/config/spoolman2klipper.cfg",
        [],
    )
    with caplog.at_level(logging.INFO):
        code, (log_file, level, header), settings = entry(loaded)

    assert code == 0
    assert (log_file, level) == ("/tmp/s2k-test.log", logging.DEBUG)
    assert header["config_file"] == loaded[1]
    assert header["moonraker_url"] == "ws://moonraker.local/websocket"
    assert settings.spoolman_url == "http://spoolman.local/api"
    assert "Ignoring unknown setting 'spoolman_ulr'" in caplog.text


def test_main_without_a_config_file_uses_defaults(entry, caplog):
    loaded = (None, None, ["Failed to load config from /x.cfg: bad TOML"])
    with caplog.at_level(logging.INFO):
        code, (_, level, header), settings = entry(loaded)

    assert code == 0 and level == logging.INFO
    assert settings == Settings()
    assert header["config_file"] == "none (using defaults)"
    assert "Failed to load config from /x.cfg" in caplog.text
    assert "No readable config file found" in caplog.text


@pytest.mark.usefixtures("entry")
def test_main_refuses_an_unsupported_python(caplog, monkeypatch):
    monkeypatch.setattr(spoolman2klipper, "MIN_PYTHON", (99, 0))
    monkeypatch.setattr(
        spoolman2klipper, "load_config", lambda: (config(), "/x.cfg", [])
    )

    with caplog.at_level(logging.ERROR):
        code = spoolman2klipper.main()

    assert code == 1
    assert "needs Python 99.0 or newer" in caplog.text
    assert not FakeService.started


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
