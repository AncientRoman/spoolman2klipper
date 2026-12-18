# SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Spoolman HTTP API and change websocket."""

import asyncio
import json
import logging
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from .gcode import normalize_spool_id

# Spoolman's websocket is idle between events; a ping every 20 s detects a
# connection that died without being closed.
WEBSOCKET_HEARTBEAT = 20.0


class SpoolmanError(Exception):
    """A spool lookup failed: Spoolman unreachable, an error, or bad data."""


def build_spoolman_websocket_url(spoolman_url: str) -> str:
    """Build the URL of Spoolman's websocket from the configured API URL.

    This is the websocket for every change (spools, filaments and vendors):
    an edit to a spool's filament or vendor isn't sent as a spool event.
    """

    parts = urlsplit(spoolman_url.rstrip("/"))
    scheme = "wss" if parts.scheme == "https" else "ws"
    path = parts.path.rstrip("/") + "/v1/"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def describe_error(exc: BaseException) -> str:
    """Describe an exception, including ones without a message (timeouts)."""

    return str(exc) or type(exc).__name__


class SpoolmanClient:
    """Fetches spools and listens for changes."""

    def __init__(
        self, spoolman_url: str, session: aiohttp.ClientSession, request_timeout: float
    ):
        self.spoolman_url = spoolman_url.rstrip("/")
        self.websocket_url = build_spoolman_websocket_url(self.spoolman_url)
        self.session = session
        self.request_timeout = request_timeout

    async def fetch_spool(self, spool_id: str) -> Optional[Dict[str, Any]]:
        """Fetch one spool.

        Returns the spool, or None if Spoolman says it doesn't exist (404).
        Raises SpoolmanError for anything else, including malformed data, so
        a bad response is never mistaken for a spool.
        """

        url = f"{self.spoolman_url}/v1/spool/{spool_id}"
        try:
            async with self.session.get(
                url, timeout=aiohttp.ClientTimeout(total=self.request_timeout)
            ) as response:
                if response.status == 404:
                    return None
                if response.status != 200:
                    body = (await response.text())[:200]
                    raise SpoolmanError(f"HTTP {response.status}: {body}")
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise SpoolmanError(describe_error(exc)) from exc

        # Spoolman always returns the spool's ID and its filament object.
        if not isinstance(data, dict) or not isinstance(data.get("filament"), dict):
            raise SpoolmanError(f"Unexpected Spoolman response: {data!r:.200}")
        try:
            returned_id = normalize_spool_id(data.get("id"))
        except ValueError as exc:
            raise SpoolmanError(f"Unexpected spool ID: {data.get('id')!r}") from exc
        if returned_id != spool_id:
            raise SpoolmanError(f"Asked for spool {spool_id}, got {returned_id}")
        return data

    async def listen(
        self,
        on_connected: Callable[[], None],
        on_event: Callable[[Dict[str, Any]], None],
    ) -> None:
        """Connect to the websocket and pass on events until it closes.

        on_connected runs once the connection is up; on_event runs for each
        event, in order. Raises if the connection fails or breaks.
        """

        # A plain float `timeout` on ws_connect is only the close timeout (and
        # is deprecated in aiohttp), so bound the connection attempt itself.
        websocket = await asyncio.wait_for(
            self.session.ws_connect(
                self.websocket_url,
                heartbeat=WEBSOCKET_HEARTBEAT,
                timeout=aiohttp.ClientWSTimeout(ws_close=self.request_timeout),
            ),
            timeout=self.request_timeout,
        )
        async with websocket:
            on_connected()
            async for message in websocket:
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        event = json.loads(message.data)
                    except ValueError as exc:
                        logging.debug("Ignored invalid Spoolman event: %s", exc)
                        continue
                    if isinstance(event, dict):
                        on_event(event)
                elif message.type == aiohttp.WSMsgType.ERROR:
                    error = websocket.exception()
                    detail = f": {describe_error(error)}" if error else ""
                    raise SpoolmanError(f"Websocket error{detail}")
