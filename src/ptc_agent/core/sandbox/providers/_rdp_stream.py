"""One local RDP client attached to a pinned, already authenticated SSH link."""

import asyncio
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncssh


@dataclass(frozen=True, repr=False)
class RDPCredentials:
    username: str
    password: str
    certificate_sha256: str
    domain: str = ""

    def __post_init__(self):
        for value, limit in (
            (self.username, 256),
            (self.domain, 256),
            (self.password, 1024),
        ):
            if (value and not value.isprintable()) or len(value) > limit:
                raise ValueError("Invalid RDP credentials.")
        if not self.username or not self.password:
            raise ValueError("RDP credentials are required.")
        if not re.fullmatch(
            r"(?:[a-fA-F0-9]{64}|(?:[a-fA-F0-9]{2}:){31}[a-fA-F0-9]{2})",
            self.certificate_sha256,
        ):
            raise ValueError("A SHA-256 certificate fingerprint is required.")


_CLIENT = Path(__file__).with_name("_rdp_client.py").resolve()


@cache
def rdp_bridge_available() -> bool:
    if not all(
        shutil.which(name) for name in ("xfreerdp3", "Xvfb", "x11vnc", "xwininfo")
    ):
        return False
    try:
        probe = subprocess.run(
            ["/usr/bin/python3", "-I", str(_CLIENT), "--probe"],
            timeout=2, check=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@asynccontextmanager
async def rdp_forward(
    connection: "asyncssh.SSHClientConnection",
) -> AsyncIterator[socket.socket]:
    """Pass one connected FD to FreeRDP; keep all other channels on the caller's SSH alive."""

    async def copy(reader, writer):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    remote_reader, remote_writer = await connection.open_connection("127.0.0.1", 3389)
    try:
        client, local = socket.socketpair()
        with client:
            try:
                reader, writer = await asyncio.open_connection(sock=local)
            except BaseException:
                local.close()
                raise

            async def relay():
                tasks = [
                    asyncio.create_task(copy(reader, remote_writer)),
                    asyncio.create_task(copy(remote_reader, writer)),
                ]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    writer.close()

            task = asyncio.create_task(relay())
            try:
                yield client
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                writer.close()
                with suppress(OSError, TimeoutError):
                    async with asyncio.timeout(2):
                        await writer.wait_closed()
    finally:
        remote_writer.close()
        with suppress(OSError, TimeoutError):
            async with asyncio.timeout(2):
                await remote_writer.wait_closed()


async def _stop(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


class _RFBStream:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def send(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def __aiter__(self):
        while chunk := await self.reader.read(65536):
            yield chunk


def _xauthority(path: Path):
    # FamilyWild lets Xvfb allocate an unused display with -displayfd. Each
    # instance reads only its own 0600 authority file in a 0700 directory.
    fields = (b"", b"", b"MIT-MAGIC-COOKIE-1", secrets.token_bytes(16))
    path.write_bytes(
        b"\xff\xff" + b"".join(struct.pack(">H", len(v)) + v for v in fields)
    )
    path.chmod(0o600)


@asynccontextmanager
async def rdp_stream(connection, credentials: RDPCredentials, *, _security="nla"):
    """Open one private FreeRDP display. The TLS-only mode is for the xrdp fixture."""
    if not rdp_bridge_available():
        raise RuntimeError("The RDP desktop bridge is unavailable.")
    async with AsyncExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        auth = directory / "Xauthority"
        _xauthority(auth)
        # A mismatching pin must not fall through to a system-trusted certificate.
        ca_dir = directory / "empty-ca"
        ca_dir.mkdir()
        empty = ca_dir / "empty.pem"
        empty.touch()
        env = {
            "PATH": os.defpath,
            "HOME": str(directory),
            "XAUTHORITY": str(auth),
            "SSL_CERT_FILE": str(empty),
            "SSL_CERT_DIR": str(ca_dir),
        }

        async def start(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            pass_fds=(),
        ):
            proc = await asyncio.create_subprocess_exec(
                *args,
                env=env,
                pass_fds=pass_fds,
                stdin=stdin,
                stdout=stdout,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stack.push_async_callback(_stop, proc)
            return proc

        x = await start(
            "Xvfb",
            "-displayfd",
            "1",
            "-screen",
            "0",
            "1280x800x24",
            "-auth",
            str(auth),
            "-nolisten",
            "tcp",
            stdout=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(5):
            display = (await x.stdout.readline()).strip()
        if not display.isdigit():
            raise RuntimeError("Could not allocate a private desktop display.")
        env["DISPLAY"] = ":" + display.decode("ascii")
        transport = await stack.enter_async_context(rdp_forward(connection))
        fingerprint = bytes.fromhex(
            credentials.certificate_sha256.replace(":", "")
        ).hex(":")
        rdp = await start(
            "/usr/bin/python3",
            "-I",
            str(_CLIENT),
            pass_fds=(transport.fileno(),),
            stdin=asyncio.subprocess.PIPE,
        )
        # FreeRDP 3 reads one literal argument per line. The process table and
        # environment never carry the RDP username, domain or password.
        options = [
            f"/v:|:{transport.fileno()}",
            f"/u:{credentials.username}",
            f"/p:{credentials.password}",
            f"/cert:deny,fingerprint:sha256:{fingerprint}",
            f"/sec:{_security}",
            "-multitransport",
            "-clipboard",
            "/f",
            "/log-level:ERROR",
        ]
        if credentials.domain:
            options.append(f"/d:{credentials.domain}")
        rdp.stdin.write(("\n".join(options) + "\n").encode())
        await rdp.stdin.drain()
        rdp.stdin.close()
        async with asyncio.timeout(35):
            while rdp.returncode is None:
                probe = await asyncio.create_subprocess_exec(
                    "xwininfo",
                    "-root",
                    "-tree",
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    windows, _ = await probe.communicate()
                finally:
                    await _stop(probe)
                if b"xfreerdp" in windows.lower():
                    break
                await asyncio.sleep(0.12)
            else:
                raise ConnectionError(
                    "RDP authentication or certificate verification failed."
                )
        # inetd mode takes this connected socket as its sole RFB client. No
        # other user or process can dial a VNC listener and bypass the lease.
        client, server = socket.socketpair()
        try:
            with server:
                await start(
                    "x11vnc",
                    "-inetd",
                    "-display",
                    env["DISPLAY"],
                    "-auth",
                    str(auth),
                    "-nopw",
                    "-noshm",
                    "-noclipboard",
                    stdin=server,
                    stdout=server,
                )
            reader, writer = await asyncio.open_connection(sock=client)
        except BaseException:
            client.close()
            raise

        async def monitor():
            await rdp.wait()
            writer.close()

        monitor_task = asyncio.create_task(monitor())
        try:
            yield _RFBStream(reader, writer)
        finally:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
