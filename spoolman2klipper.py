#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronise active Spoolman filament data into Klipper macro variables."""

import asyncio
import json
import logging
import os
import sys
from typing import Any, Dict, Optional, Set, Union
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from jsonrpc_websocket import Server
import toml


PROGNAME = "spoolman2klipper"
CFG_DIR = "~/.config/" + PROGNAME
CFG_FILE = PROGNAME + ".cfg"
DEFAULT_KLIPPER_MACRO = "SPOOLMAN"
LOG_FILE = PROGNAME + ".log"
# Backoff for retrying a Spoolman lookup that failed (timeout, 5xx, ...):
# 5 s, 10 s, 20 s, 40 s, then every 60 s until it succeeds.
LOOKUP_RETRY_MIN_DELAY = 5.0
LOOKUP_RETRY_MAX_DELAY = 60.0
LOG_MARKER_FILES = ("klippy.log", "moonraker.log", "crowsnest.log")
LOG_DIR_CANDIDATES = (
    "~/printer_data/logs",
    "~/klipper_logs",
    "~/logs",
)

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


class Spoolman2Klipper:  # pylint: disable=too-many-instance-attributes
    """Moonraker agent that exposes active Spoolman data to Klipper macros."""

    def __init__(self, config: Dict[str, Any]):
        service_config = config[PROGNAME]
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.moonraker_server: Optional[Server] = None
        self.moonraker_url = service_config["moonraker_url"].rstrip("/")
        self.spoolman_url = service_config["spoolman_url"].rstrip("/")
        self.spoolman_ws_url = self.build_spoolman_websocket_url(self.spoolman_url)
        self.klipper_macro = service_config.get(
            "klipper_macro", DEFAULT_KLIPPER_MACRO
        )
        self.sync_on_connect = service_config.get("sync_on_connect", True)
        self.reconnect_delay = float(service_config.get("reconnect_delay", 2.0))
        self.request_timeout = float(service_config.get("request_timeout", 5.0))
        # How long to wait for Klipper to run one G-code command. Klipper queues
        # commands behind long-running ones (e.g. heating in a start macro), so
        # this is deliberately generous; it only stops a lost request from
        # blocking later updates forever.
        self.gcode_timeout = float(service_config.get("gcode_timeout", 300.0))
        self.server_factory = Server
        self.is_closing = False
        self.macro_variables: Optional[Set[str]] = None
        self.last_klipper_values: Dict[str, Any] = {}
        self.active_spool_id: Optional[str] = None
        self.active_spool_data: Optional[Dict[str, Any]] = None
        self.spoolman_connection_warning_sent = False
        # Moonraker notifications and Spoolman events are handled in separate,
        # concurrent tasks. This lock serialises everything that reads the
        # active spool and writes Klipper variables, so an older, slower
        # lookup can never overwrite data for a newer spool.
        self.sync_lock = asyncio.Lock()
        # True while the active spool's lookup has failed and is being retried.
        self.lookup_failed = False
        self.lookup_retry_task: Optional[asyncio.Task] = None

    def extract_spool_variables(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Flatten the Spoolman spool payload into Klipper macro variables."""

        filament: Dict[str, Any] = data.get("filament") or {}
        vendor = filament.get("vendor") or {}
        if not isinstance(vendor, dict):
            vendor = {}

        return {
            "spool_id": data.get("id", SPOOL_VARS_DEFAULT["spool_id"]),
            "filament_name": filament.get("name")
            or SPOOL_VARS_DEFAULT["filament_name"],
            "material": filament.get("material") or SPOOL_VARS_DEFAULT["material"],
            "vendor": vendor.get("name") or SPOOL_VARS_DEFAULT["vendor"],
            "color": filament.get("color_hex") or SPOOL_VARS_DEFAULT["color"],
            "extruder_temp": filament.get("settings_extruder_temp")
            or SPOOL_VARS_DEFAULT["extruder_temp"],
            "bed_temp": filament.get("settings_bed_temp")
            or SPOOL_VARS_DEFAULT["bed_temp"],
            "diameter": filament.get("diameter") or SPOOL_VARS_DEFAULT["diameter"],
            "density": filament.get("density") or SPOOL_VARS_DEFAULT["density"],
            "filament_weight": filament.get("weight")
            or SPOOL_VARS_DEFAULT["filament_weight"],
        }

    def format_set_variable_gcode(self, variable_name: str, value: Any) -> str:
        """Build a SET_GCODE_VARIABLE command for one Klipper macro variable."""

        if isinstance(value, str):
            safe_value = self._sanitise_gcode_string(value)
            formatted_value = f"\"'{safe_value}'\""
        else:
            formatted_value = str(value)

        return (
            f"SET_GCODE_VARIABLE MACRO={self.klipper_macro} "
            f"VARIABLE={variable_name} VALUE={formatted_value}"
        )

    async def push_klipper_variables(self, variables: Dict[str, Any]) -> None:
        """Push supported variables into Klipper, skipping undefined variables."""

        if self.moonraker_server is None:
            logging.debug("Skipping Klipper variable push; Moonraker is not connected")
            return
        if self.macro_variables is None:
            await self.detect_macro_variables()
            if self.macro_variables is None:
                logging.info(
                    "Skipping Klipper variable push; macro %s is not available",
                    self.klipper_macro,
                )
                return

        sent_count = 0
        skipped_variables = []
        unchanged_variables = []
        failed_variables = []
        for variable_name, value in variables.items():
            if variable_name not in self.macro_variables:
                skipped_variables.append(variable_name)
                logging.debug(
                    "Skipping variable %s; macro %s does not define it",
                    variable_name,
                    self.klipper_macro,
                )
                continue

            if (
                variable_name in self.last_klipper_values
                and self.last_klipper_values[variable_name] == value
            ):
                unchanged_variables.append(variable_name)
                continue

            script = self.format_set_variable_gcode(variable_name, value)
            try:
                await self._run_gcode(script)
                # Cache only confirmed writes. A failed value remains dirty so the
                # next Spoolman event retries it instead of silently losing state.
                self.last_klipper_values[variable_name] = value
                sent_count += 1
            except Exception as exc:  # pylint: disable=broad-exception-caught
                # A timed-out write may still run in Klipper later, so the
                # value Klipper holds is unknown: forget it, so the next push
                # resends instead of skipping a value that only looks current.
                self.last_klipper_values.pop(variable_name, None)
                failed_variables.append(variable_name)
                logging.warning(
                    "Failed to update Klipper variable %s: %s",
                    variable_name,
                    exc,
                )

        if sent_count == 0 and unchanged_variables and not failed_variables:
            logging.debug(
                "Klipper variables for macro %s are unchanged; skipped %s undefined",
                self.klipper_macro,
                len(skipped_variables),
            )
            return

        if sent_count == 0:
            logging.warning(
                "No Klipper variables were updated for macro %s; expected one of %s, "
                "detected %s, skipped %s, failed %s",
                self.klipper_macro,
                sorted(variables.keys()),
                sorted(self.macro_variables),
                sorted(skipped_variables),
                sorted(failed_variables),
            )
        else:
            logging.info(
                "Updated %s Klipper variable(s) for macro %s; skipped %s, failed %s",
                sent_count,
                self.klipper_macro,
                len(skipped_variables),
                len(failed_variables),
            )

    async def notify_active_spool_set(self, params: Dict[str, Any]) -> None:
        """Handle Moonraker's active spool notification payload."""

        spool_id = params.get("spool_id")
        logging.info("Moonraker active spool changed to %s", spool_id)
        # Record the newest selection before waiting for the lock, so a sync
        # that is already running can tell it has been superseded.
        self.active_spool_id = normalize_spool_id(spool_id)
        async with self.sync_lock:
            await self._sync_active_spool()

    async def _sync_active_spool(self) -> None:
        """Fetch the current active spool and push it to Klipper.

        Must be called with ``sync_lock`` held.
        """

        spool_id = self.active_spool_id
        self._stop_lookup_retry()
        if spool_id is None:
            self.active_spool_data = None
            logging.info("Clearing Klipper spool variables")
            await self.push_klipper_variables(SPOOL_VARS_DEFAULT)
            return

        logging.info("Fetching Spoolman data for active spool %s", spool_id)
        spool_data = await self.fetch_spool_info(spool_id)
        if self.active_spool_id != spool_id:
            logging.info(
                "Active spool changed to %s while fetching spool %s; discarding it",
                self.active_spool_id,
                spool_id,
            )
            return

        if spool_data is None:
            logging.info("Spool ID %s not found, clearing Klipper variables", spool_id)
            self.active_spool_data = None
            await self.push_klipper_variables(SPOOL_VARS_DEFAULT)
            return

        if isinstance(spool_data, Exception):
            current = self.active_spool_data or {}
            if normalize_spool_id(current.get("id")) == spool_id:
                # The cached data for this spool is still correct: keep it.
                # Push it too, since after a Moonraker reconnect Klipper may
                # have restarted unseen; values it already holds are skipped.
                logging.warning(
                    "Attempt to refresh Spoolman data for spool %s failed: %s; "
                    "keeping its current values",
                    spool_id,
                    spool_data,
                )
                await self.push_klipper_variables(self.extract_spool_variables(current))
                return
            # Don't leave the previous spool's data in Klipper: macros would
            # silently use the wrong material/temperatures. Clear it instead and
            # retry, both with a backoff and when the Spoolman websocket
            # reconnects (the HTTP lookup can fail while the websocket is up).
            logging.warning(
                "Attempt to fetch Spoolman data for spool %s failed: %s; "
                "clearing Klipper variables until Spoolman is reachable",
                spool_id,
                spool_data,
            )
            self.active_spool_data = None
            self.lookup_failed = True
            self._schedule_lookup_retry()
            await self.push_klipper_variables(SPOOL_VARS_DEFAULT)
            return

        self.active_spool_data = spool_data
        logging.info("Updating Klipper spool variables for active spool %s", spool_id)
        await self.push_klipper_variables(self.extract_spool_variables(spool_data))

    async def resync_if_needed(self) -> None:
        """Retry the active spool lookup if the last attempt did not succeed."""

        async with self.sync_lock:
            if self.active_spool_id is not None and self.active_spool_data is None:
                logging.info(
                    "Retrying Spoolman lookup for spool %s", self.active_spool_id
                )
                await self._sync_active_spool()

    def _stop_lookup_retry(self) -> None:
        """Mark the lookup as no longer failed and stop a pending retry.

        A new failure then starts a fresh backoff instead of waiting out the
        previous one. The retry loop never cancels itself: a sync it runs
        just clears the flag, and the loop exits on its next check.
        """

        self.lookup_failed = False
        task = self.lookup_retry_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            # Cancellation only completes later; forget the task now so a
            # failure in this same sync can start a fresh retry loop.
            self.lookup_retry_task = None

    def _schedule_lookup_retry(self) -> None:
        """Start the retry loop for a failed lookup, unless it is running."""

        if self.lookup_retry_task is None or self.lookup_retry_task.done():
            self.lookup_retry_task = asyncio.create_task(self._lookup_retry_loop())

    async def _lookup_retry_loop(self) -> None:
        """Retry a failed lookup with a capped exponential backoff.

        Stops once a lookup succeeds, the spool is cleared or deleted, or the
        service is closing.
        """

        delay = LOOKUP_RETRY_MIN_DELAY
        while self.lookup_failed and not self.is_closing:
            await asyncio.sleep(delay)
            await self.resync_if_needed()
            delay = min(delay * 2, LOOKUP_RETRY_MAX_DELAY)

    async def fetch_spool_info(
        self, spool_id: Union[int, str]
    ) -> Optional[Union[Dict[str, Any], Exception]]:
        """Fetch one spool from the configured Spoolman HTTP API."""

        if self.http_session is None:
            raise RuntimeError("HTTP session is not initialised")

        try:
            async with self.http_session.get(
                f"{self.spoolman_url}/v1/spool/{spool_id}",
                timeout=self.request_timeout,
            ) as response:
                if response.status == 404:
                    return None
                if response.status == 200:
                    return await response.json()
                return Exception(await response.text())
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            return exc

    async def handle_spoolman_event(self, event: Dict[str, Any]) -> None:
        """Handle one event from Spoolman's spool websocket."""

        if event.get("resource") != "spool":
            return

        payload = event.get("payload") or {}
        if not isinstance(payload, dict):
            return

        spool_id = payload.get("id")
        if normalize_spool_id(spool_id) != normalize_spool_id(self.active_spool_id):
            return

        event_type = event.get("type")
        async with self.sync_lock:
            # The active spool may have changed while waiting for the lock.
            if normalize_spool_id(spool_id) != normalize_spool_id(self.active_spool_id):
                return
            if event_type == "updated":
                logging.info("Spoolman updated active spool %s", spool_id)
                self.active_spool_data = payload
                self._stop_lookup_retry()
                await self.push_klipper_variables(self.extract_spool_variables(payload))
            elif event_type == "deleted":
                logging.info(
                    "Spoolman deleted active spool %s; clearing Klipper state", spool_id
                )
                self.active_spool_id = None
                self.active_spool_data = None
                self._stop_lookup_retry()
                await self.push_klipper_variables(SPOOL_VARS_DEFAULT)

    async def handle_spoolman_status_changed(self, params: Dict[str, Any]) -> None:
        """Log Moonraker's view of its Spoolman connection state."""

        logging.info(
            "Moonraker reports Spoolman connection status: %s",
            params.get("spoolman_connected"),
        )

    async def handle_klippy_ready(self, *_args: Any, **_kwargs: Any) -> None:
        """Refresh macro state after Klipper becomes ready."""

        logging.info("Klipper is ready; refreshing %s macro state", self.klipper_macro)
        async with self.sync_lock:
            # Klipper macro variables are volatile across restarts, so values
            # confirmed before this ready event cannot be trusted even if their
            # data is unchanged.
            self.last_klipper_values.clear()
            await self.detect_macro_variables()
            if self.active_spool_data is not None:
                await self.push_klipper_variables(
                    self.extract_spool_variables(self.active_spool_data)
                )
                return
        # Outside the lock: sync_current_active_spool takes it itself.
        if self.sync_on_connect:
            await self.sync_current_active_spool()

    async def handle_klippy_disconnected(self, *_args: Any, **_kwargs: Any) -> None:
        """Clear cached macro metadata after Klipper disconnects or shuts down."""

        logging.info("Klipper disconnected or shut down; clearing macro metadata cache")
        self.macro_variables = None

    async def detect_macro_variables(self) -> None:
        """Detect the configured Klipper macro and its available variables."""

        if self.moonraker_server is None:
            self.macro_variables = None
            return

        try:
            objects = await self.moonraker_server.printer.objects.list()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning("Unable to list Klipper objects: %s", exc)
            self.macro_variables = None
            return

        macro_key = f"gcode_macro {self.klipper_macro}"
        if macro_key not in objects.get("objects", []):
            logging.info("Klipper macro %s was not found", self.klipper_macro)
            self.macro_variables = None
            return

        try:
            result = await self.moonraker_server.printer.objects.query(
                objects={macro_key: None}
            )
            status = result.get("status", result)
            macro_state = status.get(macro_key, {})
            self.macro_variables = {
                normalize_macro_variable_name(variable_name)
                for variable_name in macro_state.keys()
            }
            logging.info(
                "Detected Klipper macro %s with %s variable(s): %s",
                self.klipper_macro,
                len(self.macro_variables),
                ", ".join(sorted(self.macro_variables)),
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning(
                "Detected macro %s but could not query variables: %s",
                self.klipper_macro,
                exc,
            )
            self.macro_variables = None

    async def sync_current_active_spool(self) -> None:
        """Optionally pull Moonraker's current active spool on service startup."""

        if self.moonraker_server is None:
            return

        try:
            response = await self.moonraker_server.server.spoolman.get_spool_id()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning("Unable to query current Moonraker active spool: %s", exc)
            return

        spool_id = self.parse_spool_id_response(response)
        logging.info("Moonraker current active spool is %s", spool_id)
        await self.notify_active_spool_set({"spool_id": spool_id})

    async def _run_gcode(self, script: str) -> None:
        """Run one G-code script through Moonraker."""

        logging.info("Run in Klipper: %s", script)
        # Bounded wait, so a request lost in a dropped connection cannot block
        # later updates forever.
        await asyncio.wait_for(
            self.moonraker_server.printer.gcode.script(  # type: ignore[union-attr]
                script=script,
                _notification=False,
            ),
            timeout=self.gcode_timeout,
        )

    async def _notify_mainsail(self, message: str, message_type: str = "error") -> bool:
        """Send a RESPOND message that printer web UIs can surface."""

        if self.moonraker_server is None:
            logging.debug("Skipping Mainsail notification; Moonraker is not connected")
            return False

        safe_message = self._sanitise_gcode_string(message)
        script = f'RESPOND TYPE={message_type} MSG="{safe_message}"'
        try:
            await self._run_gcode(script)
            return True
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning("Failed to send Mainsail notification: %s", exc)
            return False

    async def _notify_spoolman_connection_failure(self, exc: Exception) -> None:
        """Warn the UI once while Spoolman remains unreachable."""

        if self.spoolman_connection_warning_sent:
            return

        message = (
            f"{PROGNAME}: Unable to connect to Spoolman at "
            f"{self.spoolman_ws_url}: {exc}"
        )
        if await self._notify_mainsail(message, "error"):
            self.spoolman_connection_warning_sent = True

    async def _notify_spoolman_connection_recovered(self) -> None:
        """Notify once when Spoolman reconnects after a visible warning."""

        if not self.spoolman_connection_warning_sent:
            return

        if await self._notify_mainsail(f"{PROGNAME}: Reconnected to Spoolman", "echo"):
            self.spoolman_connection_warning_sent = False

    async def moonraker_connection_loop(self, max_cycles: Optional[int] = None) -> None:
        """Reconnect to Moonraker whenever the websocket receive loop exits."""

        cycles = 0
        while not self.is_closing:
            if max_cycles is not None and cycles >= max_cycles:
                return
            cycles += 1
            try:
                await self.moonraker_connection_cycle()
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logging.warning("Moonraker connection cycle failed: %s", exc)
            finally:
                self.moonraker_server = None
                self.macro_variables = None

            if not self.is_closing and (
                max_cycles is None or cycles < max_cycles
            ):
                await asyncio.sleep(self.reconnect_delay)

    async def moonraker_connection_cycle(self) -> None:
        """Run one Moonraker websocket connection until it closes."""

        logging.info("Connecting to Moonraker websocket: %s", self.moonraker_url)
        self.moonraker_server = self.server_factory(self.moonraker_url)
        receive_task = None
        try:
            receive_task = await self.moonraker_server.ws_connect()
            logging.info("Connected to Moonraker websocket")
            self.register_moonraker_notification_handlers()
            # A disconnect can hide a Klipper restart and its ready notification.
            # Treat every new connection as having unknown volatile macro state.
            self.last_klipper_values.clear()
            await self.detect_macro_variables()

            if self.sync_on_connect:
                await self.sync_current_active_spool()

            await receive_task
        finally:
            logging.info("Moonraker websocket disconnected")
            if receive_task is not None and not receive_task.done():
                receive_task.cancel()
            await self.moonraker_server.close()

    def register_moonraker_notification_handlers(self) -> None:
        """Register notification callbacks used by Moonraker and Klipper events."""

        if self.moonraker_server is None:
            return
        self.moonraker_server.notify_active_spool_set = self.notify_active_spool_set
        self.moonraker_server.notify_klippy_ready = self.handle_klippy_ready
        self.moonraker_server.notify_klippy_shutdown = self.handle_klippy_disconnected
        self.moonraker_server.notify_klippy_disconnected = (
            self.handle_klippy_disconnected
        )
        self.moonraker_server.notify_spoolman_status_changed = (
            self.handle_spoolman_status_changed
        )

    async def spoolman_connection_loop(self, max_cycles: Optional[int] = None) -> None:
        """Reconnect to Spoolman's websocket whenever it exits."""

        cycles = 0
        while not self.is_closing:
            if max_cycles is not None and cycles >= max_cycles:
                return
            cycles += 1
            try:
                await self.spoolman_connection_cycle()
                await self._notify_spoolman_connection_recovered()
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logging.warning("Spoolman websocket cycle failed: %s", exc)
                await self._notify_spoolman_connection_failure(exc)

            if not self.is_closing and (
                max_cycles is None or cycles < max_cycles
            ):
                await asyncio.sleep(self.reconnect_delay)

    async def spoolman_connection_cycle(self) -> None:
        """Read one Spoolman websocket connection until it closes."""

        if self.http_session is None:
            raise RuntimeError("HTTP session is not initialised")

        logging.info("Connecting to Spoolman websocket: %s", self.spoolman_ws_url)
        async with self.http_session.ws_connect(
            self.spoolman_ws_url,
            heartbeat=20,
            timeout=self.request_timeout,
        ) as websocket:
            logging.info("Connected to Spoolman websocket")
            # A lookup that failed while Spoolman was unreachable is retried
            # now. Spool events are buffered by the websocket in the meantime.
            await self.resync_if_needed()
            async for message in websocket:
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        await self.handle_spoolman_event(json.loads(message.data))
                    except (TypeError, json.JSONDecodeError) as exc:
                        logging.debug("Ignored invalid Spoolman websocket event: %s", exc)
                elif message.type == aiohttp.WSMsgType.ERROR:
                    raise aiohttp.ClientError("Spoolman websocket error")
        logging.info("Spoolman websocket disconnected")

    async def _routine(self) -> None:
        async with aiohttp.ClientSession() as self.http_session:
            moonraker_task = asyncio.create_task(self.moonraker_connection_loop())
            spoolman_task = asyncio.create_task(self.spoolman_connection_loop())
            try:
                await asyncio.gather(moonraker_task, spoolman_task)
            finally:
                self.is_closing = True
                for task in (moonraker_task, spoolman_task, self.lookup_retry_task):
                    if task is not None and not task.done():
                        task.cancel()

    def run(self) -> None:
        """Run the long-lived service in the default async event loop."""

        # asyncio.get_event_loop() without a running loop is deprecated and
        # raises on Python 3.14+; asyncio.run() creates and closes the loop.
        asyncio.run(self._routine())

    @staticmethod
    def parse_spool_id_response(response: Dict[str, Any]) -> Optional[Union[int, str]]:
        """Extract Moonraker's active spool ID from known response shapes."""

        if "spool_id" in response:
            return response.get("spool_id")

        result = response.get("result")
        if isinstance(result, dict):
            return result.get("spool_id")

        return None

    @staticmethod
    def build_spoolman_websocket_url(spoolman_url: str) -> str:
        """Build Spoolman's spool websocket URL from the configured API URL."""

        parts = urlsplit(spoolman_url.rstrip("/"))
        scheme = "wss" if parts.scheme == "https" else "ws"
        path = parts.path.rstrip("/") + "/v1/spool"
        return urlunsplit((scheme, parts.netloc, path, "", ""))

    @staticmethod
    def _sanitise_gcode_string(value: str) -> str:
        r"""Make a string safe to embed in a quoted extended G-code parameter.

        Klipper splits the parameters with shlex and parses VALUE with
        ast.literal_eval. Quotes would end the value early, a backslash starts
        an escape that can be invalid (e.g. ``\x``) and make Klipper reject the
        command, and a line break would start a new command. ``#``, ``;`` and
        ``*`` are fine inside the quoted value.
        """

        for char in ("'", '"', "\\"):
            value = value.replace(char, "")
        return value.replace("\n", " ").replace("\r", " ")


def normalize_macro_variable_name(variable_name: str) -> str:
    """Convert Klipper storage keys into SET_GCODE_VARIABLE names."""

    if variable_name.startswith("variable_"):
        return variable_name[len("variable_") :]
    return variable_name


def normalize_spool_id(spool_id: Optional[Union[int, str]]) -> Optional[str]:
    """Normalize spool IDs from HTTP/websocket payloads for comparisons."""

    if spool_id is None:
        return None
    return str(spool_id)


def resolve_log_file(configured_log_file: Optional[str] = None) -> str:
    """Resolve the service log file path into Klipper's visible log directory."""

    if configured_log_file:
        return os.path.expanduser(configured_log_file)

    for log_dir in LOG_DIR_CANDIDATES:
        expanded_dir = os.path.expanduser(log_dir)
        if any(
            os.path.exists(os.path.join(expanded_dir, marker_file))
            for marker_file in LOG_MARKER_FILES
        ):
            return os.path.join(expanded_dir, LOG_FILE)

    return os.path.join(os.path.expanduser(LOG_DIR_CANDIDATES[0]), LOG_FILE)


def configure_logging(log_file: str, stderr: Any = sys.stderr) -> None:
    """Send timestamped logs to a printer-web-UI-visible file and stderr."""

    log_dir = os.path.dirname(log_file)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(stderr)
    stream_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)


def load_config() -> Optional[Dict[str, Any]]:
    """Load user configuration from the supported config locations."""

    script_dir = os.path.dirname(os.path.abspath(__file__))
    search_paths = [
        "~/printer_data/config/" + CFG_FILE,
        "~/klipper_config/" + CFG_FILE,
        "~/" + CFG_FILE,
        CFG_DIR + "/" + CFG_FILE,
        os.path.join(script_dir, CFG_FILE),
    ]

    for path in search_paths:
        cfg_filename = os.path.expanduser(path)
        if os.path.exists(cfg_filename):
            try:
                with open(cfg_filename, "r", encoding="utf-8") as file_pointer:
                    return toml.load(file_pointer)
            except (OSError, toml.TomlDecodeError) as exc:
                logging.error("Failed to load config from %s: %s", cfg_filename, exc)
    return None


if __name__ == "__main__":
    config_data = load_config()
    if not config_data:
        configure_logging(resolve_log_file())
        print("ERROR: Missing configuration file in all supported locations.", file=sys.stderr)
        sys.exit(1)

    service_settings = config_data.get(PROGNAME, {})
    log_filename = resolve_log_file(service_settings.get("log_file"))
    configure_logging(log_filename)
    spoolman2klipper = Spoolman2Klipper(config_data)
    logging.info(
        "Starting %s with Moonraker %s and Spoolman API %s; logging to %s",
        PROGNAME,
        spoolman2klipper.moonraker_url,
        spoolman2klipper.spoolman_url,
        log_filename,
    )
    spoolman2klipper.run()
