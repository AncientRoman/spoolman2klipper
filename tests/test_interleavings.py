# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random interleavings of events with the worker's requests.

Hand-written race tests place an event at one chosen point. These runs
drive the real worker with fakes that answer after a random number of event
loop turns (so a Spoolman answer can predate a later edit), fire random
events in between, then check the one property that matters: once events
stop, Klipper ends up holding the active spool's current data, without
needing another event to get there.
"""

# pylint: disable=missing-function-docstring,protected-access,too-few-public-methods

import asyncio
import copy
import random

import pytest

from s2k.gcode import (
    SPOOL_VARS_DEFAULT,
    STATUS_NONE,
    STATUS_OK,
    STATUS_VARIABLE,
    extract_spool_variables,
    format_set_variable,
)
from s2k.spoolman import SpoolmanError
from tests.fakes import (
    FakeKlipper,
    FakeSpoolman,
    klipper_extended_params,
    make_service,
    parse_value,
    spool,
)

SPOOL_IDS = ("1", "2", "3")
RUNS = int(__import__("os").environ.get("S2K_RUNS", "300"))


async def turns(rng, most=6):
    """Let other tasks run for a random number of event loop turns."""

    for _ in range(rng.randint(0, most)):
        await asyncio.sleep(0)


class SlowSpoolman(FakeSpoolman):
    """Answers with the data as it was when asked, after a random delay."""

    def __init__(self, rng, spools):
        super().__init__(spools)
        self.rng = rng

    async def fetch_spool(self, spool_id):
        self.calls.append(spool_id)
        answer = copy.deepcopy(self.spools.get(spool_id))
        down = self.down
        # Longer than the gaps between events, so events often land while a
        # lookup is in flight.
        await turns(self.rng, 12)
        if down:
            raise SpoolmanError("Cannot connect to host spoolman.local")
        return answer


class SlowKlipper(FakeKlipper):
    """Takes a random number of turns for every request."""

    def __init__(self, rng):
        super().__init__()
        self.rng = rng

    async def get_active_spool_id(self):
        answer = self.active_spool
        await turns(self.rng)
        return answer

    async def get_klippy_state(self):
        await turns(self.rng)
        return self.klippy_state

    async def get_macro_variables(self, macro):
        await turns(self.rng)
        return await super().get_macro_variables(macro)

    async def run_script(self, script):
        await turns(self.rng)
        await super().run_script(script)


def expected_values(spoolman, active):
    """What Klipper should hold once everything has settled."""

    data = spoolman.spools.get(active) if active is not None else None
    if data is None:
        values = {**SPOOL_VARS_DEFAULT, STATUS_VARIABLE: STATUS_NONE}
    else:
        values = {**extract_spool_variables(data), STATUS_VARIABLE: STATUS_OK}
    # As Klipper stores them: written as G-code, then parsed back.
    return {
        name: parse_value(
            klipper_extended_params(format_set_variable("SPOOLMAN", name, value))[
                "VALUE"
            ]
        )
        for name, value in values.items()
    }


def spool_event(resource, payload):
    return {"type": "updated", "resource": resource, "date": "x", "payload": payload}


async def random_run(seed):  # pylint: disable=too-many-statements,too-many-locals
    rng = random.Random(seed)
    spools = {sid: spool(int(sid), "PLA", temp=200 + int(sid)) for sid in SPOOL_IDS}
    service, _, _ = make_service(active=None, connect=False)
    klipper = SlowKlipper(rng)
    klipper.active_spool = rng.choice((None, *SPOOL_IDS))
    spoolman = SlowSpoolman(rng, spools)
    service.spoolman = spoolman
    service.retry_min_delay = service.retry_max_delay = 0.001
    service.on_moonraker_connected(klipper)
    worker = asyncio.create_task(service.worker())

    def edit_spool(sid, **filament):
        data = copy.deepcopy(spoolman.spools[sid])
        data["filament"].update(filament)
        spoolman.spools[sid] = data
        return data

    def select():
        klipper.active_spool = rng.choice((None, *SPOOL_IDS))
        service.on_active_spool_set({"spool_id": klipper.active_spool})

    def spool_edit():
        data = edit_spool(rng.choice(SPOOL_IDS), material=rng.choice(("PLA", "ASA")))
        service.on_spoolman_event(spool_event("spool", data))

    def filament_edit():
        sid = rng.choice(SPOOL_IDS)
        edit_spool(sid, settings_extruder_temp=rng.randint(190, 250))
        service.on_spoolman_event(spool_event("filament", {"id": int(sid)}))

    def usage_report():
        # Mostly for the active spool, as while printing.
        sid = klipper.active_spool
        if sid is None or rng.random() >= 0.8:
            sid = rng.choice(SPOOL_IDS)
        payload = {**spoolman.spools[sid], "remaining_weight": rng.random()}
        service.on_spoolman_event(spool_event("spool", payload))

    def klipper_restart():
        klipper.restart()
        service.on_klippy_ready()

    def moonraker_reconnect():
        if rng.random() < 0.5:
            klipper.restart()
        service.on_moonraker_disconnected(klipper)
        service.on_moonraker_connected(klipper)

    def spoolman_down_or_up():
        spoolman.down = not spoolman.down

    def write_fails():
        klipper.script_failures.append(RuntimeError("rejected"))

    actions = {
        "select": select,
        "spool edit": spool_edit,
        "filament edit": filament_edit,
        "usage report": usage_report,
        "klipper restart": klipper_restart,
        "moonraker reconnect": moonraker_reconnect,
        "spoolman reconnect": service.on_spoolman_connected,
        "spoolman down/up": spoolman_down_or_up,
        "write fails": write_fails,
    }
    # Usage reports arrive every few seconds while printing, and the riskiest
    # moments are lookups in flight while Klipper needs its values again.
    weights = {"usage report": 4, "spoolman reconnect": 2, "klipper restart": 2}
    names = [name for name in actions for _ in range(weights.get(name, 1))]
    history = []
    try:
        for _ in range(rng.randint(1, 16)):
            name = rng.choice(names)
            history.append(name)
            actions[name]()
            await turns(rng, 4)

        # Events stop; any outage ends. No further event may be needed.
        spoolman.down = False
        klipper.script_failures.clear()
        for _ in range(50):
            await asyncio.sleep(0.002)
            if klipper.values == expected_values(spoolman, klipper.active_spool):
                break
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    return klipper.values, expected_values(spoolman, klipper.active_spool), history


@pytest.mark.asyncio
async def test_klipper_converges_after_random_interleavings():
    failures = []
    for seed in range(RUNS):
        held, expected, history = await random_run(seed)
        if held != expected:
            diff = {
                k: (held.get(k), v) for k, v in expected.items() if held.get(k) != v
            }
            failures.append(f"seed {seed}: {history} -> {diff}")

    assert not failures, f"{len(failures)}/{RUNS} runs:\n" + "\n".join(failures[:5])
