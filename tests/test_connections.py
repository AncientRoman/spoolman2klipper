# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the Moonraker and Spoolman clients and connection loops."""

# pylint: disable=missing-function-docstring,protected-access,too-few-public-methods
# pylint: disable=too-many-instance-attributes

import asyncio
import dataclasses
import logging
from unittest.mock import AsyncMock

import aiohttp
import pytest
from jsonrpc_base import ProtocolError

from s2k.moonraker import MoonrakerClient, MoonrakerError, parse_spool_id_response
from s2k.service import Spoolman2Klipper
from s2k.spoolman import SpoolmanClient, SpoolmanError, build_spoolman_websocket_url
from tests.fakes import FakeKlipper, config, settle


class FakeRpcMethod:
    """jsonrpc-websocket's Method: attribute access builds the method name."""

    def __init__(self, server, name):
        self._server = server
        self._name = name

    def __getattr__(self, name):
        return FakeRpcMethod(self._server, f"{self._name}.{name}")

    async def __call__(self, *args, **kwargs):
        return await self._server.call(self._name, *args, **kwargs)


class FakeRpcServer:
    """jsonrpc-websocket's Server, with scripted answers."""

    def __init__(self, url, session=None):
        self.url = url
        self.session = session
        self.handlers = {}
        self.handlers_at_connect = None
        self.connect_kwargs = None
        self.calls = []
        self.answers = {}
        self.closed = False
        self.read_task = None

    def __setattr__(self, name, value):
        if name.startswith("notify_"):
            self.handlers[name] = value
        else:
            object.__setattr__(self, name, value)

    def __getattr__(self, name):
        return FakeRpcMethod(self, name)

    async def call(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))
        answer = self.answers.get(method)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return await answer()
        return answer

    async def ws_connect(self, **kwargs):
        self.handlers_at_connect = dict(self.handlers)
        self.connect_kwargs = kwargs
        self.read_task = asyncio.create_task(asyncio.sleep(0))
        return self.read_task

    async def close(self):
        self.closed = True


def moonraker_client(**timeouts):
    servers = []

    def factory(url, session=None):
        server = FakeRpcServer(url, session)
        servers.append(server)
        return server

    client = MoonrakerClient(
        "ws://moonraker.local/websocket",
        None,
        request_timeout=timeouts.get("request_timeout", 5.0),
        gcode_timeout=timeouts.get("gcode_timeout", 300.0),
        server_factory=factory,
    )
    return client, servers[0]


def without_reconnect_delay(service):
    """Reconnect immediately, to keep loop tests fast (the config needs > 0)."""

    service.settings = dataclasses.replace(service.settings, reconnect_delay=0)
    return service


async def never():
    await asyncio.sleep(3600)


# MoonrakerClient


@pytest.mark.asyncio
async def test_handlers_are_registered_before_connecting():
    client, server = moonraker_client()

    def handler(*_args):
        return None

    await client.connect({"notify_active_spool_set": handler})

    assert server.handlers_at_connect == {"notify_active_spool_set": handler}
    assert server.connect_kwargs["heartbeat"] == 20.0


@pytest.mark.asyncio
async def test_connect_is_bounded_by_request_timeout():
    client, server = moonraker_client(request_timeout=0.01)
    server.ws_connect = lambda **_kwargs: never()

    with pytest.raises(asyncio.TimeoutError):
        await client.connect({})


@pytest.mark.parametrize(
    "response, expected",
    [
        ({"spool_id": 321}, "321"),
        ({"spool_id": None}, None),
        ({"result": {"spool_id": 654}}, "654"),
        ({"result": {"spool_id": None}}, None),
    ],
)
def test_parse_spool_id_response(response, expected):
    assert parse_spool_id_response(response) == expected


@pytest.mark.parametrize("response", [{}, None, "7", {"spool_id": "seven"}])
def test_parse_spool_id_response_rejects_malformed(response):
    with pytest.raises(ValueError):
        parse_spool_id_response(response)


@pytest.mark.asyncio
async def test_get_active_spool_id_uses_documented_method():
    client, server = moonraker_client()
    server.answers["server.spoolman.get_spool_id"] = {"spool_id": 7}

    assert await client.get_active_spool_id() == "7"
    assert server.calls[0][0] == "server.spoolman.get_spool_id"


@pytest.mark.asyncio
async def test_get_klippy_state_reads_server_info():
    client, server = moonraker_client()
    server.answers["server.info"] = {"klippy_connected": True, "klippy_state": "ready"}

    assert await client.get_klippy_state() == "ready"
    assert server.calls[0][0] == "server.info"


@pytest.mark.asyncio
@pytest.mark.parametrize("info", [{}, None, {"klippy_state": 3}])
async def test_get_klippy_state_rejects_malformed_info(info):
    client, server = moonraker_client()
    server.answers["server.info"] = info

    with pytest.raises(ValueError):
        await client.get_klippy_state()


@pytest.mark.asyncio
async def test_get_macro_variables_normalizes_storage_prefix():
    client, server = moonraker_client()
    server.answers["printer.objects.list"] = {"objects": ["gcode_macro SPOOLMAN"]}
    server.answers["printer.objects.query"] = {
        "eventtime": 1.0,
        "status": {"gcode_macro SPOOLMAN": {"variable_spool_id": -1, "material": ""}},
    }

    assert await client.get_macro_variables("SPOOLMAN") == {"spool_id", "material"}
    assert server.calls[1][2] == {"objects": {"gcode_macro SPOOLMAN": None}}


@pytest.mark.asyncio
async def test_get_macro_variables_reports_missing_macro():
    client, server = moonraker_client()
    server.answers["printer.objects.list"] = {"objects": ["gcode_macro OTHER"]}

    assert await client.get_macro_variables("SPOOLMAN") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", [{}, None, {"objects": "gcode_macro SPOOLMAN"}])
async def test_get_macro_variables_rejects_malformed_listing(listing):
    # An error to retry, not "macro missing", which waits for a Klipper restart.
    client, server = moonraker_client()
    server.answers["printer.objects.list"] = listing

    with pytest.raises(ValueError):
        await client.get_macro_variables("SPOOLMAN")


@pytest.mark.asyncio
async def test_get_macro_variables_rejects_malformed_query():
    client, server = moonraker_client()
    server.answers["printer.objects.list"] = {"objects": ["gcode_macro SPOOLMAN"]}
    server.answers["printer.objects.query"] = {"status": {}}

    with pytest.raises(ValueError):
        await client.get_macro_variables("SPOOLMAN")


@pytest.mark.asyncio
async def test_run_script_waits_for_the_result():
    client, server = moonraker_client()

    await client.run_script("SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=a VALUE=1")

    assert server.calls == [
        (
            "printer.gcode.script",
            (),
            {
                "script": "SET_GCODE_VARIABLE MACRO=SPOOLMAN VARIABLE=a VALUE=1",
                "_notification": False,
            },
        )
    ]


@pytest.mark.asyncio
async def test_run_script_gives_up_after_gcode_timeout():
    client, server = moonraker_client(gcode_timeout=0.01)
    server.answers["printer.gcode.script"] = never

    with pytest.raises(asyncio.TimeoutError):
        await client.run_script("M117")


@pytest.mark.asyncio
async def test_respond_sends_a_safe_respond_command_bounded_by_request_timeout():
    client, server = moonraker_client(request_timeout=0.01)

    await client.respond('Spoolman "down"; retrying\nlater', "error")
    server.answers["printer.gcode.script"] = never
    with pytest.raises(asyncio.TimeoutError):
        await client.respond("again", "echo")

    assert server.calls[0][2]["script"] == (
        'RESPOND TYPE=error MSG="Spoolman down; retrying later"'
    )


@pytest.mark.asyncio
async def test_moonraker_errors_are_short_and_the_same_every_time():
    client, server = moonraker_client()
    errors = []
    for request_id in ("a1", "b2"):
        server.answers["printer.gcode.script"] = ProtocolError(
            400,
            "Klippy Disconnected",
            {
                "error": {"code": 400, "message": "Klippy Disconnected"},
                "id": request_id,
            },
        )
        with pytest.raises(MoonrakerError) as excinfo:
            await client.run_script("M117")
        errors.append(str(excinfo.value))

    assert errors == ["Moonraker error 400: Klippy Disconnected"] * 2


@pytest.mark.asyncio
async def test_other_protocol_errors_pass_through():
    client, server = moonraker_client()
    server.answers["server.info"] = ProtocolError("Response without a result field")

    with pytest.raises(ProtocolError):
        await client.get_klippy_state()


# The Moonraker connection loop


@pytest.mark.asyncio
async def test_moonraker_loop_reconnects_with_handlers_registered():
    servers = []

    def factory(url, session=None):
        server = FakeRpcServer(url, session)
        servers.append(server)
        return server

    service = without_reconnect_delay(Spoolman2Klipper(config()))
    service.server_factory = factory

    await service.moonraker_loop(max_cycles=2)

    assert len(servers) == 2
    assert all(server.closed for server in servers)
    assert set(servers[-1].handlers_at_connect) == {
        "notify_active_spool_set",
        "notify_klippy_ready",
        "notify_klippy_shutdown",
        "notify_klippy_disconnected",
        "notify_spoolman_status_changed",
    }
    assert service.moonraker is None


@pytest.mark.asyncio
async def test_moonraker_connection_failure_is_logged_once(caplog):
    def factory(url, session=None):
        server = FakeRpcServer(url, session)

        async def refuse(**_kwargs):
            raise OSError("Connection refused")

        server.ws_connect = refuse
        return server

    service = without_reconnect_delay(Spoolman2Klipper(config()))
    service.server_factory = factory

    with caplog.at_level(logging.INFO):
        await service.moonraker_loop(max_cycles=3)

    assert caplog.text.count("Connection refused") == 1
    assert caplog.text.count("Connecting to Moonraker") == 1
    assert "Moonraker websocket disconnected" not in caplog.text  # never connected


# SpoolmanClient


class FakeResponse:
    """aiohttp's response, as an async context manager."""

    def __init__(self, status, payload=None, text=""):
        self.status = status
        self._payload = payload
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def json(self, content_type="application/json"):
        assert content_type is None
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def text(self):
        return self._text


class FakeSession:
    """aiohttp's ClientSession, with scripted responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def spoolman_client(*responses):
    session = FakeSession(*responses)
    return SpoolmanClient("http://spoolman.local/api/", session, 5.0), session


@pytest.mark.asyncio
async def test_fetch_spool_requests_the_spool_with_a_timeout():
    client, session = spoolman_client(FakeResponse(200, {"id": 3, "filament": {}}))

    assert await client.fetch_spool("3") == {"id": 3, "filament": {}}
    url, kwargs = session.requests[0]
    assert url == "http://spoolman.local/api/v1/spool/3"
    assert kwargs["timeout"].total == 5.0


@pytest.mark.asyncio
async def test_fetch_spool_returns_none_for_a_missing_spool():
    client, _ = spoolman_client(FakeResponse(404, text="Not found"))

    assert await client.fetch_spool("3") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(500, text="boom"),
        FakeResponse(200, []),
        FakeResponse(200, "oops"),
        FakeResponse(200, {"id": 3, "filament": "PLA"}),
        FakeResponse(200, {"id": 4, "filament": {}}),
        FakeResponse(200, {"id": "x", "filament": {}}),
        FakeResponse(200, {"filament": {"name": "PLA"}}),  # no spool ID
        FakeResponse(200, {"id": 3}),  # no filament
        FakeResponse(200, {"id": 3, "filament": None}),
        FakeResponse(200, ValueError("Expecting value")),
        aiohttp.ClientError("connection dropped"),
        asyncio.TimeoutError(),
    ],
)
async def test_fetch_spool_reports_any_other_answer_as_a_failure(response):
    client, _ = spoolman_client(response)

    with pytest.raises(SpoolmanError) as excinfo:
        await client.fetch_spool("3")
    assert str(excinfo.value)


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://spoolman.local/api", "ws://spoolman.local/api/v1/"),
        ("https://spoolman.local:7912/api/", "wss://spoolman.local:7912/api/v1/"),
        ("http://192.168.1.5:7912/api", "ws://192.168.1.5:7912/api/v1/"),
    ],
)
def test_websocket_url_is_built_from_the_api_url(url, expected):
    assert build_spoolman_websocket_url(url) == expected


class FakeWsMessage:
    """aiohttp's WSMessage."""

    def __init__(self, kind, data=None):
        self.type = kind
        self.data = data


class FakeWebsocket:
    """aiohttp's ClientWebSocketResponse."""

    def __init__(self, *messages, error=None):
        self.messages = list(messages)
        self.error = error
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self.closed = True
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.messages:
            raise StopAsyncIteration
        return self.messages.pop(0)

    def exception(self):
        return self.error


@pytest.mark.asyncio
async def test_listen_reports_connection_then_events_in_order():
    websocket = FakeWebsocket(
        FakeWsMessage(aiohttp.WSMsgType.TEXT, '{"type": "updated", "n": 1}'),
        FakeWsMessage(aiohttp.WSMsgType.TEXT, "not json"),
        FakeWsMessage(aiohttp.WSMsgType.TEXT, "[1, 2]"),
        FakeWsMessage(aiohttp.WSMsgType.TEXT, '{"type": "deleted", "n": 2}'),
    )
    session = AsyncMock()
    session.ws_connect = AsyncMock(return_value=websocket)
    client = SpoolmanClient("https://spoolman.local/api", session, 5.0)
    seen = []

    await client.listen(lambda: seen.append("connected"), seen.append)

    assert seen == [
        "connected",
        {"type": "updated", "n": 1},
        {"type": "deleted", "n": 2},
    ]
    assert websocket.closed
    args, kwargs = session.ws_connect.call_args
    assert args == ("wss://spoolman.local/api/v1/",)
    assert kwargs["heartbeat"] == 20.0


@pytest.mark.asyncio
async def test_listen_raises_on_websocket_error():
    websocket = FakeWebsocket(
        FakeWsMessage(aiohttp.WSMsgType.ERROR), error=ConnectionResetError("reset")
    )
    session = AsyncMock()
    session.ws_connect = AsyncMock(return_value=websocket)
    client = SpoolmanClient("http://spoolman.local/api", session, 5.0)

    with pytest.raises(SpoolmanError, match="reset"):
        await client.listen(lambda: None, lambda _event: None)


@pytest.mark.asyncio
async def test_listen_connect_is_bounded_by_request_timeout():
    session = AsyncMock()
    session.ws_connect = lambda *_args, **_kwargs: never()
    client = SpoolmanClient("http://spoolman.local/api", session, 0.01)

    with pytest.raises(asyncio.TimeoutError):
        await client.listen(lambda: None, lambda _event: None)


# The Spoolman connection loop and its console notices


class ScriptedSpoolman:
    """SpoolmanClient whose listen() follows a script of outcomes."""

    websocket_url = "ws://spoolman.local/api/v1/"

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)

    async def listen(self, on_connected, _on_event):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        on_connected()
        await settle()  # let the recovery notice go out while connected


def spoolman_loop_service(*outcomes, moonraker=True, startup_grace=0.0):
    service = without_reconnect_delay(Spoolman2Klipper(config()))
    service.spoolman_startup_grace = startup_grace
    service.spoolman = ScriptedSpoolman(*outcomes)
    klipper = FakeKlipper()
    if moonraker:
        service.moonraker = klipper
    return service, klipper


FAILURE_NOTICE = (
    "error",
    "spoolman2klipper: Unable to connect to Spoolman at "
    "ws://spoolman.local/api/v1/: refused",
)


@pytest.mark.asyncio
async def test_spoolman_failure_is_shown_in_the_console_once():
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(refused, refused, refused)

    await service.spoolman_loop(max_cycles=3)

    assert klipper.notices == [FAILURE_NOTICE]


@pytest.mark.asyncio
async def test_spoolman_recovery_is_shown_once_connected():
    service, klipper = spoolman_loop_service(aiohttp.ClientError("refused"), None)

    await service.spoolman_loop(max_cycles=2)

    assert klipper.notices == [
        FAILURE_NOTICE,
        ("echo", "spoolman2klipper: Reconnected to Spoolman"),
    ]
    assert service._console_says_down is False


@pytest.mark.asyncio
async def test_notice_queued_behind_a_long_command_is_not_repeated():
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(refused, refused, refused, None)
    # Klipper is heating: the notice waits in its queue past request_timeout.
    klipper.notice_error = asyncio.TimeoutError()

    await service.spoolman_loop(max_cycles=4)

    assert klipper.notices == [
        FAILURE_NOTICE,
        ("echo", "spoolman2klipper: Reconnected to Spoolman"),
    ]


@pytest.mark.asyncio
async def test_notice_that_fails_outright_is_tried_again():
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(refused, refused)
    klipper.notice_error = RuntimeError("Unknown command: RESPOND")

    await service.spoolman_loop(max_cycles=2)

    assert klipper.notices == [FAILURE_NOTICE, FAILURE_NOTICE]
    assert service._console_says_down is False


@pytest.mark.asyncio
async def test_failing_notices_are_logged_once(caplog):
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(*[refused] * 21)
    # Klipper isn't connected to Moonraker, which rejects every command.
    klipper.notice_error = RuntimeError("Klippy Disconnected")

    with caplog.at_level(logging.WARNING):
        await service.spoolman_loop(max_cycles=20)
    assert len(klipper.notices) == 20  # still tried on every attempt
    assert caplog.text.count("Unable to show a console notice") == 1

    klipper.notice_error = None  # Klipper is back; Spoolman is still down
    with caplog.at_level(logging.INFO):
        await service.spoolman_loop(max_cycles=1)
    assert len(klipper.notices) == 21
    assert service._console_says_down
    assert "Resolved: Unable to show a console notice" in caplog.text


RECONNECTED = ("echo", "spoolman2klipper: Reconnected to Spoolman")


@pytest.mark.asyncio
async def test_reconnected_notice_is_retried_when_klipper_is_back():
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(refused, None, refused)

    await service.spoolman_loop(max_cycles=1)  # outage 1: shown
    klipper.notice_error = RuntimeError("Klippy Disconnected")
    await service.spoolman_loop(max_cycles=1)  # back: notice fails
    klipper.notice_error = None
    service.on_klippy_ready()  # Klipper is back: notice retried
    await settle()
    await service.spoolman_loop(max_cycles=1)  # outage 2: shown again

    # Every attempt, including the one that failed:
    assert klipper.notices == [FAILURE_NOTICE, RECONNECTED, RECONNECTED, FAILURE_NOTICE]


@pytest.mark.asyncio
async def test_outage_the_console_never_saw_shows_nothing_afterwards():
    service, klipper = spoolman_loop_service(aiohttp.ClientError("refused"), None)
    klipper.notice_error = RuntimeError("Klippy Disconnected")

    await service.spoolman_loop(max_cycles=2)  # down, then back, unseen
    klipper.notice_error = None
    service.on_klippy_ready()
    await settle()

    assert klipper.notices == [FAILURE_NOTICE]  # only the failed attempt


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.mark.asyncio
async def test_spoolman_starting_after_us_shows_nothing_in_the_console():
    # At boot Spoolman comes up within the startup grace period.
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(refused, refused, None, startup_grace=60)
    clock = FakeClock()
    service._now = clock

    await service.spoolman_loop(max_cycles=1)
    clock.now += 30
    await service.spoolman_loop(max_cycles=2)  # still down, then connected

    assert not klipper.notices


@pytest.mark.asyncio
async def test_spoolman_not_up_after_the_startup_grace_is_shown():
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(*[refused] * 4, None, startup_grace=60)
    clock = FakeClock()
    service._now = clock

    await service.spoolman_loop(max_cycles=2)
    assert not klipper.notices  # under a minute since startup: nothing yet
    clock.now += 61
    await service.spoolman_loop(max_cycles=2)  # past the grace: shown once
    await service.spoolman_loop(max_cycles=1)  # back

    assert klipper.notices == [FAILURE_NOTICE, RECONNECTED]


@pytest.mark.asyncio
async def test_outage_after_startup_is_shown_straight_away():
    # Spoolman shouldn't go down once running, so no grace then.
    refused = aiohttp.ClientError("refused")
    service, klipper = spoolman_loop_service(None, refused, startup_grace=60)
    service._now = FakeClock()

    await service.spoolman_loop(max_cycles=2)

    assert klipper.notices == [FAILURE_NOTICE]


@pytest.mark.asyncio
async def test_spoolman_back_while_the_error_notice_is_sending():
    service, klipper = spoolman_loop_service(aiohttp.ClientError("refused"))
    klipper.notice_gate = asyncio.Event()  # Klipper busy: the notice waits
    failing = asyncio.create_task(service.spoolman_loop(max_cycles=1))
    await settle()

    service.on_spoolman_connected()  # Spoolman is back meanwhile
    klipper.notice_gate.set()
    await failing
    await settle()

    assert klipper.notices == [FAILURE_NOTICE, RECONNECTED]
    assert service._console_says_down is False


@pytest.mark.asyncio
async def test_spoolman_failure_without_moonraker_only_logs(caplog):
    service, _ = spoolman_loop_service(aiohttp.ClientError("refused"), moonraker=False)

    with caplog.at_level(logging.WARNING):
        await service.spoolman_loop(max_cycles=1)

    assert "Spoolman websocket cycle failed: refused" in caplog.text
    assert service._console_says_down is False


@pytest.mark.asyncio
async def test_spoolman_reconnect_asks_the_worker_for_a_refresh():
    service, _ = spoolman_loop_service(None)
    service.on_active_spool_set({"spool_id": 1})
    service._lookup_stale = False
    service._wake.clear()

    await service.spoolman_loop(max_cycles=1)

    assert service._lookup_stale and service._wake.is_set()


# Running


def test_run_uses_asyncio_run(monkeypatch):
    service = Spoolman2Klipper(config())
    started = []

    def fake_run(coro):
        started.append(coro)
        coro.close()

    monkeypatch.setattr("s2k.service.asyncio.run", fake_run)
    service.run()

    assert len(started) == 1


@pytest.mark.asyncio
async def test_run_async_stops_cleanly_when_cancelled(monkeypatch):
    service = Spoolman2Klipper(config())
    started = asyncio.Event()

    async def idle(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(service, "worker", idle)
    monkeypatch.setattr(service, "moonraker_loop", idle)
    monkeypatch.setattr(service, "spoolman_loop", idle)
    task = asyncio.create_task(service.run_async())
    await started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert isinstance(service.spoolman, SpoolmanClient)
