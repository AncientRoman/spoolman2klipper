# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the agent: what Klipper ends up holding after each kind of event."""

# pylint: disable=missing-function-docstring,protected-access

import asyncio
import copy
import logging

import pytest

from s2k.gcode import SPOOL_VARS_DEFAULT
from s2k.service import RETRY_MAX_DELAY, RETRY_MIN_DELAY, Outcome, Spoolman2Klipper
from tests.fakes import SPOOLS, FakeKlipper, config, make_service, settle, spool

DEFAULTS = {**SPOOL_VARS_DEFAULT}


def spool_values(spool_id):
    """What Klipper should hold for one of the SPOOLS."""

    data = SPOOLS[str(spool_id)]
    filament = data["filament"]
    return {
        "spool_id": data["id"],
        "filament_name": filament["name"],
        "material": filament["material"],
        "vendor": "Example Filaments",
        "color": "1A1A1A",
        "extruder_temp": filament["settings_extruder_temp"],
        "bed_temp": 60,
        "diameter": 1.75,
        "density": 1.24,
        "filament_weight": 1000.0,
        "status": "ok",
    }


def notify(service, spool_id):
    """Moonraker's notify_active_spool_set, as jsonrpc-websocket delivers it."""

    service.on_active_spool_set({"spool_id": spool_id})


def event(event_type, payload):
    """A Spoolman websocket event."""

    return {"type": event_type, "resource": "spool", "date": "x", "payload": payload}


def event_for(resource, event_type, payload):
    """A Spoolman websocket event for any resource."""

    return {"type": event_type, "resource": resource, "date": "x", "payload": payload}


# Startup and spool selection


@pytest.mark.asyncio
async def test_startup_writes_active_spool_in_one_script():
    service, klipper, _ = make_service(active="1")

    assert await service.sync() is Outcome.DONE

    assert klipper.values == spool_values(1)
    assert len(klipper.scripts) == 1  # all variables at once
    assert [line.split()[2] for line in klipper.lines()] == [
        f"VARIABLE={name}" for name in [*SPOOL_VARS_DEFAULT, "status"]
    ]


@pytest.mark.asyncio
async def test_no_active_spool_writes_defaults_and_status_none():
    service, klipper, spoolman = make_service(active=None)
    klipper.values["material"] = "stale"

    assert await service.sync() is Outcome.DONE

    assert klipper.values == {**DEFAULTS, "status": "none"}
    assert not spoolman.calls


@pytest.mark.asyncio
async def test_spool_missing_from_spoolman_writes_defaults_and_status_none():
    service, klipper, _ = make_service(active="99")

    assert await service.sync() is Outcome.DONE

    assert klipper.values == {**DEFAULTS, "status": "none"}


@pytest.mark.asyncio
async def test_without_sync_on_connect_waits_for_a_notification():
    service, klipper, _ = make_service(active="1", sync_on_connect=False)

    assert await service.sync() is Outcome.WAIT
    assert not klipper.scripts and not klipper.spool_id_calls

    notify(service, 2)
    await service.sync()

    assert klipper.values == spool_values(2)


@pytest.mark.asyncio
async def test_spool_change_writes_only_the_values_that_differ():
    service, klipper, _ = make_service(active="1")
    await service.sync()

    notify(service, 2)
    await service.sync()

    assert klipper.values == spool_values(2)
    changed = klipper.scripts[1].split("\n")
    assert len(changed) == 4  # spool_id, filament_name, material, extruder_temp
    assert not any("VARIABLE=vendor" in line for line in changed)


@pytest.mark.asyncio
async def test_unchanged_values_are_not_written_again():
    service, klipper, _ = make_service(active="1")
    await service.sync()

    service.on_spoolman_event(event("updated", SPOOLS["1"]))
    await service.sync()

    assert len(klipper.scripts) == 1


@pytest.mark.asyncio
async def test_only_variables_the_macro_defines_are_written():
    service, klipper, _ = make_service(active="1", variables={"spool_id", "material"})

    await service.sync()

    assert klipper.lines() == [
        "SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=spool_id VALUE=1",
        "SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=material VALUE=\"'PLA+'\"",
    ]


@pytest.mark.asyncio
async def test_reselecting_the_active_spool_looks_it_up_again():
    service, _, spoolman = make_service(active="1")
    await service.sync()

    notify(service, 1)
    await service.sync()

    assert spoolman.calls == ["1", "1"]


@pytest.mark.asyncio
async def test_invalid_spool_notification_is_ignored(caplog):
    service, klipper, _ = make_service(active="1")
    await service.sync()

    with caplog.at_level(logging.WARNING):
        service.on_active_spool_set({"spool_id": "not a number"})
        service.on_active_spool_set("garbage")
        service.on_active_spool_set({"id": 2})
        service.on_active_spool_set()
    await service.sync()

    assert klipper.values == spool_values(1)
    assert "Ignoring active spool notification" in caplog.text


# Failed lookups


@pytest.mark.asyncio
async def test_failed_lookup_for_new_spool_clears_values_until_it_succeeds():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    spoolman.down = True
    notify(service, 2)
    assert await service.sync() is Outcome.RETRY

    # Spool 1's data must not survive a failed lookup for spool 2.
    assert klipper.values == {**DEFAULTS, "status": "error"}

    spoolman.down = False
    assert await service.sync() is Outcome.DONE
    assert klipper.values == spool_values(2)


@pytest.mark.asyncio
async def test_failed_refresh_of_same_spool_keeps_its_values():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    spoolman.down = True
    service.on_spoolman_connected()  # refresh, e.g. after missed events
    assert await service.sync() is Outcome.RETRY

    assert klipper.values == spool_values(1)
    assert len(klipper.scripts) == 1

    spoolman.down = False
    assert await service.sync() is Outcome.DONE
    assert spoolman.calls == ["1", "1", "1"]


@pytest.mark.asyncio
async def test_unseen_klipper_restart_is_repaired_without_spoolman():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    # Moonraker reconnects; Klipper restarted meanwhile and Spoolman is down.
    spoolman.down = True
    klipper.restart()
    service.on_moonraker_disconnected(klipper)
    service.on_moonraker_connected(klipper)
    assert await service.sync() is Outcome.DONE

    assert klipper.values == spool_values(1)
    assert spoolman.calls == ["1"]  # the cached data was still current


@pytest.mark.asyncio
async def test_without_sync_on_connect_a_reconnect_rewrites_cached_values():
    service, klipper, _ = make_service(active="1", sync_on_connect=False)
    notify(service, 1)
    await service.sync()

    klipper.restart()  # unseen while Moonraker was disconnected
    service.on_moonraker_disconnected(klipper)
    service.on_moonraker_connected(klipper)
    await service.sync()

    assert klipper.values == spool_values(1)
    assert klipper.spool_id_calls == 0


@pytest.mark.asyncio
async def test_missing_spoolman_section_in_moonraker_is_hinted(caplog):
    service, klipper, _ = make_service(active="1")
    klipper.spool_id_error = RuntimeError("Moonraker error -32601: Method not found")

    with caplog.at_level(logging.WARNING):
        assert await service.sync() is Outcome.RETRY

    assert "is [spoolman] set up in moonraker.conf?" in caplog.text


@pytest.mark.asyncio
async def test_failing_lookup_logs_fetching_once(caplog):
    service, _, spoolman = make_service(active="1")
    spoolman.down = True

    with caplog.at_level(logging.INFO):
        for _ in range(3):
            await service.sync()

    assert caplog.text.count("Fetching Spoolman data for spool 1") == 1


# Spoolman events


@pytest.mark.asyncio
async def test_update_event_applies_new_data_without_a_lookup():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    updated = copy.deepcopy(SPOOLS["1"])
    updated["filament"]["material"] = "ASA"
    service.on_spoolman_event(event("updated", updated))
    await service.sync()

    assert klipper.values["material"] == "ASA"
    assert spoolman.calls == ["1"]


@pytest.mark.asyncio
async def test_update_event_matches_spool_id_given_as_string():
    service, klipper, _ = make_service(active="1")
    await service.sync()

    updated = copy.deepcopy(SPOOLS["1"])
    updated["id"] = "1"
    updated["filament"]["material"] = "ASA"
    service.on_spoolman_event(event("updated", updated))
    await service.sync()

    assert klipper.values["material"] == "ASA"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_event",
    [
        event("updated", spool(2, "ASA")),  # another spool
        {"type": "updated", "resource": "filament", "payload": {"id": 99}},
        {"type": "updated", "resource": "vendor", "payload": {"id": 2}},
        {"type": "updated", "resource": "setting", "payload": {"id": 1}},
        event("updated", "not an object"),
        event("updated", {"id": "x", "filament": {}}),
        event("renamed", spool(1, "ASA")),
        "not an object",
    ],
)
async def test_events_for_other_spools_or_malformed_are_ignored(bad_event):
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    service.on_spoolman_event(bad_event)
    await service.sync()

    assert klipper.values == spool_values(1)
    assert len(klipper.scripts) == 1
    assert spoolman.calls == ["1"]


@pytest.mark.asyncio
async def test_update_event_without_filament_looks_the_spool_up():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    spoolman.spools["1"] = spool(1, "ASA")
    service.on_spoolman_event(event("updated", {"id": 1, "remaining_weight": 5.0}))
    await service.sync()

    assert spoolman.calls == ["1", "1"]
    assert klipper.values["material"] == "ASA"


@pytest.mark.asyncio
async def test_deleted_event_clears_values():
    service, klipper, _ = make_service(active="1")
    await service.sync()

    service.on_spoolman_event(event("deleted", {"id": 1}))
    await service.sync()

    assert klipper.values == {**DEFAULTS, "status": "none"}


@pytest.mark.asyncio
async def test_filament_edit_reaches_klipper():
    # Spoolman sends a filament edit only as a filament event.
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    spoolman.spools["1"] = spool(1, "PLA+", temp=230)
    service.on_spoolman_event(event_for("filament", "updated", {"id": 1}))
    await service.sync()

    assert klipper.values["extruder_temp"] == 230
    assert spoolman.calls == ["1", "1"]


@pytest.mark.asyncio
async def test_vendor_edit_reaches_klipper():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    renamed = spool(1, "PLA+", temp=220)
    renamed["filament"]["vendor"]["name"] = "Renamed Filaments"
    spoolman.spools["1"] = renamed
    service.on_spoolman_event(event_for("vendor", "updated", {"id": 1}))
    await service.sync()

    assert klipper.values["vendor"] == "Renamed Filaments"


@pytest.mark.asyncio
async def test_filament_event_without_spool_data_looks_the_spool_up_again():
    # Without the spool's data there's no filament ID to compare with, and a
    # lookup running now may predate the edit.
    service, klipper, spoolman = make_service(active="1")
    spoolman.down = True
    await service.sync()  # the lookup failed

    spoolman.down = False
    service.on_spoolman_event(event_for("filament", "updated", {"id": 1}))
    assert service._wake.is_set()
    await service.sync()

    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_filament_event_without_an_active_spool_is_ignored():
    service, _, _ = make_service(active=None)
    await service.sync()

    service.on_spoolman_event(event_for("filament", "updated", {"id": 1}))

    assert not service._wake.is_set()


@pytest.mark.asyncio
async def test_spoolman_reconnect_picks_up_changes_missed_meanwhile():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    spoolman.spools["1"] = spool(1, "ASA")  # edited while disconnected
    service.on_spoolman_connected()
    await service.sync()

    assert klipper.values["material"] == "ASA"


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
async def test_usage_updates_are_logged_at_debug_level(caplog, level):
    service, _, _ = make_service(active="1")
    await service.sync()

    with caplog.at_level(level):
        service.on_spoolman_event(event("updated", SPOOLS["1"]))
        await service.sync()

    logged = "Spoolman updated active spool 1" in caplog.text
    assert logged is (level == logging.DEBUG)
    assert "Run in Klipper" not in caplog.text  # nothing changed


# Results that are overtaken while the worker waits for them


@pytest.mark.asyncio
async def test_slow_lookup_for_old_spool_never_reaches_klipper():
    service, klipper, spoolman = make_service(active="1")
    spoolman.gates["1"] = asyncio.Event()
    sync = asyncio.create_task(service.sync())
    await settle()

    notify(service, 2)  # while spool 1 is still being looked up
    spoolman.gates["1"].set()
    await sync

    assert klipper.values == spool_values(2)
    assert len(klipper.scripts) == 1


@pytest.mark.asyncio
async def test_update_event_during_lookup_wins_over_the_lookup():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()
    spoolman.gates["1"] = asyncio.Event()
    service.on_spoolman_connected()  # starts a refresh
    sync = asyncio.create_task(service.sync())
    await settle()

    updated = spool(1, "ASA")
    service.on_spoolman_event(event("updated", updated))
    spoolman.gates["1"].set()  # the lookup answers with the older data
    await sync

    assert klipper.values["material"] == "ASA"


@pytest.mark.asyncio
async def test_notification_during_active_spool_query_wins():
    service, klipper, _ = make_service(active="1")
    klipper.spool_id_gate = asyncio.Event()
    sync = asyncio.create_task(service.sync())
    await settle()

    notify(service, 3)  # newer than the query's answer
    klipper.spool_id_gate.set()
    await sync

    assert klipper.values == spool_values(3)


@pytest.mark.asyncio
async def test_event_while_reconnect_confirms_spool_is_not_lost():
    service, klipper, _ = make_service(active="1")
    await service.sync()
    klipper.spool_id_gate = asyncio.Event()
    service.on_moonraker_connected(klipper)  # reconnect: confirm the spool
    sync = asyncio.create_task(service.sync())
    await settle()

    service.on_spoolman_event(event("updated", spool(1, "ASA")))
    klipper.spool_id_gate.set()
    await sync

    assert klipper.values["material"] == "ASA"


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_on", ["state_gate", "detect_gate"])
async def test_spool_change_during_klipper_checks_never_writes_old_spool(blocked_on):
    service, klipper, _ = make_service(active="1")
    gate = asyncio.Event()
    setattr(klipper, blocked_on, gate)
    sync = asyncio.create_task(service.sync())
    await settle()  # spool 1 looked up; now waiting on Klipper's state/macro

    notify(service, 2)
    gate.set()
    await sync

    assert klipper.values == spool_values(2)
    assert not any(line.endswith("spool_id VALUE=1") for line in klipper.lines())


@pytest.mark.asyncio
async def test_event_while_a_write_is_running_is_written_next():
    service, klipper, _ = make_service(active="1")
    klipper.gate_before = asyncio.Event()
    sync = asyncio.create_task(service.sync())
    await settle()  # spool 1's script is waiting in Klipper

    service.on_spoolman_event(event("updated", spool(1, "ASA")))
    klipper.gate_before.set()
    await sync

    assert klipper.values["material"] == "ASA"
    assert len(klipper.scripts) == 2


@pytest.mark.asyncio
async def test_unchanged_update_during_a_lookup_does_not_drop_the_write():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()
    klipper.restart()  # Klipper needs the values again...
    service.on_klippy_ready()
    spoolman.gates["1"] = asyncio.Event()
    service.on_spoolman_connected()  # ...and a refresh lookup is running
    sync = asyncio.create_task(service.sync())
    await settle()

    service.on_spoolman_event(event("updated", SPOOLS["1"]))  # e.g. usage
    spoolman.gates["1"].set()
    await sync

    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_filament_edit_during_the_first_lookup_is_not_lost():
    service, klipper, spoolman = make_service(active="1")
    spoolman.gates["1"] = asyncio.Event()
    sync = asyncio.create_task(service.sync())
    await settle()  # the lookup's answer predates the edit

    spoolman.spools["1"] = spool(1, "PLA+", temp=230)
    service.on_spoolman_event(event_for("filament", "updated", {"id": 1}))
    spoolman.gates["1"].set()
    await sync

    assert klipper.values["extruder_temp"] == 230


@pytest.mark.asyncio
async def test_write_overtaken_by_klipper_restart_is_written_again():
    service, klipper, _ = make_service(active="1")
    klipper.gate_after = asyncio.Event()
    sync = asyncio.create_task(service.sync())
    await settle()

    # The script ran, then Klipper restarted before we saw the answer.
    klipper.restart()
    service.on_klippy_ready()
    klipper.gate_after.set()
    klipper.gate_after = None
    await sync

    assert klipper.values == spool_values(1)


# Klipper's side


@pytest.mark.asyncio
async def test_klipper_restart_rewrites_values_from_cache():
    service, klipper, spoolman = make_service(active="1")
    await service.sync()

    klipper.restart()
    service.on_klippy_ready()
    await service.sync()

    assert klipper.values == spool_values(1)
    assert klipper.detect_calls == 2  # the macro may have changed
    assert spoolman.calls == ["1"]


@pytest.mark.asyncio
async def test_no_writes_while_klipper_is_shut_down():
    service, klipper, _ = make_service(active="1")
    service.on_klippy_unavailable()

    assert await service.sync() is Outcome.WAIT
    assert not klipper.scripts

    service.on_klippy_ready()
    await service.sync()
    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["startup", "error", "shutdown", "disconnected"])
async def test_nothing_is_sent_to_a_klipper_that_is_not_ready(state):
    # e.g. the printer is powered off by Moonraker: any command would show as
    # an error in the console, so wait for Klipper's ready notification.
    service, klipper, _ = make_service(active="1")
    klipper.klippy_state = state
    waits = recorded_waits(service)

    with pytest.raises(asyncio.CancelledError):
        await service.worker()

    assert waits == [None]  # waits for an event; no timed retries
    assert not klipper.scripts and klipper.detect_calls == 0

    klipper.klippy_state = "ready"
    service.on_klippy_ready()
    await service.sync()
    assert klipper.values == spool_values(1)
    assert klipper.state_calls == 1  # the notification said it's ready


@pytest.mark.asyncio
async def test_ready_notification_during_state_query_wins():
    service, klipper, _ = make_service(active="1")
    klipper.klippy_state = "startup"
    klipper.state_gate = asyncio.Event()
    sync = asyncio.create_task(service.sync())
    await settle()

    klipper.klippy_state = "ready"
    service.on_klippy_ready()  # newer than the query's "startup"
    klipper.state_gate.set()
    await sync

    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_failed_state_query_is_retried():
    service, klipper, _ = make_service(active="1")
    klipper.state_error = RuntimeError("Method not found")

    assert await service.sync() is Outcome.RETRY
    assert not klipper.scripts

    klipper.state_error = None
    assert await service.sync() is Outcome.DONE
    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_klipper_state_is_asked_again_after_a_reconnect():
    service, klipper, _ = make_service(active="1")
    await service.sync()

    klipper.klippy_state = "shutdown"  # powered off while we were away
    service.on_moonraker_disconnected(klipper)
    service.on_moonraker_connected(klipper)
    assert await service.sync() is Outcome.WAIT

    assert klipper.state_calls == 2
    assert len(klipper.scripts) == 1


@pytest.mark.asyncio
async def test_no_writes_while_moonraker_is_disconnected():
    service, klipper, _ = make_service(active="1", connect=False)

    assert await service.sync() is Outcome.WAIT

    service.on_moonraker_connected(klipper)
    await service.sync()
    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_missing_macro_waits_for_klipper_restart(caplog):
    service, klipper, _ = make_service(active="1")
    klipper.macro_exists = False

    with caplog.at_level(logging.WARNING):
        assert await service.sync() is Outcome.WAIT
        assert await service.sync() is Outcome.WAIT
    assert caplog.text.count("Klipper macro SPOOLMAN was not found") == 1
    assert klipper.detect_calls == 1

    klipper.macro_exists = True  # added to the config, then Klipper restarts
    service.on_klippy_ready()
    await service.sync()
    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_macro_without_known_variables_is_reported(caplog):
    service, klipper, _ = make_service(active="1", variables={"unrelated"})

    with caplog.at_level(logging.WARNING):
        assert await service.sync() is Outcome.DONE

    assert not klipper.scripts
    assert "defines none of the variables" in caplog.text


@pytest.mark.asyncio
async def test_failed_write_is_retried():
    service, klipper, _ = make_service(active="1")
    klipper.script_failures = [RuntimeError("Klippy Disconnected")]

    assert await service.sync() is Outcome.RETRY
    assert await service.sync() is Outcome.DONE

    assert klipper.values == spool_values(1)
    assert len(klipper.scripts) == 2


@pytest.mark.asyncio
async def test_failed_write_forgets_values_it_may_have_set():
    service, klipper, _ = make_service(active="1", variables={"material"})
    await service.sync()

    # The timed-out "PLA" write may still run in Klipper later, so going back
    # to "PLA+" must be written even though it matches the last known value.
    klipper.script_failures = [asyncio.TimeoutError()]
    notify(service, 2)
    assert await service.sync() is Outcome.RETRY
    notify(service, 1)
    await service.sync()

    assert klipper.lines()[-1].endswith("VALUE=\"'PLA+'\"")
    assert len(klipper.scripts) == 3


@pytest.mark.asyncio
async def test_status_variable_is_optional():
    variables = set(SPOOL_VARS_DEFAULT)
    service, klipper, _ = make_service(active="1", variables=variables)

    await service.sync()

    expected = spool_values(1)
    del expected["status"]
    assert klipper.values == expected


# The worker loop


def recorded_waits(service, woken_at=(), on_wait=None):
    """Replace the worker's wait with one that records the requested timeouts.

    Like the real wait, a wait reports a change if an event woke the worker
    during it (on_wait(index) runs during each wait) or if its index is in
    woken_at; otherwise it times out. The first wait without a timeout ends
    the worker.
    """

    waits = []

    async def fake_wait(timeout):
        waits.append(timeout)
        if on_wait is not None:
            on_wait(len(waits) - 1)
        if timeout is None:
            raise asyncio.CancelledError
        return len(waits) - 1 in woken_at or service._wake.is_set()

    service._wait_for_change = fake_wait
    return waits


@pytest.mark.asyncio
async def test_retries_back_off_up_to_a_cap():
    service, klipper, spoolman = make_service(active="1")
    spoolman.failures = ["timeout"] * 6
    waits = recorded_waits(service)

    with pytest.raises(asyncio.CancelledError):
        await service.worker()

    assert waits == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, None]
    assert (RETRY_MIN_DELAY, RETRY_MAX_DELAY) == (5.0, 60.0)
    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_a_change_restarts_the_backoff():
    service, _, spoolman = make_service(active="1")
    spoolman.failures = ["timeout"] * 4
    waits = recorded_waits(service, woken_at={1})

    with pytest.raises(asyncio.CancelledError):
        await service.worker()

    assert waits == [5.0, 10.0, 5.0, 10.0, None]


@pytest.mark.asyncio
async def test_retrying_stops_when_the_spool_is_cleared():
    service, klipper, spoolman = make_service(active="1")
    spoolman.down = True

    def clear_spool(index):
        if index == 0:
            notify(service, None)

    waits = recorded_waits(service, woken_at={0}, on_wait=clear_spool)
    with pytest.raises(asyncio.CancelledError):
        await service.worker()

    assert waits == [5.0, None]  # no further lookups once cleared
    assert spoolman.calls == ["1"]
    assert klipper.values == {**DEFAULTS, "status": "none"}


@pytest.mark.asyncio
async def test_retrying_stops_when_spoolman_says_the_spool_is_gone():
    service, klipper, spoolman = make_service(active="99")
    spoolman.failures = ["timeout"]
    waits = recorded_waits(service)

    with pytest.raises(asyncio.CancelledError):
        await service.worker()

    assert waits == [5.0, None]
    assert klipper.values == {**DEFAULTS, "status": "none"}


@pytest.mark.asyncio
async def test_usage_updates_do_not_cut_the_backoff_short():
    # While printing, Moonraker reports usage every few seconds; a failure
    # that persists must still back off, not be retried on every report.
    service, klipper, _ = make_service(active="1")
    klipper.script_failures = [RuntimeError("rejected")] * 4

    def usage_report(_index):
        updated = copy.deepcopy(SPOOLS["1"])
        updated["remaining_weight"] -= 1
        service.on_spoolman_event(event("updated", updated))

    waits = recorded_waits(service, on_wait=usage_report)
    with pytest.raises(asyncio.CancelledError):
        await service.worker()

    assert waits == [5.0, 10.0, 20.0, 40.0, None]


@pytest.mark.asyncio
async def test_update_that_changes_values_still_wakes_the_worker():
    service, _, _ = make_service(active="1")
    await service.sync()

    service.on_spoolman_event(event("updated", SPOOLS["1"]))  # usage only
    assert not service._wake.is_set()
    service.on_spoolman_event(event("updated", spool(1, "ASA")))
    assert service._wake.is_set()


@pytest.mark.asyncio
async def test_unexpected_error_in_a_pass_is_retried(caplog, monkeypatch):
    service, klipper, _ = make_service(active="1")
    real = service.desired_values
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("bug")
        return real()

    monkeypatch.setattr(service, "desired_values", flaky)
    with caplog.at_level(logging.ERROR):
        assert await service.sync() is Outcome.RETRY
    assert "Unexpected error while syncing" in caplog.text
    assert await service.sync() is Outcome.DONE
    assert klipper.values == spool_values(1)


@pytest.mark.asyncio
async def test_worker_follows_events_end_to_end():
    service, klipper, _ = make_service(active="1")
    worker = asyncio.create_task(service.worker())
    try:
        await settle()
        assert klipper.values == spool_values(1)

        notify(service, 2)
        notify(service, 3)  # back to back: only the last one matters
        await settle()
        assert klipper.values == spool_values(3)
        assert not any(line.endswith("spool_id VALUE=2") for line in klipper.lines())
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def test_ongoing_problem_is_logged_once(caplog):
    service = Spoolman2Klipper(config())

    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            service._report("lookup", "Spoolman is down")
        service._report("lookup", None)
        service._report("lookup", None)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    resolved = [r for r in caplog.records if "Resolved" in r.getMessage()]
    assert len(warnings) == 1 and len(resolved) == 1


def test_settings_problems_are_logged(caplog):
    with caplog.at_level(logging.WARNING):
        service = Spoolman2Klipper(config(request_timeout="soon"))

    assert service.settings.request_timeout == 5.0
    assert "request_timeout" in caplog.text


def test_fake_klipper_rejects_unknown_variables():
    klipper = FakeKlipper({"material"})

    with pytest.raises(RuntimeError):
        asyncio.run(
            klipper.run_script("SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=x VALUE=1")
        )
