# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for reading spoolman2klipper.cfg."""

# pylint: disable=missing-function-docstring

import pathlib

import pytest

from s2k.config import Settings, load_config, parse_settings

REPO = pathlib.Path(__file__).resolve().parent.parent


def test_shipped_config_file_parses_without_problems():
    config, path, errors = load_config_from(REPO / "spoolman2klipper.cfg")

    settings, problems = parse_settings(config)

    assert (path, errors, problems) == (str(REPO / "spoolman2klipper.cfg"), [], [])
    assert settings == Settings()


def test_empty_config_uses_documented_defaults():
    settings, problems = parse_settings({})

    assert not problems
    assert settings.moonraker_url == "ws://localhost:7125/websocket"
    assert settings.spoolman_url == "http://localhost:7912/api"
    assert settings.klipper_macro == "SPOOLMAN"
    assert settings.sync_on_connect is True
    assert (settings.reconnect_delay, settings.request_timeout) == (2.0, 5.0)
    assert settings.gcode_timeout == 300.0
    assert (settings.log_file, settings.log_level) == (None, "info")


def test_valid_settings_are_used():
    settings, problems = parse_settings(
        {
            "spoolman2klipper": {
                "moonraker_url": "ws://printer:7125/websocket/",
                "spoolman_url": "http://spoolman:7912/api/",
                "klipper_macro": "FILAMENT",
                "sync_on_connect": False,
                "reconnect_delay": 0.5,
                "request_timeout": "2.5",
                "gcode_timeout": 60,
                "log_file": "~/logs/s2k.log",
                "log_level": "DEBUG",
            }
        }
    )

    assert not problems
    assert settings == Settings(
        moonraker_url="ws://printer:7125/websocket",
        spoolman_url="http://spoolman:7912/api",
        klipper_macro="FILAMENT",
        sync_on_connect=False,
        reconnect_delay=0.5,
        request_timeout=2.5,
        gcode_timeout=60.0,
        log_file="~/logs/s2k.log",
        log_level="debug",
    )


@pytest.mark.parametrize(
    "key, value",
    [
        ("moonraker_url", ""),
        ("moonraker_url", "not-a-url"),
        ("moonraker_url", "ftp://printer/websocket"),
        ("moonraker_url", "ws://"),
        ("moonraker_url", "ws://printer:99999/websocket"),
        ("moonraker_url", "ws://printer/websocket?token=1"),
        ("spoolman_url", 7912),
        ("spoolman_url", "localhost:7912/api"),
        ("spoolman_url", "ws://spoolman:7912/api"),
        ("klipper_macro", "MY MACRO"),
        ("klipper_macro", "SPOOLMAN;M112"),
        ("sync_on_connect", "yes"),
        ("reconnect_delay", -1),
        ("reconnect_delay", 0),
        ("request_timeout", 0),
        ("request_timeout", "soon"),
        ("gcode_timeout", True),
        ("gcode_timeout", float("nan")),
        ("gcode_timeout", float("inf")),
        ("log_file", ""),
        ("log_level", "verbose"),
    ],
)
def test_invalid_value_falls_back_to_its_default(key, value):
    settings, problems = parse_settings({"spoolman2klipper": {key: value}})

    assert settings == Settings()
    assert len(problems) == 1 and key in problems[0]


def test_moonraker_url_may_use_http():
    settings, problems = parse_settings(
        {"spoolman2klipper": {"moonraker_url": "http://printer:7125/websocket"}}
    )

    assert not problems
    assert settings.moonraker_url == "http://printer:7125/websocket"


def test_unknown_settings_and_missing_section_are_reported():
    _, problems = parse_settings({"spoolman2klipper": {"spoolman_ulr": "x"}})
    assert problems == ["Ignoring unknown setting 'spoolman_ulr'"]

    settings, problems = parse_settings({"spoolman": {"url": "x"}})
    assert settings == Settings()
    assert problems == ["No [spoolman2klipper] section in the config; using defaults"]


def load_config_from(*paths, monkeypatch=None):
    """Run load_config() with the given search paths."""

    patcher = monkeypatch or pytest.MonkeyPatch()
    try:
        patcher.setattr(
            "s2k.config.config_search_paths", lambda: [str(path) for path in paths]
        )
        return load_config()
    finally:
        if monkeypatch is None:
            patcher.undo()


def test_load_config_skips_invalid_toml_and_uses_next_file(tmp_path):
    broken = tmp_path / "broken.cfg"
    broken.write_text('invalid = "unterminated', encoding="utf-8")
    good = tmp_path / "good.cfg"
    good.write_text("[spoolman2klipper]\nspoolman_url = 'http://s'\n", encoding="utf-8")

    config, path, errors = load_config_from(tmp_path / "absent.cfg", broken, good)

    assert config == {"spoolman2klipper": {"spoolman_url": "http://s"}}
    assert path == str(good)
    assert len(errors) == 1 and str(broken) in errors[0]


def test_load_config_skips_unreadable_file(tmp_path):
    directory = tmp_path / "a directory.cfg"
    directory.mkdir()
    good = tmp_path / "good.cfg"
    good.write_text("[spoolman2klipper]\n", encoding="utf-8")

    config, path, errors = load_config_from(directory, good)

    assert (config, path) == ({"spoolman2klipper": {}}, str(good))
    assert len(errors) == 1


def test_load_config_without_any_file_returns_none(tmp_path):
    assert load_config_from(tmp_path / "absent.cfg") == (None, None, [])
