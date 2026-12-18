# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Moonraker JSON-RPC websocket."""

import asyncio
from typing import Any, Callable, Mapping, Optional, Set

import aiohttp
from jsonrpc_base import ProtocolError
from jsonrpc_websocket import Server

from .gcode import (
    normalize_macro_variable_name,
    normalize_spool_id,
    sanitise_gcode_string,
)

# Moonraker answers pings; a ping every 20 s detects a dead connection.
WEBSOCKET_HEARTBEAT = 20.0


class MoonrakerError(Exception):
    """Moonraker (or Klipper through it) answered a request with an error."""


def parse_spool_id_response(response: Any) -> Optional[str]:
    """Extract the active spool ID from server.spoolman.get_spool_id.

    Accepts the result itself or a full JSON-RPC response. Raises ValueError
    if the response doesn't contain a spool ID.
    """

    if isinstance(response, dict) and isinstance(response.get("result"), dict):
        response = response["result"]
    if not isinstance(response, dict) or "spool_id" not in response:
        raise ValueError(f"Unexpected response: {response!r:.200}")
    return normalize_spool_id(response["spool_id"])


class MoonrakerClient:
    """One connection to Moonraker, with the calls the service needs."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        url: str,
        session: Optional[aiohttp.ClientSession],
        *,
        request_timeout: float,
        gcode_timeout: float,
        server_factory: Callable[..., Any] = Server,
    ):
        self.url = url
        self.request_timeout = request_timeout
        self.gcode_timeout = gcode_timeout
        self.server = server_factory(url, session=session)

    async def connect(self, handlers: Mapping[str, Callable[..., Any]]) -> asyncio.Task:
        """Connect and return the task that reads the websocket until it closes.

        The notification handlers are registered first, so no notification
        sent right after connecting is missed.
        """

        for method, handler in handlers.items():
            setattr(self.server, method, handler)
        # Bound the whole connection attempt; aiohttp's ws_connect timeout
        # only covers closing.
        return await asyncio.wait_for(
            self.server.ws_connect(
                heartbeat=WEBSOCKET_HEARTBEAT,
                timeout=aiohttp.ClientWSTimeout(ws_close=self.request_timeout),
            ),
            timeout=self.request_timeout,
        )

    async def _call(self, request: Any, timeout: float) -> Any:
        """Await a request, with a timeout and a readable, stable error.

        Moonraker's error responses include the request's ID, which would
        make every failure look new in the log, so only the code and message
        are kept.
        """

        try:
            return await asyncio.wait_for(request, timeout=timeout)
        except ProtocolError as exc:
            code, message = (list(exc.args) + ["", ""])[:2]
            if isinstance(message, str) and message:
                raise MoonrakerError(f"Moonraker error {code}: {message}") from exc
            raise

    async def close(self) -> None:
        """Close the connection."""

        await self.server.close()

    async def get_active_spool_id(self) -> Optional[str]:
        """Return Moonraker's active spool ID, or None if no spool is set."""

        response = await self._call(
            self.server.server.spoolman.get_spool_id(), self.request_timeout
        )
        return parse_spool_id_response(response)

    async def get_klippy_state(self) -> str:
        """Return Klipper's state as Moonraker sees it.

        One of "ready", "startup", "error", "shutdown" or "disconnected".
        """

        info = await self._call(self.server.server.info(), self.request_timeout)
        state = info.get("klippy_state") if isinstance(info, dict) else None
        if not isinstance(state, str):
            raise ValueError(f"Unexpected server.info response: {info!r:.200}")
        return state

    async def get_macro_variables(self, macro: str) -> Optional[Set[str]]:
        """Return the variables a gcode_macro defines, or None if it doesn't exist."""

        objects = await self._call(
            self.server.printer.objects.list(), self.request_timeout
        )
        names = objects.get("objects") if isinstance(objects, dict) else None
        if not isinstance(names, list):
            # Not "macro missing": that would wait for a Klipper restart.
            raise ValueError(f"Unexpected printer.objects.list: {objects!r:.200}")
        macro_key = f"gcode_macro {macro}"
        if macro_key not in names:
            return None
        result = await self._call(
            self.server.printer.objects.query(objects={macro_key: None}),
            self.request_timeout,
        )
        status = result.get("status", result) if isinstance(result, dict) else {}
        macro_state = status.get(macro_key) if isinstance(status, dict) else None
        if not isinstance(macro_state, dict):
            raise ValueError(f"Unexpected response for {macro_key}: {result!r:.200}")
        return {normalize_macro_variable_name(name) for name in macro_state}

    async def run_script(self, script: str) -> None:
        """Run a G-code script in Klipper and wait until it has run.

        Klipper queues scripts behind long-running commands, hence the
        separate, generous gcode_timeout.
        """

        await self._call(
            self.server.printer.gcode.script(script=script, _notification=False),
            self.gcode_timeout,
        )

    async def respond(self, message: str, kind: str = "echo") -> None:
        """Show a message in the printer's console (Mainsail, Fluidd, ...).

        kind is RESPOND's TYPE: "echo", "command" or "error". This is only a
        notice, so it waits request_timeout rather than gcode_timeout.
        """

        script = f'RESPOND TYPE={kind} MSG="{sanitise_gcode_string(message)}"'
        await self._call(
            self.server.printer.gcode.script(script=script, _notification=False),
            self.request_timeout,
        )
