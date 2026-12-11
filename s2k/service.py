# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""The agent: keeps a Klipper macro in step with the active Spoolman spool.

Design
------
Moonraker notifications, Spoolman events and connection changes never talk
to Klipper or Spoolman themselves. Each one only records what should be true
(which spool is active, the latest data for it, that Klipper's values are no
longer known) and wakes a single worker. The worker is the only code that
fetches spools and writes to Klipper. Each pass it:

1. asks Moonraker which spool is active, if that isn't known,
2. fetches the spool from Spoolman, if its data is needed or stale,
3. works out the values Klipper should hold and writes the ones that differ
   in one script.

If a step fails, the worker retries with a capped backoff until Klipper
matches. If a step has to wait for something (Moonraker to connect, Klipper
to become ready), the event that brings it wakes the worker.

Because only the worker does I/O, results can't race: a result that is
superseded while the worker waits for it (a newer spool was selected,
Klipper restarted) is discarded and the pass runs again.
"""

import asyncio
import enum
import logging
import signal
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Set, Union

import aiohttp
from jsonrpc_websocket import Server

from .config import PROGNAME, Settings, parse_settings
from .gcode import (
    ALL_VARIABLES,
    SPOOL_VARS_DEFAULT,
    STATUS_ERROR,
    STATUS_NONE,
    STATUS_OK,
    STATUS_VARIABLE,
    build_script,
    extract_spool_variables,
    format_value,
    normalize_spool_id,
)
from .moonraker import MoonrakerClient
from .spoolman import (
    SpoolmanClient,
    SpoolmanError,
    build_spoolman_websocket_url,
    describe_error,
)

# Backoff for retrying after a failure (Spoolman lookup, Klipper write, ...):
# 5 s, 10 s, 20 s, 40 s, then every 60 s until it succeeds.
RETRY_MIN_DELAY = 5.0
RETRY_MAX_DELAY = 60.0
# At boot Spoolman often starts after this service (especially on a slow
# Pi), so until it has connected once, the printer console only says it's
# unreachable after this long. Later outages show straight away. The log
# reports every failure immediately.
SPOOLMAN_STARTUP_GRACE = 60.0


class Outcome(enum.IntEnum):
    """How a sync pass ended. A pass reports the most severe of its steps."""

    DONE = 0  # Klipper matches; nothing to do until something changes.
    WAIT = 1  # Blocked on something an event will report (e.g. a reconnect).
    RETRY = 2  # Something failed; try again after a backoff.
    # A result was overtaken while the pass waited for it: run the pass again
    # now, rather than relying on whatever overtook it to wake the worker.
    AGAIN = 3


class LookupState(enum.Enum):
    """The result of the last Spoolman lookup for a spool."""

    FOUND = "found"
    MISSING = "missing"
    FAILED = "failed"


@dataclass(frozen=True)
class Lookup:
    """What is known about one spool from Spoolman."""

    spool_id: str
    state: LookupState
    data: Optional[Dict[str, Any]] = None


def spool_id_from_notification(params: Any) -> Optional[str]:
    """The spool ID in a notify_active_spool_set notification.

    Raises ValueError if there is none, rather than reading it as "no spool".
    """

    if not isinstance(params, dict) or "spool_id" not in params:
        raise ValueError(f"No spool_id in {params!r:.200}")
    return normalize_spool_id(params["spool_id"])


class Spoolman2Klipper:  # pylint: disable=too-many-instance-attributes
    """Moonraker agent that exposes active Spoolman data to Klipper macros."""

    def __init__(self, config: Union[Settings, Mapping[str, Any]]):
        if isinstance(config, Settings):
            settings = config
        else:
            settings, problems = parse_settings(config)
            for problem in problems:
                logging.warning("%s", problem)
        self.settings = settings
        self.retry_min_delay = RETRY_MIN_DELAY
        self.retry_max_delay = RETRY_MAX_DELAY
        self.server_factory: Callable[..., Any] = Server

        # Connections, set while connected (or injected by tests).
        self.moonraker: Optional[MoonrakerClient] = None
        self.spoolman: Optional[SpoolmanClient] = None

        # What should be true, written by the event handlers.
        self._selection: Optional[str] = None
        # False until Moonraker's active spool is known (at startup, and after
        # a reconnect when sync_on_connect is on).
        self._selection_known = False
        self._selection_version = 0
        self._lookup: Optional[Lookup] = None
        self._lookup_stale = False
        # Bumped whenever the selection or the spool data changes, so the
        # worker can tell that a lookup it waited for has been superseded.
        self._data_version = 0

        # What Klipper holds. Every reset bumps the epoch, so a write that
        # completes after Klipper restarted isn't recorded as current.
        self._klipper_epoch = 0
        # Writes go out only while Klipper is ready: a command sent to a
        # Klipper that isn't (shut down, or the printer is powered off)
        # shows as an error in the printer's console.
        self._klipper_ready = False
        self._klipper_state_known = False
        self._macro_variables: Optional[Set[str]] = None
        self._macro_found = False
        # Formatted VALUE= literal last confirmed for each variable.
        self._klipper_values: Dict[str, str] = {}

        self._wake = asyncio.Event()
        self._problems: Dict[str, str] = {}
        # The printer console shows whether Spoolman is reachable: a notice
        # goes out when that changes, and is retried until it gets through.
        self.spoolman_startup_grace = SPOOLMAN_STARTUP_GRACE
        self._spoolman_connected_once = False
        self._spoolman_down_since: Optional[float] = None
        self._spoolman_error = ""
        self._console_says_down = False
        self._console_lock = asyncio.Lock()
        self._background: Set[asyncio.Task] = set()

    # Settings, for logging and backward compatibility.

    @property
    def moonraker_url(self) -> str:
        """Moonraker's websocket URL."""
        return self.settings.moonraker_url

    @property
    def spoolman_url(self) -> str:
        """Spoolman's API URL."""
        return self.settings.spoolman_url

    @property
    def klipper_macro(self) -> str:
        """The holder macro that receives the variables."""
        return self.settings.klipper_macro

    # Event handlers. They only record what changed and wake the worker; they
    # never wait, so events are applied in the order they arrive.

    def _changed(self) -> None:
        self._wake.set()

    def on_active_spool_set(self, *args: Any, **_kwargs: Any) -> None:
        """Moonraker's notify_active_spool_set: the user picked a spool."""

        params = args[0] if args else None
        try:
            spool_id = spool_id_from_notification(params)
        except ValueError:
            # Never read a malformed notification as "no spool selected".
            logging.warning("Ignoring active spool notification: %r", params)
            return
        logging.info("Moonraker active spool changed to %s", spool_id or "none")
        self._select(spool_id, refresh=True)
        self._changed()

    def _select(self, spool_id: Optional[str], refresh: bool) -> None:
        """Record the active spool; refresh=True always looks it up again."""

        self._data_version += 1
        self._selection = spool_id
        self._selection_known = True
        self._selection_version += 1
        if refresh:
            self._lookup_stale = True

    def on_spoolman_event(self, event: Any) -> None:
        """An event from Spoolman's websocket (spools, filaments, vendors)."""

        if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
            return
        resource = event.get("resource")
        if resource == "spool":
            self._on_spool_event(event.get("type"), event["payload"])
        elif resource in ("filament", "vendor"):
            self._on_filament_or_vendor_event(resource, event["payload"])

    def _on_spool_event(self, event_type: Any, payload: Dict[str, Any]) -> None:
        try:
            spool_id = normalize_spool_id(payload.get("id"))
        except ValueError:
            return
        # Compared with the last known selection even while a reconnect is
        # confirming it: dropping the event could leave stale data behind.
        if spool_id is None or spool_id != self._selection:
            return

        if event_type in ("added", "updated"):
            # Moonraker reports filament usage every few seconds while
            # printing, and each report triggers this event. Log at debug
            # level; the worker logs when a variable actually changes.
            logging.debug("Spoolman updated active spool %s", spool_id)
            if isinstance(payload.get("filament"), dict):
                current = self._current_lookup()
                unchanged = (
                    current is not None
                    and current.data is not None
                    and extract_spool_variables(current.data)
                    == extract_spool_variables(payload)
                )
                self._lookup = Lookup(spool_id, LookupState.FOUND, payload)
                self._lookup_stale = False
                self._report("lookup", None)
                if unchanged:
                    # E.g. a usage report: nothing Klipper holds changed, so
                    # a lookup running now is still good. Waking the worker
                    # would also restart its backoff.
                    return
            else:
                # Without the nested filament every field would be reset to
                # its default, so look the spool up instead.
                self._lookup_stale = True
        elif event_type == "deleted":
            logging.info("Spoolman deleted active spool %s", spool_id)
            self._lookup = Lookup(spool_id, LookupState.MISSING)
            self._lookup_stale = False
            self._report("lookup", None)
        else:
            return
        self._data_version += 1
        self._changed()

    def _on_filament_or_vendor_event(
        self, resource: str, payload: Dict[str, Any]
    ) -> None:
        """Most variables come from the spool's filament and its vendor.

        Spoolman reports an edit to those only as a filament or vendor event,
        not as an event for the spools using them, so look the spool up again.
        """

        lookup = self._current_lookup()
        if lookup is None or lookup.data is None:
            if self._selection is not None:
                # The spool's data isn't known yet, and a lookup running now
                # may have been answered before this edit: look it up again.
                self._lookup_stale = True
                self._data_version += 1
                self._changed()
            return
        filament = lookup.data.get("filament")
        if not isinstance(filament, dict):
            return
        related = filament if resource == "filament" else filament.get("vendor")
        if not isinstance(related, dict) or related.get("id") is None:
            return
        try:
            if normalize_spool_id(payload.get("id")) != normalize_spool_id(
                related.get("id")
            ):
                return
        except ValueError:
            return
        logging.info(
            "Spoolman changed %s %s of the active spool; looking it up again",
            resource,
            related.get("id"),
        )
        self._lookup_stale = True
        self._data_version += 1
        self._changed()

    def on_spoolman_connected(self) -> None:
        """The Spoolman websocket (re)connected; events may have been missed."""

        logging.info("Connected to Spoolman websocket: %s", self._spoolman_ws_url())
        self._report("spoolman", None)
        if self._selection is not None:
            self._lookup_stale = True
            self._data_version += 1
        self._changed()
        self._spoolman_down_since = None
        self._spoolman_connected_once = True
        self._console_needs_update()

    def on_klippy_ready(self, *_args: Any, **_kwargs: Any) -> None:
        """Klipper (re)started: its macro variables are back to their defaults."""

        logging.info("Klipper is ready; refreshing %s macro state", self.klipper_macro)
        self._reset_klipper_state()
        self._klipper_ready = True
        self._klipper_state_known = True
        self._changed()
        self._console_needs_update()

    def on_klippy_unavailable(self, *_args: Any, **_kwargs: Any) -> None:
        """Klipper shut down or disconnected: wait for it to be ready again."""

        logging.info("Klipper disconnected or shut down; waiting for it to be ready")
        self._reset_klipper_state()
        self._klipper_ready = False
        self._klipper_state_known = True
        self._changed()

    @staticmethod
    def on_spoolman_status_changed(*args: Any, **_kwargs: Any) -> None:
        """Moonraker's own Spoolman connection state, for the log only."""

        params = args[0] if args else None
        connected = (
            params.get("spoolman_connected") if isinstance(params, dict) else None
        )
        logging.info("Moonraker reports Spoolman connection status: %s", connected)

    def on_moonraker_connected(self, client: MoonrakerClient) -> None:
        """A new Moonraker connection is up."""

        self.moonraker = client
        # A disconnect can hide a Klipper restart and its ready notification,
        # and a spool change made in the meantime; Klipper's state is asked
        # for before writing.
        self._reset_klipper_state()
        if self.settings.sync_on_connect:
            self._selection_known = False
            self._selection_version += 1
        self._changed()
        self._console_needs_update()

    def on_moonraker_disconnected(self, client: MoonrakerClient) -> None:
        """The Moonraker connection closed."""

        if self.moonraker is client:
            self.moonraker = None
            self._reset_klipper_state()

    def _reset_klipper_state(self) -> None:
        self._klipper_epoch += 1
        self._klipper_ready = False
        self._klipper_state_known = False
        self._klipper_values.clear()
        self._macro_variables = None
        self._macro_found = False

    def _moonraker_handlers(self) -> Dict[str, Callable[..., Any]]:
        return {
            "notify_active_spool_set": self.on_active_spool_set,
            "notify_klippy_ready": self.on_klippy_ready,
            "notify_klippy_shutdown": self.on_klippy_unavailable,
            "notify_klippy_disconnected": self.on_klippy_unavailable,
            "notify_spoolman_status_changed": self.on_spoolman_status_changed,
        }

    # The worker.

    async def sync(self) -> Outcome:
        """Run sync passes until one completes without being superseded."""

        while True:
            self._wake.clear()
            try:
                outcome = await self._sync_pass()
            except Exception:  # pylint: disable=broad-exception-caught
                # A bug must not stop the service; retry with the backoff.
                logging.exception("Unexpected error while syncing spool data")
                outcome = Outcome.RETRY
            if outcome is not Outcome.AGAIN and not self._wake.is_set():
                return outcome

    async def _sync_pass(self) -> Outcome:
        outcome = await self._learn_selection()
        if outcome is not Outcome.DONE:
            return outcome
        lookup_outcome = await self._refresh_lookup()
        if lookup_outcome is None:
            return Outcome.AGAIN
        return max(lookup_outcome, await self._write_klipper())

    async def _learn_selection(self) -> Outcome:
        """Ask Moonraker for the active spool if it isn't known."""

        if self._selection_known:
            return Outcome.DONE
        client = self.moonraker
        if client is None or not self.settings.sync_on_connect:
            # Learned from the next notification (or connection) instead.
            return Outcome.WAIT

        version = self._selection_version
        try:
            spool_id = await client.get_active_spool_id()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            error = describe_error(exc)
            if "Method not found" in error:
                error += " (is [spoolman] set up in moonraker.conf?)"
            self._report(
                "selection", f"Unable to query Moonraker's active spool: {error}"
            )
            return Outcome.RETRY
        self._report("selection", None)
        if version != self._selection_version or client is not self.moonraker:
            return Outcome.AGAIN  # A notification or reconnect overtook it.
        logging.info("Moonraker's active spool is %s", spool_id or "none")
        lookup = self._lookup
        known_good = (
            lookup is not None
            and lookup.spool_id == spool_id
            and lookup.state is LookupState.FOUND
        )
        # The Spoolman websocket keeps a found spool's data current, so a
        # reconnect to Moonraker alone doesn't need a new lookup.
        self._select(spool_id, refresh=not known_good)
        return Outcome.DONE

    def _current_lookup(self) -> Optional[Lookup]:
        lookup = self._lookup
        if lookup is None or lookup.spool_id != self._selection:
            return None
        return lookup

    async def _refresh_lookup(self) -> Optional[Outcome]:
        """Fetch the active spool if needed. None means superseded."""

        spool_id = self._selection
        current = self._current_lookup()
        if spool_id is None or (current is not None and not self._lookup_stale):
            return Outcome.DONE
        if self.spoolman is None:
            return Outcome.WAIT

        version = self._data_version
        log = logging.debug if "lookup" in self._problems else logging.info
        log("Fetching Spoolman data for spool %s", spool_id)
        error: Optional[str] = None
        data: Optional[Dict[str, Any]] = None
        try:
            data = await self.spoolman.fetch_spool(spool_id)
        except SpoolmanError as exc:
            error = str(exc)
        if version != self._data_version:
            logging.debug("Discarding Spoolman data for spool %s: superseded", spool_id)
            return None

        if error is None:
            self._lookup_stale = False
            self._report("lookup", None)
            if data is None:
                logging.warning(
                    "Spool %s does not exist in Spoolman; clearing Klipper variables",
                    spool_id,
                )
                self._lookup = Lookup(spool_id, LookupState.MISSING)
            else:
                self._lookup = Lookup(spool_id, LookupState.FOUND, data)
            return Outcome.DONE

        if current is not None and current.state is LookupState.FOUND:
            # Klipper holds this spool's data, which is still the best there
            # is: keep it (e.g. a refresh after a reconnect) and retry.
            self._report(
                "lookup",
                f"Refreshing spool {spool_id} from Spoolman failed: {error}; "
                "keeping its current values",
            )
        else:
            # Don't leave the previous spool's data in Klipper: macros would
            # silently use the wrong material and temperatures.
            self._report(
                "lookup",
                f"Looking up spool {spool_id} in Spoolman failed: {error}; "
                "clearing Klipper variables until it succeeds",
            )
            self._lookup = Lookup(spool_id, LookupState.FAILED)
        return Outcome.RETRY

    def desired_values(self) -> Optional[Dict[str, Any]]:
        """The values Klipper should hold, or None if that isn't known yet."""

        if not self._selection_known:
            return None
        if self._selection is None:
            return {**SPOOL_VARS_DEFAULT, STATUS_VARIABLE: STATUS_NONE}
        lookup = self._current_lookup()
        if lookup is None:
            return None
        if lookup.state is LookupState.FOUND and lookup.data is not None:
            values = extract_spool_variables(lookup.data)
            return {**values, STATUS_VARIABLE: STATUS_OK}
        status = STATUS_NONE if lookup.state is LookupState.MISSING else STATUS_ERROR
        return {**SPOOL_VARS_DEFAULT, STATUS_VARIABLE: status}

    async def _detect_macro(self, client: MoonrakerClient) -> Optional[Outcome]:
        """Find the holder macro's variables. None means superseded."""

        epoch = self._klipper_epoch
        try:
            variables = await client.get_macro_variables(self.klipper_macro)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self._report(
                "macro",
                f"Unable to read Klipper macro {self.klipper_macro}: "
                f"{describe_error(exc)}",
            )
            return Outcome.RETRY
        if epoch != self._klipper_epoch or client is not self.moonraker:
            return None

        self._macro_variables = variables or set()
        self._macro_found = variables is not None
        if variables is None:
            # Klipper reports a config change with a restart, which wakes us.
            self._report(
                "macro",
                f"Klipper macro {self.klipper_macro} was not found; add it to "
                "your Klipper config (the name is case-sensitive)",
            )
            return Outcome.WAIT
        self._report("macro", None)
        logging.info(
            "Detected Klipper macro %s with %s variable(s): %s",
            self.klipper_macro,
            len(variables),
            ", ".join(sorted(variables)),
        )
        if not variables & ALL_VARIABLES:
            logging.warning(
                "Klipper macro %s defines none of the variables %s",
                self.klipper_macro,
                ", ".join(sorted(ALL_VARIABLES)),
            )
        return Outcome.DONE

    async def _write_klipper(self) -> Outcome:
        """Write the values that differ from what Klipper holds."""

        client = self.moonraker
        if self.desired_values() is None:
            return Outcome.DONE
        if client is None:
            return Outcome.WAIT
        blocked = await self._ensure_klipper_ready(client)
        if blocked is None:
            blocked = await self._ensure_macro(client)
        if blocked is not None:
            return blocked

        # Worked out only now: the checks above wait on Moonraker, and the spool
        # may have changed meanwhile. Nothing waits between here and the write.
        desired = self.desired_values()
        if desired is None:
            return Outcome.AGAIN  # A newer spool needs a lookup first.
        macro_variables = self._macro_variables or set()
        changes = {
            name: format_value(value)
            for name, value in desired.items()
            if name in macro_variables
            and self._klipper_values.get(name) != format_value(value)
        }
        if not changes:
            return Outcome.DONE
        return await self._run_changes(client, desired, changes)

    async def _ensure_klipper_ready(self, client: MoonrakerClient) -> Optional[Outcome]:
        """Find out whether Klipper is ready; None when ready to write."""

        if not self._klipper_state_known:
            epoch = self._klipper_epoch
            try:
                state = await client.get_klippy_state()
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._report(
                    "klippy", f"Unable to query Klipper's state: {describe_error(exc)}"
                )
                return Outcome.RETRY
            self._report("klippy", None)
            if epoch != self._klipper_epoch or client is not self.moonraker:
                return Outcome.AGAIN
            self._klipper_state_known = True
            self._klipper_ready = state == "ready"
            if not self._klipper_ready:
                logging.info("Klipper is %s; waiting for it to be ready", state)
        # Moonraker's ready notification wakes the worker.
        return None if self._klipper_ready else Outcome.WAIT

    async def _ensure_macro(self, client: MoonrakerClient) -> Optional[Outcome]:
        """Make sure the macro's variables are known; None when ready to write."""

        if self._macro_variables is None:
            detected = await self._detect_macro(client)
            if detected is None:
                return Outcome.AGAIN
            if detected is not Outcome.DONE:
                return detected
        return None if self._macro_found else Outcome.WAIT

    async def _run_changes(
        self,
        client: MoonrakerClient,
        desired: Mapping[str, Any],
        changes: Dict[str, str],
    ) -> Outcome:
        """Write the changed variables in one script and record the result."""

        script = build_script(
            self.klipper_macro, ((name, desired[name]) for name in changes)
        )
        for line in script.splitlines():
            logging.info("Run in Klipper: %s", line)
        epoch = self._klipper_epoch
        try:
            await client.run_script(script)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # A timed-out script may still run in Klipper later, so the values
            # it sets are unknown: forget them, so they are written again.
            for name in changes:
                self._klipper_values.pop(name, None)
            self._report(
                "write",
                f"Updating Klipper macro {self.klipper_macro} failed: "
                f"{describe_error(exc)}",
            )
            return Outcome.RETRY
        self._report("write", None)
        if epoch == self._klipper_epoch and client is self.moonraker:
            self._klipper_values.update(changes)
        logging.info(
            "Updated %s Klipper variable(s) for macro %s",
            len(changes),
            self.klipper_macro,
        )
        return Outcome.DONE

    async def _wait_for_change(self, timeout: Optional[float]) -> bool:
        """Wait for an event; True if one arrived, False if timeout passed."""

        if timeout is None:
            await self._wake.wait()
            return True
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def worker(self) -> None:
        """Sync forever, retrying failures with a capped backoff."""

        delay: Optional[float] = None
        while True:
            outcome = await self.sync()
            if outcome is Outcome.RETRY:
                delay = (
                    self.retry_min_delay
                    if delay is None
                    else min(delay * 2, self.retry_max_delay)
                )
            else:
                delay = None
            if await self._wait_for_change(delay):
                # Something changed: start any new backoff from the minimum.
                delay = None

    # Logging of ongoing problems: once when they start or change, then at
    # debug level, and once when they clear.

    def _report(self, key: str, problem: Optional[str]) -> None:
        previous = self._problems.get(key)
        if problem is None:
            if previous is not None:
                del self._problems[key]
                logging.info("Resolved: %s", previous)
        elif problem != previous:
            self._problems[key] = problem
            logging.warning("%s", problem)
        else:
            logging.debug("%s", problem)

    # Connections.

    def _spoolman_ws_url(self) -> str:
        return build_spoolman_websocket_url(self.spoolman_url)

    async def moonraker_session(self, session: Optional[aiohttp.ClientSession]) -> None:
        """Run one Moonraker connection until it closes."""

        # While Moonraker is unreachable, every attempt fails the same way.
        log = logging.debug if "moonraker" in self._problems else logging.info
        log("Connecting to Moonraker websocket: %s", self.moonraker_url)
        client = MoonrakerClient(
            self.moonraker_url,
            session,
            request_timeout=self.settings.request_timeout,
            gcode_timeout=self.settings.gcode_timeout,
            server_factory=self.server_factory,
        )
        read_task: Optional[asyncio.Task] = None
        try:
            read_task = await client.connect(self._moonraker_handlers())
            logging.info("Connected to Moonraker websocket")
            self._report("moonraker", None)
            self.on_moonraker_connected(client)
            await read_task
        finally:
            self.on_moonraker_disconnected(client)
            if read_task is not None and not read_task.done():
                read_task.cancel()
            await client.close()
            if read_task is not None:
                logging.info("Moonraker websocket disconnected")

    async def moonraker_loop(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        max_cycles: Optional[int] = None,
    ) -> None:
        """Keep a Moonraker connection open, reconnecting when it drops."""

        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            try:
                await self.moonraker_session(session)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._report(
                    "moonraker",
                    f"Moonraker connection to {self.moonraker_url} failed: "
                    f"{describe_error(exc)}",
                )
            if max_cycles is None or cycles < max_cycles:
                await asyncio.sleep(self.settings.reconnect_delay)

    async def spoolman_loop(self, max_cycles: Optional[int] = None) -> None:
        """Keep the Spoolman websocket open, reconnecting when it drops."""

        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            try:
                if self.spoolman is None:
                    raise RuntimeError("Spoolman client is not set up")
                await self.spoolman.listen(
                    self.on_spoolman_connected, self.on_spoolman_event
                )
                logging.info("Spoolman websocket disconnected")
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._report(
                    "spoolman",
                    f"Spoolman websocket cycle failed: {describe_error(exc)}",
                )
                if self._spoolman_down_since is None:
                    self._spoolman_down_since = self._now()
                self._spoolman_error = describe_error(exc)
                await self._update_console()
            if max_cycles is None or cycles < max_cycles:
                await asyncio.sleep(self.settings.reconnect_delay)

    # Printer console notices for the Spoolman connection.

    async def _notify_ui(self, message: str, kind: str) -> bool:
        client = self.moonraker
        if client is None:
            logging.debug("Skipping console notice; Moonraker is not connected")
            return False
        try:
            await client.respond(message, kind)
        except asyncio.TimeoutError:
            # Klipper is busy with a long command (e.g. heating) and will show
            # the notice when it's done. Count it as sent, or every reconnect
            # attempt would queue another copy.
            logging.info("Console notice is queued behind a long-running command")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # E.g. Klipper isn't connected to Moonraker. Retried on the next
            # attempt and when Klipper is back, so log it once.
            self._report(
                "notice", f"Unable to show a console notice: {describe_error(exc)}"
            )
            return False
        self._report("notice", None)
        return True

    @staticmethod
    def _now() -> float:
        return time.monotonic()

    def _console_should_say_down(self) -> bool:
        """Whether the console should say Spoolman is unreachable."""

        since = self._spoolman_down_since
        if since is None:
            return False
        if self._spoolman_connected_once:
            return True
        return self._now() - since >= self.spoolman_startup_grace

    def _console_needs_update(self) -> None:
        """Retry an outstanding console notice in the background."""

        if self._console_should_say_down() != self._console_says_down:
            self._spawn(self._update_console())

    async def _update_console(self) -> None:
        """Make the console's last Spoolman notice match Spoolman's state.

        Notices alternate between "unable to connect" and "reconnected", so a
        notice that couldn't be shown is never followed by a misleading one.
        """

        async with self._console_lock:
            # Checked again after each notice: Spoolman may have come back (or
            # gone) while one was being shown, e.g. while Klipper was busy.
            while True:
                down = self._console_should_say_down()
                if down == self._console_says_down:
                    return
                if down:
                    message = (
                        f"{PROGNAME}: Unable to connect to Spoolman at "
                        f"{self._spoolman_ws_url()}: {self._spoolman_error}"
                    )
                    shown = await self._notify_ui(message, "error")
                else:
                    shown = await self._notify_ui(
                        f"{PROGNAME}: Reconnected to Spoolman", "echo"
                    )
                if not shown:
                    return
                self._console_says_down = down

    def _spawn(self, coro: Any) -> None:
        """Run a notice in the background, keeping a reference until done."""

        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # Running.

    async def run_async(self) -> None:
        """Run the service until cancelled."""

        async with aiohttp.ClientSession() as session:
            self.spoolman = SpoolmanClient(
                self.spoolman_url, session, self.settings.request_timeout
            )
            tasks = [
                asyncio.create_task(self.worker()),
                asyncio.create_task(self.moonraker_loop(session)),
                asyncio.create_task(self.spoolman_loop()),
            ]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in (*tasks, *self._background):
                    task.cancel()
                await asyncio.gather(*tasks, *self._background, return_exceptions=True)

    async def _run_until_stopped(self) -> None:
        main_task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        for stop_signal in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(stop_signal, main_task.cancel)  # type: ignore[union-attr]
            except (NotImplementedError, RuntimeError):
                pass  # Not supported here (e.g. Windows); the default applies.
        try:
            await self.run_async()
        except asyncio.CancelledError:
            logging.info("Stopping %s", PROGNAME)

    def run(self) -> None:
        """Run the service until it is stopped (SIGTERM or Ctrl-C)."""

        # asyncio.get_event_loop() without a running loop is deprecated and
        # raises on Python 3.14+; asyncio.run() creates and closes the loop.
        asyncio.run(self._run_until_stopped())
