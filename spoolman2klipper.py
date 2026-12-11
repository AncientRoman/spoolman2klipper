#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronise active Spoolman filament data into Klipper macro variables.

This is the service's entry point; the code lives in the s2k package.
"""

import argparse
import logging
import sys
from typing import Optional, Sequence

from s2k.config import (
    DEFAULT_CONFIG_DIR,
    PROGNAME,
    config_file_path,
    load_config,
    parse_settings,
)
from s2k.gcode import SPOOL_VARS_DEFAULT
from s2k.logs import (
    DEFAULT_LOG_DIR,
    configure_logging,
    parse_log_level,
    resolve_log_file,
)
from s2k.service import Spoolman2Klipper

__all__ = ["SPOOL_VARS_DEFAULT", "Spoolman2Klipper", "main"]

# aiohttp 3.14 needs it, and so does current Moonraker. An update through
# Moonraker's update manager can bring this code to an older venv, where
# the dependencies then fail to install.
MIN_PYTHON = (3, 10)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """The command line. The installer passes Moonraker's folders."""

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config-dir",
        metavar="DIR",
        help=f"folder with spoolman2klipper.cfg (default: {DEFAULT_CONFIG_DIR})",
    )
    parser.add_argument(
        "--log-dir",
        metavar="DIR",
        help=f"folder for spoolman2klipper.log (default: {DEFAULT_LOG_DIR})",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Load the config, set up logging and run the service until stopped."""

    args = parse_args(argv)
    config_path = config_file_path(args.config_dir)
    config, load_error = load_config(config_path)
    settings, problems = parse_settings(config or {})
    log_file = resolve_log_file(settings.log_file, args.log_dir)
    configure_logging(
        log_file,
        level=parse_log_level(settings.log_level) or logging.INFO,
        # Written at startup and at the top of each day's file, like
        # moonraker.log.
        header_info={
            "python": sys.version.split()[0],
            "config_file": (
                config_path if config is not None else f"{config_path} (not read)"
            ),
            "moonraker_url": settings.moonraker_url,
            "spoolman_url": settings.spoolman_url,
            "klipper_macro": settings.klipper_macro,
            "log_file": log_file,
            "log_level": settings.log_level,
        },
    )
    if load_error:
        logging.error("%s; using defaults", load_error)
    elif config is None:
        logging.warning("No config file at %s; using defaults", config_path)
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
