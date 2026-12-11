# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Klipper macro variables and how they are written as G-code."""

import math
import re
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple, Union

# Variables written for the active spool, with the values used when there is
# no spool data (no spool selected, the spool doesn't exist, or its lookup
# failed). The order is the order they are written in.
SPOOL_VARS_DEFAULT: Dict[str, Any] = {
    "spool_id": -1,
    "filament_name": "",
    "material": "",
    "vendor": "",
    "color": "",
    "extruder_temp": 0,
    "bed_temp": 0,
    "diameter": 0.0,
    "density": 0.0,
    "filament_weight": 0.0,
}

# Optional variable telling macros what the other variables mean. Klipper
# keeps the macro's configured default until the agent writes it, so with
# `variable_status: ""` an empty value means the agent has not updated the
# macro since Klipper started. (`"''"` would be the two-character string ''.)
STATUS_VARIABLE = "status"
# The variables hold the active spool's data.
STATUS_OK = "ok"
# No spool is selected, or the selected spool doesn't exist in Spoolman.
STATUS_NONE = "none"
# A spool is selected but its data couldn't be fetched from Spoolman; the
# variables hold the defaults while the lookup is retried.
STATUS_ERROR = "error"

ALL_VARIABLES = frozenset(SPOOL_VARS_DEFAULT) | {STATUS_VARIABLE}

# Characters that would break a quoted SET_GCODE_VARIABLE value, see
# sanitise_gcode_string().
_UNSAFE_CHARS = re.compile(r"['\"\\]")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def extract_spool_variables(spool: Mapping[str, Any]) -> Dict[str, Any]:
    """Flatten a Spoolman spool object into the spool macro variables."""

    filament = spool.get("filament")
    if not isinstance(filament, dict):
        filament = {}
    vendor = filament.get("vendor")
    if not isinstance(vendor, dict):
        vendor = {}

    defaults = SPOOL_VARS_DEFAULT
    return {
        "spool_id": spool.get("id", defaults["spool_id"]),
        "filament_name": filament.get("name") or defaults["filament_name"],
        "material": filament.get("material") or defaults["material"],
        "vendor": vendor.get("name") or defaults["vendor"],
        "color": filament.get("color_hex") or defaults["color"],
        "extruder_temp": filament.get("settings_extruder_temp")
        or defaults["extruder_temp"],
        "bed_temp": filament.get("settings_bed_temp") or defaults["bed_temp"],
        "diameter": filament.get("diameter") or defaults["diameter"],
        "density": filament.get("density") or defaults["density"],
        "filament_weight": filament.get("weight") or defaults["filament_weight"],
    }


def sanitise_gcode_string(value: str) -> str:
    r"""Make a string safe to embed in a quoted extended G-code parameter.

    Klipper splits the parameters with shlex and parses VALUE with
    ast.literal_eval. Quotes would end the value early, a backslash starts an
    escape that can be invalid (e.g. ``\x``) and make Klipper reject the
    command, and a line break would start a new command, so these are
    removed; other control characters become spaces. Everything else,
    including ``#``, ``;`` and ``*``, is fine inside the quoted value.
    """

    value = _UNSAFE_CHARS.sub("", value)
    return _CONTROL_CHARS.sub(" ", value)


def format_value(value: Any) -> str:
    """Format a value as the Python literal Klipper parses for VALUE=.

    Numbers are written as numbers. Everything else is written as a string,
    so an unexpected value from Spoolman can never produce a command Klipper
    rejects.
    """

    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # Klipper can't parse inf or nan as a literal.
        return repr(value) if math.isfinite(value) else "0.0"
    text = value if isinstance(value, str) else str(value)
    return f"\"'{sanitise_gcode_string(text)}'\""


def format_set_variable(macro: str, variable: str, value: Any) -> str:
    """Build the SET_GCODE_VARIABLE command for one macro variable."""

    return (
        f"SET_GCODE_VARIABLE MACRO={macro} VARIABLE={variable} "
        f"VALUE={format_value(value)}"
    )


def build_script(macro: str, values: Iterable[Tuple[str, Any]]) -> str:
    """Build one script setting several variables.

    Klipper runs a whole script while holding its G-code lock, so no macro
    can run in between and see some variables updated and others not.
    """

    return "\n".join(format_set_variable(macro, name, value) for name, value in values)


def normalize_macro_variable_name(variable_name: str) -> str:
    """Convert Klipper storage keys into SET_GCODE_VARIABLE names."""

    if variable_name.startswith("variable_"):
        return variable_name[len("variable_") :]
    return variable_name


def normalize_spool_id(spool_id: Optional[Union[int, str]]) -> Optional[str]:
    """Normalize a spool ID from Moonraker or Spoolman for comparisons.

    Returns None for "no spool". Raises ValueError for anything that isn't a
    whole number, so a malformed ID is never treated as a real spool.
    """

    if spool_id is None:
        return None
    if isinstance(spool_id, bool):
        raise ValueError(f"Invalid spool ID: {spool_id!r}")
    if isinstance(spool_id, int):
        return str(spool_id)
    if isinstance(spool_id, str):
        text = spool_id.strip()
        if text.lstrip("-").isdigit():
            return str(int(text))
    raise ValueError(f"Invalid spool ID: {spool_id!r}")
