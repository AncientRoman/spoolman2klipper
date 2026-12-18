# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fakes for Klipper (through Moonraker) and Spoolman, shared by the tests."""

# pylint: disable=missing-function-docstring,too-few-public-methods

import ast
import asyncio
import copy
import json
import shlex
from typing import Any, Dict, List, Optional

from s2k.gcode import ALL_VARIABLES, SPOOL_VARS_DEFAULT
from s2k.service import Spoolman2Klipper
from s2k.spoolman import SpoolmanError

MACRO = "SPOOLMAN"


def klipper_extended_params(line: str) -> Dict[str, str]:
    """Parse an extended G-code command the way Klipper (v0.13+) does.

    Mirrors klippy/gcode.py: the command name comes from the line cut at the
    first ";", but the parameters are split from the whole line with shlex,
    with "#" and ";" as comments only outside quotes.
    """

    line = line.strip()
    _command, _, raw = line.partition(" ")
    lexer = shlex.shlex(raw, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = "#;"
    return {key.upper(): value for key, value in (arg.split("=", 1) for arg in lexer)}


def parse_value(literal: str) -> Any:
    """Parse VALUE= like Klipper's SET_GCODE_VARIABLE."""

    value = ast.literal_eval(literal)
    json.dumps(value)
    return value


class FakeKlipper:  # pylint: disable=too-many-instance-attributes
    """Stands in for MoonrakerClient: runs scripts like Klipper and records them."""

    def __init__(self, variables=ALL_VARIABLES, active_spool: Optional[str] = None):
        self.values: Dict[str, Any] = {
            name: SPOOL_VARS_DEFAULT.get(name, "") for name in variables
        }
        self.active_spool = active_spool
        self.macro_exists = True
        self.scripts: List[str] = []
        self.notices: List[tuple] = []
        self.script_failures: List[BaseException] = []
        self.spool_id_error: Optional[BaseException] = None
        self.notice_error: Optional[BaseException] = None
        self.klippy_state = "ready"
        self.state_error: Optional[BaseException] = None
        self.state_gate: Optional[asyncio.Event] = None
        self.detect_gate: Optional[asyncio.Event] = None
        self.notice_gate: Optional[asyncio.Event] = None
        self.state_calls = 0
        # Held after a script is received (before) or applied (after).
        self.gate_before: Optional[asyncio.Event] = None
        self.gate_after: Optional[asyncio.Event] = None
        self.spool_id_gate: Optional[asyncio.Event] = None
        self.spool_id_calls = 0
        self.detect_calls = 0

    def restart(self) -> None:
        """Klipper restarted: macro variables are back to their defaults."""

        self.values = {name: SPOOL_VARS_DEFAULT.get(name, "") for name in self.values}

    async def get_active_spool_id(self) -> Optional[str]:
        self.spool_id_calls += 1
        answer = self.active_spool
        if self.spool_id_gate is not None:
            await self.spool_id_gate.wait()
        if self.spool_id_error is not None:
            raise self.spool_id_error
        return answer

    async def get_klippy_state(self) -> str:
        self.state_calls += 1
        answer = self.klippy_state
        if self.state_gate is not None:
            await self.state_gate.wait()
        if self.state_error is not None:
            raise self.state_error
        return answer

    async def get_macro_variables(self, macro: str):
        self.detect_calls += 1
        assert macro == MACRO
        if self.detect_gate is not None:
            await self.detect_gate.wait()
        return set(self.values) if self.macro_exists else None

    async def run_script(self, script: str) -> None:
        self.scripts.append(script)
        # Klipper rejects commands when not ready, with an error in its console.
        assert (
            self.klippy_state == "ready"
        ), "command sent to a Klipper that isn't ready"
        if self.gate_before is not None:
            await self.gate_before.wait()
        if self.script_failures:
            raise self.script_failures.pop(0)
        for line in script.split("\n"):
            assert line.startswith("SET_GCODE_VARIABLE "), line
            params = klipper_extended_params(line)
            assert params["MACRO"] == MACRO
            if params["VARIABLE"] not in self.values:
                raise RuntimeError(f"Unknown gcode_macro variable {params['VARIABLE']}")
            self.values[params["VARIABLE"]] = parse_value(params["VALUE"])
        if self.gate_after is not None:
            await self.gate_after.wait()

    async def respond(self, message: str, kind: str = "echo") -> None:
        self.notices.append((kind, message))
        if self.notice_gate is not None:
            await self.notice_gate.wait()
        if self.notice_error is not None:
            raise self.notice_error

    def lines(self) -> List[str]:
        """Every command sent, across scripts."""

        return [line for script in self.scripts for line in script.split("\n")]


class FakeSpoolman:
    """Stands in for SpoolmanClient."""

    websocket_url = "ws://spoolman.local/api/v1/"

    def __init__(self, spools: Optional[Dict[str, Dict[str, Any]]] = None):
        self.spools = dict(spools or {})
        self.down = False
        self.failures: List[str] = []
        self.gates: Dict[str, asyncio.Event] = {}
        self.calls: List[str] = []

    async def fetch_spool(self, spool_id: str):
        self.calls.append(spool_id)
        answer = copy.deepcopy(self.spools.get(spool_id))
        gate = self.gates.get(spool_id)
        if gate is not None:
            await gate.wait()
        if self.down:
            raise SpoolmanError("Cannot connect to host spoolman.local")
        if self.failures:
            raise SpoolmanError(self.failures.pop(0))
        return answer


def spool(spool_id: int, material: str, name: str = "", temp: int = 210):
    """A Spoolman spool object."""

    return {
        "id": spool_id,
        "remaining_weight": 1000.0,
        "filament": {
            "id": spool_id,
            "name": name or f"{material} spool {spool_id}",
            "material": material,
            "color_hex": "1A1A1A",
            "settings_extruder_temp": temp,
            "settings_bed_temp": 60,
            "diameter": 1.75,
            "density": 1.24,
            "weight": 1000.0,
            "vendor": {"id": 1, "name": "Example Filaments"},
        },
    }


SPOOLS = {
    "1": spool(1, "PLA+", temp=220),
    "2": spool(2, "PLA", temp=205),
    "3": spool(3, "PETG", temp=240),
}


def config(**settings):
    """A service config, as read from spoolman2klipper.cfg."""

    return {
        "spoolman2klipper": {
            "moonraker_url": "ws://moonraker.local/websocket",
            "spoolman_url": "http://spoolman.local/api",
            "klipper_macro": MACRO,
            **settings,
        }
    }


def make_service(  # pylint: disable=too-many-arguments
    *,
    active: Optional[str] = "1",
    variables=ALL_VARIABLES,
    spools: Optional[Dict[str, Dict[str, Any]]] = None,
    connect: bool = True,
    **settings,
):
    """A service connected to fake Klipper and Spoolman instances."""

    service = Spoolman2Klipper(config(**settings))
    klipper = FakeKlipper(variables, active_spool=active)
    spoolman = FakeSpoolman(SPOOLS if spools is None else spools)
    service.spoolman = spoolman
    if connect:
        service.on_moonraker_connected(klipper)
    return service, klipper, spoolman


async def settle() -> None:
    """Let tasks that are ready run until they block."""

    for _ in range(20):
        await asyncio.sleep(0)
