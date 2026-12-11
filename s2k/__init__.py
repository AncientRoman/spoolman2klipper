# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Building blocks of the spoolman2klipper Moonraker agent.

- ``config``: reading and validating spoolman2klipper.cfg
- ``logs``: the Moonraker-style rotating log file
- ``gcode``: the Klipper macro variables and how they are written as G-code
- ``spoolman``: the Spoolman HTTP API and spool event websocket
- ``moonraker``: the Moonraker JSON-RPC websocket
- ``service``: the agent itself, which keeps Klipper in step with Spoolman
"""
