# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reading and validating spoolman2klipper.cfg."""

import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import toml

PROGNAME = "spoolman2klipper"
CFG_FILE = PROGNAME + ".cfg"
# Moonraker's config folder by default. The installer passes the real one,
# as Moonraker reports it, with --config-dir.
DEFAULT_CONFIG_DIR = "~/printer_data/config"
LOG_LEVEL_NAMES = ("debug", "info", "warning", "error")
# A macro name is one word in G-code; anything else would break MACRO=.
_MACRO_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class Settings:  # pylint: disable=too-many-instance-attributes
    """The service settings, with the documented defaults."""

    moonraker_url: str = "ws://localhost:7125/websocket"
    spoolman_url: str = "http://localhost:7912/api"
    klipper_macro: str = "SPOOLMAN"
    reconnect_delay: float = 2.0
    request_timeout: float = 5.0
    # How long to wait for Klipper to run one update. Klipper queues commands
    # behind long-running ones (e.g. heating in a start macro), so this is
    # deliberately generous; it only stops a lost request from blocking later
    # updates forever.
    gcode_timeout: float = 300.0
    log_file: Optional[str] = None
    log_level: str = "info"


# Each validator returns the setting's value or raises ValueError saying what
# was expected.


def _url(*schemes: str) -> Callable[[Any], str]:
    def validate(value: Any) -> str:
        expected = f"expected a {' or '.join(schemes)} URL"
        if not isinstance(value, str):
            raise ValueError(expected)
        url = value.strip().rstrip("/")
        try:
            parts = urlsplit(url)
            parts.port  # pylint: disable=pointless-statement  # validates the port
        except ValueError as exc:
            raise ValueError(expected) from exc
        if parts.scheme not in schemes or not parts.hostname:
            raise ValueError(expected)
        if parts.query or parts.fragment:
            raise ValueError(f"{expected} without ? or #")
        return url

    return validate


def _macro_name(value: Any) -> str:
    if isinstance(value, str) and _MACRO_NAME.match(value.strip()):
        return value.strip()
    raise ValueError("expected a single macro name")


def _number(minimum: float) -> Callable[[Any], float]:
    def validate(value: Any) -> float:
        number: Optional[float] = None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
        elif isinstance(value, str):
            try:
                number = float(value)
            except ValueError:
                number = None
        # Also rejects nan, since every comparison with it is false.
        if number is not None and minimum <= number < float("inf"):
            return number
        raise ValueError(f"expected a number of at least {minimum:g}")

    return validate


def _path(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ValueError("expected a file path")


def _log_level(value: Any) -> str:
    if isinstance(value, str) and value.strip().lower() in LOG_LEVEL_NAMES:
        return value.strip().lower()
    raise ValueError(f"expected one of {', '.join(LOG_LEVEL_NAMES)}")


_VALIDATORS: Dict[str, Callable[[Any], Any]] = {
    # aiohttp opens a websocket from an http URL too.
    "moonraker_url": _url("ws", "wss", "http", "https"),
    "spoolman_url": _url("http", "https"),
    "klipper_macro": _macro_name,
    # 0 would reconnect in a tight loop while Moonraker or Spoolman is down.
    "reconnect_delay": _number(0.1),
    "request_timeout": _number(0.1),
    "gcode_timeout": _number(0.1),
    "log_file": _path,
    "log_level": _log_level,
}


def _describe_default(value: Any) -> str:
    if value is None:
        return "the default"
    return repr(value)


def parse_settings(config: Mapping[str, Any]) -> Tuple[Settings, List[str]]:
    """Build Settings from the parsed config file.

    Missing or invalid values fall back to their defaults, so a typo never
    stops the service. Returns the settings and a list of problems to log.
    """

    problems: List[str] = []
    section = config.get(PROGNAME)
    if section is None:
        if config:
            problems.append(f"No [{PROGNAME}] section in the config; using defaults")
        section = {}
    elif not isinstance(section, dict):
        problems.append(f"[{PROGNAME}] must be a section; using defaults")
        section = {}

    defaults = Settings()
    values: Dict[str, Any] = {}
    for key, value in section.items():
        validate = _VALIDATORS.get(key)
        if validate is None:
            problems.append(f"Ignoring unknown setting {key!r}")
            continue
        try:
            values[key] = validate(value)
        except ValueError as exc:
            problems.append(
                f"Invalid {key} {value!r} ({exc}); using "
                f"{_describe_default(getattr(defaults, key))}"
            )
    return Settings(**values), problems


def config_file_path(config_dir: Optional[str] = None) -> str:
    """The config file in config_dir, or in the default config folder."""

    return os.path.join(os.path.expanduser(config_dir or DEFAULT_CONFIG_DIR), CFG_FILE)


def load_config(path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Load the config file at path.

    Returns the parsed config, or None if there is no readable file, and an
    error if the file exists but couldn't be read, to log once logging is up.
    """

    if not os.path.exists(path):
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as file_pointer:
            return toml.load(file_pointer), None
    except (OSError, toml.TomlDecodeError) as exc:
        return None, f"Failed to load config from {path}: {exc}"
