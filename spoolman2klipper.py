#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronise active Spoolman filament data into Klipper macro variables.

This is the service's entry point; the code lives in the s2k package.
"""

import logging
import sys

from s2k.config import PROGNAME, config_search_paths, load_config, parse_settings
from s2k.gcode import SPOOL_VARS_DEFAULT
from s2k.logs import configure_logging, parse_log_level, resolve_log_file
from s2k.service import Spoolman2Klipper

__all__ = ["SPOOL_VARS_DEFAULT", "Spoolman2Klipper", "main"]

# aiohttp 3.14 needs it, and so does current Moonraker. An update through
# Moonraker's update manager can bring this code to an older venv, where
# the dependencies then fail to install.
MIN_PYTHON = (3, 10)


def main() -> int:
    """Load the config, set up logging and run the service until stopped."""

    config, config_path, load_errors = load_config()
    settings, problems = parse_settings(config or {})
    log_file = resolve_log_file(settings.log_file)
    configure_logging(
        log_file,
        level=parse_log_level(settings.log_level) or logging.INFO,
        # Written at startup and at the top of each day's file, like
        # moonraker.log.
        header_info={
            "python": sys.version.split()[0],
            "config_file": config_path or "none (using defaults)",
            "moonraker_url": settings.moonraker_url,
            "spoolman_url": settings.spoolman_url,
            "klipper_macro": settings.klipper_macro,
            "log_file": log_file,
            "log_level": settings.log_level,
        },
    )
    for error in load_errors:
        logging.error("%s", error)
    if config is None:
        logging.warning(
            "No readable config file found (looked in %s); using defaults",
            ", ".join(config_search_paths()),
        )
    for problem in problems:
        logging.warning("%s", problem)
    if sys.version_info < MIN_PYTHON:
        logging.error(
            "%s needs Python %s or newer, but runs on Python %s. Remove the "
            "venv folder and run scripts/install-service.sh with a newer Python.",
            PROGNAME,
            ".".join(map(str, MIN_PYTHON)),
            sys.version.split()[0],
        )
        return 1

    logging.info(
        "Starting %s with Moonraker %s and Spoolman API %s; logging to %s",
        PROGNAME,
        settings.moonraker_url,
        settings.spoolman_url,
        log_file,
    )
    Spoolman2Klipper(settings).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
