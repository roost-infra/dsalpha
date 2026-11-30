"""Relay an owned computer's desktop while this browser holds its grant."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import WebSocket
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
)
from starlette.websockets import WebSocketDisconnect

from src.server.database import desktop_sessions
from src.server.database.computer import get_computer
from src.server.preview_proxy.ws import ConnectOnce
from src.server.services import desktop_leases as leases
from src.server.services.cloud_computers import cloud_os_accessible

_logger = logging.getLogger(__name__)
# A signed preview hostname is a short-lived credential. Keep protocol debug
# dumps out of deployment logs even when the root logger is set to DEBUG.
_wire_log = logging.getLogger(__name__ + ".upstream")
_wire_log.setLevel(logging.WARNING)
_RDP_LOGIN_SECONDS = 15


@dataclass
class Traffic:
    received: int = 0
    sent: int = 0


async def live_computer(session: leases.Session) -> dict:
    row = await get_computer(session.computer_id)
    if (
        not row
        or row["user_id"] != session.user_id
        or row["status"] != "running"
        or (session.transport != "rdp-ssh" and row.get("desktop_state") != "ready")
        or str(row["provider_ref"]) != session.provider_ref
        or str(row.get("running_since") or "") != session.running_since
        or not await cloud_os_accessible(row)
    ):
        raise leases.DesktopRevoked("computer_changed")
    if session.transport == "rdp-ssh" and (row["kind"] != "ssh" or row.get("os_platform") != "windows"):
        raise leases.DesktopRevoked("computer_changed")
    return row


async def _watch(manager, runtime, session: leases.Session, traffic: Traffic) -> None:
    # Toolbox, billing and audit calls may be slower than the Redis renewal
    # interval. Each watchdog cancels the relay when its own check fails.
    async def renew_lease():
        while True:
            async with asyncio.timeout(5):
                await leases.check(session, renew=True)
            await asyncio.sleep(5)

    async def verify_computer():
        loop = asyncio.get_running_loop()
        next_activity = loop.time()
        while True:
            async with asyncio.timeout(8):
                row = await live_computer(session)
                if loop.time() >= next_activity:
                    if session.transport != "rdp-ssh":
                        await runtime.desktop_heartbeat()
                    if not await manager.keep_computer_alive(row, session.provider_ref, runtime=runtime):
                        raise leases.DesktopRevoked("runtime_changed")
                    await desktop_sessions.record(session.session_id, traffic.received, traffic.sent)
                    next_activity = loop.time() + 30
            await asyncio.sleep(5)

    await _first_ended(renew_lease(), verify_computer())


async def _first_ended(*coroutines) -> None:
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _browser_input(ws, session, upstream, traffic) -> None:
    while True:
        msg = await ws.receive()
        if msg["type"] == "websocket.disconnect":
            return
        data = msg.get("bytes")
        if upstream is None or data is None or len(data) > 1024 * 1024:
            raise leases.DesktopRevoked("invalid_binary_input")
        await leases.check(session)
        await upstream.send(data)
        traffic.received += len(data)


async def _desktop_output(ws, session, upstream, traffic) -> None:
    async for data in upstream:
        if not isinstance(data, bytes):
            raise leases.DesktopRevoked("invalid_binary_frame")
        await leases.check(session)
        await ws.send_bytes(data)
        traffic.sent += len(data)
    # The upstream ended while the browser was still connected.
    raise ConnectionError("Desktop upstream closed")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Click(_Input):
    type: Literal["click"]
    x: int = Field(ge=0, le=32767)
    y: int = Field(ge=0, le=32767)
    button: Literal["left", "right"] = "left"


class _Key(_Input):
    type: Literal["key"]
    key: str = Field(min_length=1, max_length=32)
    modifiers: list[Literal["ctrl", "alt", "shift", "meta"]] = Field(default_factory=list, max_length=4)


class _Text(_Input):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=4096)


_INPUT = TypeAdapter(Annotated[_Click | _Key | _Text, Field(discriminator="type")])


class _RdpLogin(_Input):
    username: str = Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")
    password: SecretStr = Field(min_length=1, max_length=1024)
    domain: str = Field(default="", max_length=256, pattern=r"^[^\x00-\x1f\x7f]*$")
    certificate_sha256: str = Field(pattern=r"^(?:[A-Fa-f0-9]{64}|(?:[A-Fa-f0-9]{2}:){31}[A-Fa-f0-9]{2})$")


async def _rdp(ws, session, runtime, traffic) -> None:
    from ptc_agent.core.sandbox.providers._rdp_stream import RDPCredentials

    if session.role != "control":
        raise leases.DesktopRevoked("control_required")
    # Credentials exist only on this connection. Every reconnect needs a fresh sign-in.
    try:
        async with asyncio.timeout(_RDP_LOGIN_SECONDS):
            message = await ws.receive()
    except TimeoutError:
        raise leases.DesktopRevoked("login_timeout") from None
    if message["type"] == "websocket.disconnect":
        return
    raw = message.get("text")
    if raw is None or len(raw) > 8192:
        raise leases.DesktopRevoked("invalid_login")
    try:
        login = _RdpLogin.model_validate_json(raw)
        credentials = RDPCredentials(
            username=login.username, domain=login.domain, password=login.password.get_secret_value(),
            certificate_sha256=login.certificate_sha256,
        )
    except ValueError:
        raise leases.DesktopRevoked("invalid_login") from None
    del raw, message, login
    await leases.check(session)
    async with runtime.rdp_desktop(credentials) as upstream:
        del credentials
        await _first_ended(_browser_input(ws, session, upstream, traffic),
                           _desktop_output(ws, session, upstream, traffic))


async def _screenshot_input(ws, session, runtime, traffic) -> None:
    while True:
        msg = await ws.receive()
        if msg["type"] == "websocket.disconnect":
            return
        raw = msg.get("text")
        if raw is None or len(raw) > 32768:
            raise leases.DesktopRevoked
        try:
            action = _INPUT.validate_json(raw)
        except ValidationError:
            raise leases.DesktopRevoked from None
        await leases.check(session)
        if isinstance(action, _Click):
            await runtime.desktop_click(action.x, action.y, action.button)
        elif isinstance(action, _Key):
            await runtime.desktop_key(action.key, action.modifiers)
        else:
            await runtime.desktop_type(action.text)
        traffic.received += len(raw.encode())


async def _pictures(ws, session, runtime, traffic, *, interval: float = 1) -> None:
    while True:
        await leases.check(session)
        image = await runtime.desktop_screenshot()
        await leases.check(session)
        await ws.send_bytes(image)
        traffic.sent += len(image)
        await asyncio.sleep(interval)


async def _relay(ws, session, runtime, traffic) -> None:
    if session.transport == "rdp-ssh":
        await _rdp(ws, session, runtime, traffic)
        return
    if session.role == "view":
        # The viewer never has a socket to the VNC server, even while alone.
        await _first_ended(_browser_input(ws, session, None, traffic),
                           _pictures(ws, session, runtime, traffic))
        return
    if session.transport == "screenshot":
        await _first_ended(_screenshot_input(ws, session, runtime, traffic),
                           _pictures(ws, session, runtime, traffic, interval=0.2))
        return
    if session.transport == "vnc-ws" and (stream := runtime.desktop_stream()) is not None:
        async with stream as upstream:
            await _first_ended(_browser_input(ws, session, upstream, traffic),
                               _desktop_output(ws, session, upstream, traffic))
        return
    endpoint = await runtime.desktop_preview()
    parts = urlsplit(endpoint.url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
        raise ValueError("Invalid desktop preview origin")
    url = urlunsplit(("wss" if parts.scheme == "https" else "ws", parts.netloc,
                      "/websockify", parts.query, ""))
    async with ConnectOnce(url, subprotocols=["binary"], proxy=None, compression=None,
                           open_timeout=10, max_size=4 * 1024 * 1024, max_queue=2,
                           logger=_wire_log, additional_headers=endpoint.auth_headers) as upstream:
        await _first_ended(_browser_input(ws, session, upstream, traffic),
                           _desktop_output(ws, session, upstream, traffic))


async def serve(ws: WebSocket, manager, row: dict, session: leases.Session) -> None:
    traffic = Traffic()
    reason = "disconnected"
    await desktop_sessions.opened(session)
    try:
        async with manager.computer_runtime(row, session.provider_ref) as runtime:
            await leases.check(session, renew=True)
            await ws.accept(subprotocol="dsalpha.desktop")
            await _first_ended(_watch(manager, runtime, session, traffic),
                               _relay(ws, session, runtime, traffic))
    except leases.DesktopRevoked as exc:
        reason = "revoked"
        _logger.info("Desktop session %s revoked (%s)", session.session_id, str(exc) or "invalid_input")
        raise
    except (WebSocketDisconnect, asyncio.CancelledError):
        raise
    except Exception:
        reason = "unavailable"
        raise
    finally:
        try:
            await desktop_sessions.record(session.session_id, traffic.received, traffic.sent, reason=reason)
        except Exception as exc:  # noqa: BLE001 - Audit cleanup cannot prevent the socket closing.
            # The sweeper can close this row if the database was unavailable.
            _logger.warning("Could not close desktop session audit (%s)", type(exc).__name__)
