"""Browser → RFB → FreeRDP → SSH → xrdp in a fresh, offline container.

From the repository root with langalpha-sandbox-desktop:local available:

    docker build -t dsalpha-49-rdp-fixture:local tests/integration/sandbox/rdp_fixture
    docker run --rm --network none --shm-size=512m -v "${PWD}:/work:ro" dsalpha-49-rdp-fixture:local

The generated account, keys, xrdp service, and Chromium run in this container.
The target implements RDP with xrdp. Native Windows NLA requires a Windows host.
"""

import asyncio
import hashlib
import secrets
import ssl
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
from runpy import run_path

import asyncssh
from aiohttp import web
from playwright.async_api import async_playwright

bridge = run_path("src/ptc_agent/core/sandbox/providers/_rdp_stream.py")


async def wait_port(port):
    async with asyncio.timeout(12):
        while True:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                return
            except ConnectionRefusedError:
                await asyncio.sleep(0.1)


async def run(temp, processes):
    def start(*args, secret_input=None):
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=log, stderr=log)
        processes.callback(stop, process)
        if secret_input:
            process.stdin.write(secret_input)
        process.stdin.close()
        return process

    if not Path("/.dockerenv").exists() or {
        nic.name for nic in Path("/sys/class/net").iterdir()
    } != {"lo"}:
        raise RuntimeError(
            "Run this disposable fixture with docker run --rm --network none."
        )
    log = processes.enter_context((temp / "fixture.log").open("w+b"))
    password = secrets.token_urlsafe(24)
    seccomp_probe = """\
import errno, runpy, socket
runpy.run_path('src/ptc_agent/core/sandbox/providers/_rdp_client.py')['restrict_network']()
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        socket.socket(family, socket.SOCK_STREAM)
    except PermissionError as e:
        assert e.errno == errno.EACCES
    else:
        raise AssertionError('FreeRDP may open IP sockets outside its SSH channel')
with socket.socket(socket.AF_UNIX):
    pass
"""
    await asyncio.to_thread(subprocess.run, ["/usr/bin/python3", "-I", "-c", seccomp_probe], check=True)
    await asyncio.to_thread(
        subprocess.run,
        ["chpasswd"],
        input=f"workspace:{password}\n".encode(),
        check=True,
    )
    # The fixture trust anchors and account password last only until docker exits.
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key.write_private_key(temp / "host_key")
    (temp / "host_key").chmod(0o600)
    (temp / "authorized_keys").write_bytes(client_key.export_public_key())
    (temp / "known_hosts").write_bytes(
        b"[127.0.0.1]:2222 " + host_key.export_public_key()
    )
    Path("/run/sshd").mkdir(exist_ok=True)
    start(
        "/usr/sbin/sshd",
        "-D",
        "-e",
        "-f",
        "/dev/null",
        "-p",
        "2222",
        "-h",
        str(temp / "host_key"),
        "-o",
        "ListenAddress=127.0.0.1",
        "-o",
        "PasswordAuthentication=no",
        "-o",
        "StrictModes=no",
        "-o",
        f"AuthorizedKeysFile={temp}/authorized_keys",
        "-o",
        "PermitOpen=127.0.0.1:3389",
        "-o",
        "Subsystem=sftp internal-sftp",
    )
    # sshd reads the file as the username, including the parent directory.
    temp.chmod(0o711)
    (temp / "authorized_keys").chmod(0o644)
    config = Path("/etc/xrdp/xrdp.ini")
    config.write_text(
        config.read_text().replace("\nport=3389\n", "\nport=tcp://127.0.0.1:3389\n")
    )
    Path("/etc/xrdp/startwm.sh").write_text(
        "#!/bin/sh\nexec xterm -geometry 80x24+0+0 -bg '#115599' -title Fixture\n"
    )
    Path("/run/xrdp").mkdir(exist_ok=True)
    await asyncio.to_thread(
        subprocess.run, ["sh", "/usr/share/xrdp/socksetup"], check=True
    )
    start("xrdp-sesman", "--nodaemon")
    start("xrdp", "--nodaemon")
    await wait_port(2222)
    await wait_port(3389)
    cert = ssl.PEM_cert_to_DER_cert(Path("/etc/xrdp/cert.pem").read_text())
    pin = hashlib.sha256(cert).hexdigest()
    async with asyncssh.connect(
        "127.0.0.1",
        port=2222,
        username="workspace",
        known_hosts=str(temp / "known_hosts"),
        client_keys=[client_key],
    ) as ssh:
        # Exercise the Windows registration probe against an actual RDP
        # listener reached inside this SSH connection. Only the kernel
        # release is supplied: this disposable xrdp target runs on Linux.
        probe = run_path("src/ptc_agent/core/sandbox/providers/_rdp_probe.py")
        assert await probe["has_wsl_rdp"](
            ssh, kernel_release="6.6.91.2-microsoft-standard-WSL2", helper=False
        ), "Registration could not negotiate TLS with the paired RDP listener"
        wrong = bridge["RDPCredentials"]("workspace", password, "00" * 32, ".")
        try:
            async with bridge["rdp_stream"](ssh, wrong, _security="tls"):
                raise AssertionError("A mismatching certificate was accepted")
        except ConnectionError:
            pass
        creds = bridge["RDPCredentials"]("workspace", password, pin, ".")
        async with bridge["rdp_stream"](ssh, creds, _security="tls") as stream:

            async def connect(request):
                ws = web.WebSocketResponse(protocols=["binary"])
                await ws.prepare(request)

                async def inputs():
                    async for msg in ws:
                        await stream.send(msg.data)

                async def outputs():
                    async for data in stream:
                        await ws.send_bytes(data)

                tasks = [asyncio.create_task(inputs()), asyncio.create_task(outputs())]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                return ws

            app = web.Application()
            app.router.add_get("/websockify", connect)
            app.router.add_static("/", "/usr/share/novnc")
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 6080).start()
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    executable_path="/usr/local/bin/chrome-for-testing",
                    args=["--no-sandbox"],
                )
                page = await browser.new_page()
                urls = []
                page.on("request", lambda request: urls.append(request.url))
                await page.goto("http://127.0.0.1:6080/vnc_lite.html")
                await page.wait_for_function(
                    """() => {
                    const c = document.querySelector('canvas');
                    if (!c || c.width < 200) return false;
                    const {data} = c.getContext('2d').getImageData(0, 0, c.width, c.height);
                    for (let i=0; i<data.length; i+=64) {
                        if (data[i] === 17 && data[i+1] === 85 && data[i+2] === 153) return true;
                    }
                    return false;
                }""",
                    timeout=35000,
                )
                await page.locator("canvas").click(position={"x": 120, "y": 110})
                marker = secrets.token_hex(12)
                await page.keyboard.type(f"echo {marker} > /tmp/rdp-typed")
                await page.keyboard.press("Enter")
                async with asyncio.timeout(8):
                    while not Path("/tmp/rdp-typed").exists():
                        await asyncio.sleep(0.1)
                assert Path("/tmp/rdp-typed").read_text().strip() == marker
                assert all(password not in url for url in urls)
                await browser.close()
            await runner.cleanup()
        async with (
            ssh.start_sftp_client() as files,
            files.open("/tmp/rdp-typed", "r") as handle,
        ):
            ready = asyncio.Event()

            async def hold_lease():
                async with bridge["rdp_stream"](ssh, creds, _security="tls"):
                    ready.set()
                    await asyncio.Event().wait()

            lease = asyncio.create_task(hold_lease())
            try:
                async with asyncio.timeout(40):
                    await ready.wait()
            finally:
                lease.cancel()
                (result,) = await asyncio.gather(lease, return_exceptions=True)
            assert isinstance(result, asyncio.CancelledError), result
            assert (await handle.read()).strip() == marker
        for executable in ("xfreerdp3", "x11vnc", "Xvfb"):
            status = await asyncio.to_thread(
                subprocess.run,
                ["pgrep", "-x", executable],
                capture_output=True,
                check=False,
            )
            assert status.returncode == 1
        async with bridge["rdp_forward"](ssh) as transport:
            assert transport.fileno() >= 0
        assert transport.fileno() == -1
        assert (await ssh.run("true")).exit_status == 0
    assert password.encode() not in (temp / "fixture.log").read_bytes()
    print(
        "PASS: pinned SSH and RDP, browser pixels and typed input, disconnect, cancellation, child and private transport teardown, shared SFTP handle and SSH usable."
    )


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, ExitStack() as processes:
        asyncio.run(run(Path(directory), processes))
