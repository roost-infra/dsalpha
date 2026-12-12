# /// script
# requires-python = ">=3.13"
# dependencies = ["httpx==0.28.1", "websockets==15.0.1", "asyncvnc==1.3.0"]
# ///
"""Check an already-running Daytona Cloud Mac with a ready desktop and existing reservation.

Set DAYTONA_API_KEY in the environment, then run:
    uv run --script scripts/check_macos_desktop.py --sandbox ID --reservation ID

DAYTONA_V2_API_URL may select the regional Daytona Cloud API serving the sandbox.
The isolated script reads the v2 sandbox and reservation and requests a shared
VNC framebuffer. It prints timing and dimensions, discarding the pixels.
API: https://www.daytona.com/docs/macos-sandboxes.md
VNC: https://www.daytona.com/docs/vnc-access.md#connect-your-own-vnc-client
"""

import argparse
import asyncio
import json
import logging
import os
import socket
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import quote, urlsplit

import asyncvnc
import httpx
from websockets.asyncio.client import connect


class CheckFailed(Exception):
    pass


class ConnectOnce(connect):
    # A browserless client supplies its token as a header. Never forward it on
    # a redirect, including redirects from an otherwise approved first host.
    def process_redirect(self, exc):
        return exc


_wire_log = logging.getLogger(__name__ + ".upstream")
_wire_log.setLevel(logging.WARNING)


def daytona_origin(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not host.endswith((".daytona.com", ".daytona.io"))
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
    ):
        raise CheckFailed("Expected an HTTPS Daytona Cloud endpoint")
    return host


async def read_frame(ws):
    # asyncvnc consumes an ordinary byte stream. A socket pair adapts WS
    # messages to that stream without opening a listening network port.
    left, right = socket.socketpair()
    async with AsyncExitStack() as stack:
        stack.callback(left.close)
        stack.callback(right.close)
        rfb_reader, rfb_writer = await asyncio.open_connection(sock=left)
        stack.callback(rfb_writer.close)
        wire_reader, wire_writer = await asyncio.open_connection(sock=right)
        stack.callback(wire_writer.close)

        async def receive():
            try:
                async for data in ws:
                    if not isinstance(data, bytes):
                        raise CheckFailed("VNC server sent non-binary data")
                    wire_writer.write(data)
                    await wire_writer.drain()
            finally:
                wire_writer.close()

        async def send():
            while data := await wire_reader.read(65536):
                await ws.send(data)

        async with asyncio.TaskGroup() as group:
            incoming = group.create_task(receive())
            outgoing = group.create_task(send())
            try:
                viewer = await asyncvnc.Client.create(rfb_reader, rfb_writer)
                if not (0 < viewer.video.width <= 8192 and 0 < viewer.video.height <= 8192):
                    raise CheckFailed("VNC returned invalid desktop dimensions")
                frame = await viewer.screenshot()
                return frame.shape[1], frame.shape[0]
            finally:
                incoming.cancel()
                outgoing.cancel()


async def check(sandbox_id, reservation_id):
    key = os.environ.get("DAYTONA_API_KEY")
    if not key:
        raise CheckFailed("DAYTONA_API_KEY is missing")
    api_url = os.getenv("DAYTONA_V2_API_URL", "https://api.daytona.com").rstrip("/")
    daytona_origin(api_url)
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(base_url=api_url, headers=headers, timeout=10) as client:
        sandbox, reservation = await asyncio.gather(
            client.get(f"/sandboxes/{quote(sandbox_id, safe='')}"),
            client.get(f"/reservations/{quote(reservation_id, safe='')}"),
        )
        sandbox = sandbox.raise_for_status().json()
        reservation = reservation.raise_for_status().json()
    if (sandbox.get("id"), sandbox.get("class"), sandbox.get("status")) != (sandbox_id, "macos", "started"):
        raise CheckFailed("The supplied sandbox must be a running Mac")
    if sandbox.get("reservation_id") != reservation_id or reservation.get("id") != reservation_id:
        raise CheckFailed("Sandbox and reservation do not match")
    if reservation.get("status") != "active" or not reservation.get("period_end"):
        raise CheckFailed("Mac reservation is inactive or lacks an expiry")
    expiry = datetime.fromisoformat(reservation["period_end"])
    if expiry.tzinfo is None or expiry <= datetime.now(UTC):
        raise CheckFailed("Mac reservation lacks a future expiry")
    host = daytona_origin(sandbox["toolbox_proxy_url"])
    address = f"wss://{host}/vnc/{quote(sandbox_id, safe='')}"
    started = monotonic()
    async with asyncio.timeout(15), ConnectOnce(
        address, additional_headers=headers, subprotocols=["binary"], proxy=None, logger=_wire_log,
        compression=None, max_size=32 * 1024 * 1024, open_timeout=5, close_timeout=1,
    ) as ws:
        width, height = await read_frame(ws)
        first_frame_ms = (monotonic() - started) * 1000
    print(json.dumps({
        "sandbox_class": "macos", "reservation_expires_at": expiry.isoformat(),
        "auto_renew": reservation.get("auto_renew"), "width": width, "height": height,
        "first_vnc_frame_ms": round(first_frame_ms, 1),
    }))
    if first_frame_ms >= 3000:
        raise CheckFailed("The VNC first frame exceeded the 3-second target")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox", required=True)
    parser.add_argument("--reservation", required=True)
    args = parser.parse_args()
    try:
        asyncio.run(check(args.sandbox, args.reservation))
    except CheckFailed as exc:
        sys.exit(str(exc))
    except httpx.HTTPStatusError as exc:
        sys.exit(f"Daytona metadata request failed (HTTP {exc.response.status_code})")
    except Exception as exc:  # noqa: BLE001 - third-party errors may echo credentials.
        # Provider error messages can include credential-bearing request data.
        sys.exit(f"Mac desktop check failed ({type(exc).__name__})")
