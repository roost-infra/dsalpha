"""Identify the SSH host's loopback Remote Desktop listener without logging in."""

import asyncio
from contextlib import suppress

import asyncssh


async def has_wsl_rdp(connection, *, kernel_release: str, helper: bool) -> bool:
    if helper or "microsoft" not in kernel_release.lower() or "wsl2" not in kernel_release.lower():
        return False
    writer = None
    try:
        async with asyncio.timeout(2):
            reader, writer = await connection.open_connection("127.0.0.1", 3389)
            # TPKT/X.224 Connection Request followed by RDP Negotiation Request
            # offering TLS, CredSSP, and extended CredSSP. No credentials or input.
            writer.write(bytes.fromhex("03000013 0ee00000000000 01000800 0b000000"))
            await writer.drain()
            reply = await reader.readexactly(19)
            return (
                reply[:6] == bytes.fromhex("030000130ed0")
                and reply[11] == 2 and reply[13:15] == b"\x08\x00"
                and int.from_bytes(reply[15:], "little") in (1, 2, 8)
            )
    except (asyncssh.Error, OSError, EOFError, TimeoutError):
        return False
    finally:
        if writer is not None:
            writer.close()
            with suppress(asyncssh.Error, OSError, TimeoutError):
                async with asyncio.timeout(1):
                    await writer.wait_closed()
