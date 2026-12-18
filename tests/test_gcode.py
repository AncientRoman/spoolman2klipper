# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the macro variables and their G-code."""

# pylint: disable=missing-function-docstring

import pytest

from s2k.gcode import (
    SPOOL_VARS_DEFAULT,
    build_script,
    extract_spool_variables,
    format_set_variable,
    format_value,
    normalize_macro_variable_name,
    normalize_spool_id,
)
from tests.fakes import klipper_extended_params, parse_value


def test_extract_spool_variables_flattens_a_spoolman_spool():
    spool = {
        "id": 123,
        "filament": {
            "name": "PLA+ Black",
            "material": "PLA",
            "color_hex": "1A1A1A",
            "settings_extruder_temp": 210,
            "settings_bed_temp": 60,
            "diameter": 1.75,
            "density": 1.24,
            "weight": 1000.0,
            "vendor": {"name": "Example Filaments"},
        },
    }

    assert extract_spool_variables(spool) == {
        "spool_id": 123,
        "filament_name": "PLA+ Black",
        "material": "PLA",
        "vendor": "Example Filaments",
        "color": "1A1A1A",
        "extruder_temp": 210,
        "bed_temp": 60,
        "diameter": 1.75,
        "density": 1.24,
        "filament_weight": 1000.0,
    }


@pytest.mark.parametrize(
    "spool",
    [
        {"id": 456},
        {"id": 456, "filament": None},
        {"id": 456, "filament": {"vendor": "not an object", "material": None}},
    ],
)
def test_extract_spool_variables_uses_defaults_for_missing_data(spool):
    assert extract_spool_variables(spool) == {**SPOOL_VARS_DEFAULT, "spool_id": 456}


def test_strings_are_quoted_for_klipper():
    assert (
        format_set_variable("SPOOLMAN", "filament_name", 'PLA "Pro"')
        == "SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=filament_name "
        "VALUE=\"'PLA Pro'\""
    )


@pytest.mark.parametrize(
    "value, literal",
    [
        (210, "210"),
        (-1, "-1"),
        (1.75, "1.75"),
        (1e-05, "1e-05"),
        (True, "True"),
        (None, "None"),
        (float("inf"), "0.0"),
        (float("nan"), "0.0"),
    ],
)
def test_numbers_are_written_as_numbers(value, literal):
    assert format_value(value) == literal


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Black #2", "Black #2"),
        ("PLA; matte", "PLA; matte"),
        ("C:\\xyz", "C:xyz"),  # "\\x" would be an invalid escape for Klipper
        ("Silk*Gold", "Silk*Gold"),
        ("Batch *12", "Batch *12"),
        ("C:\\path", "C:path"),
        ("Line one\nM112", "Line one M112"),
        ("Tab\tand\rreturn", "Tab and return"),
        ('It\'s "quoted"', "Its quoted"),
        ("Plain PLA+", "Plain PLA+"),
        ("Grün ✓", "Grün ✓"),
        ("", ""),
        (["not", "a string"], "[not, a string]"),
        ({"odd": 1}, "{odd: 1}"),
    ],
)
def test_values_survive_klipper_parsing(raw, expected):
    command = format_set_variable("SPOOLMAN", "filament_name", raw)
    params = klipper_extended_params(command)

    assert "\n" not in command
    assert params["MACRO"] == "SPOOLMAN"
    assert params["VARIABLE"] == "filament_name"
    assert parse_value(params["VALUE"]) == expected


def test_build_script_puts_one_command_per_line():
    script = build_script("SPOOLMAN", [("spool_id", 3), ("material", "PETG")])

    assert script.split("\n") == [
        "SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=spool_id VALUE=3",
        "SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=material VALUE=\"'PETG'\"",
    ]


def test_normalize_macro_variable_name_accepts_klipper_storage_prefix():
    assert normalize_macro_variable_name("variable_spool_id") == "spool_id"
    assert normalize_macro_variable_name("spool_id") == "spool_id"


@pytest.mark.parametrize(
    "raw, expected", [(None, None), (7, "7"), ("7", "7"), (" 07 ", "7"), (0, "0")]
)
def test_normalize_spool_id(raw, expected):
    assert normalize_spool_id(raw) == expected


@pytest.mark.parametrize("raw", [True, "", "seven", "7.5", 7.0, [7], {"id": 7}])
def test_normalize_spool_id_rejects_non_ids(raw):
    with pytest.raises(ValueError):
        normalize_spool_id(raw)
