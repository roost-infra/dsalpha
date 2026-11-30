"""Live Windows Computer Use check for #49. Creates and deletes one billable Windows VM.

Run on Linux with DAYTONA_API_KEY from a Windows-enabled Daytona organization:
SANDBOX_TEST_PROVIDERS=daytona SANDBOX_TEST_WINDOWS_DESKTOP=1 uv run pytest -m integration \
    tests/integration/sandbox/providers/test_daytona_windows_desktop.py -v

To also verify a prepared Windows snapshot's WSL workspace, set
SANDBOX_TEST_WINDOWS_WSL_SNAPSHOT and SANDBOX_TEST_WSL_DISTRO to its registered
distribution. The probe runs as the toolbox's own account.
"""

import asyncio
import io
import os
import shlex
from time import monotonic
from uuid import uuid4

import pytest
from daytona import (
    AsyncDaytona,
    CreateSandboxFromSnapshotParams,
    DaytonaConfig,
)
from PIL import Image

from ptc_agent.config.core import DaytonaConfig as WorkspaceConfig
from ptc_agent.core.sandbox.providers.daytona_runtime import DaytonaRuntime
from ptc_agent.core.sandbox.providers.daytona_windows import DaytonaWindowsProvider
from tests.integration.conftest import requested_sandbox_providers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider_daytona,
    pytest.mark.asyncio,
]

# A change to the guest's screen proves that the input affected a real window.
# Use distinctive colours so a cursor animation cannot count as an echo.
_FORM = """
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form = New-Object Windows.Forms.Form
$form.WindowState = 'Maximized'
$form.FormBorderStyle = 'None'
$form.TopMost = $true
$form.KeyPreview = $true
$form.BackColor = [Drawing.Color]::FromArgb(211,71,151)
$form.Add_Shown({ $form.Activate() })
$form.Add_MouseDown({ $form.BackColor = [Drawing.Color]::FromArgb(34,187,103) })
$form.Add_KeyDown({ if ($_.KeyCode -eq 'Return') { $form.BackColor = [Drawing.Color]::FromArgb(67,93,201) } })
[void]$form.ShowDialog()
"""


async def _wait_for_colour(runtime, rgb, timeout):
    async with asyncio.timeout(timeout):
        while True:
            frame = await runtime.desktop_screenshot()
            with Image.open(io.BytesIO(frame)) as image:
                xy = image.width // 3, image.height // 3
                sample = image.convert("RGB").getpixel(xy)
            if all(
                abs(channel - target) <= 12
                for channel, target in zip(sample, rgb, strict=True)
            ):
                return xy
            await asyncio.sleep(0.025)


async def _check_wsl_workspace(runtime):
    probe = f"dsalpha-check-{uuid4().hex}"
    directory = f"{runtime.working_dir}/{probe}"
    quoted = shlex.quote(directory)
    assert (await runtime.exec(f"mkdir -m 700 -- {quoted}")).exit_code == 0
    await runtime.upload_file(b"file-to-shell", f"{directory}/input")
    assert (await runtime.exec(f"cat {quoted}/input")).stdout.strip() == "file-to-shell"
    await runtime.create_session(probe)
    try:
        command = await runtime.session_execute(
            probe, f"cd {quoted} && cp input result && echo session >> result"
        )
        async with asyncio.timeout(30):
            while (
                logs := await runtime.session_command_logs(probe, command)
            ).exit_code is None:
                await asyncio.sleep(0.2)
        assert logs.exit_code == 0
        assert (
            await runtime.download_file(f"{directory}/result")
            == b"file-to-shellsession\n"
        )
        assert "result" in {
            entry["name"] for entry in await runtime.list_files(directory)
        }
        process = await runtime.open_stream("read -r line && printf '%s\\n' \"$line\"")
        try:
            async with asyncio.timeout(30):
                await process.write(b"typed-over-WSL\n")
                assert (await process.stdout.readline()).strip() == b"typed-over-WSL"
                assert await process.wait() == 0
        finally:
            await process.close()
        tools = 'for t in python3 node bash setsid flock timeout tar mount fusermount3; do command -v "$t" || exit 1; done'
        assert (await runtime.exec(tools)).exit_code == 0
        mount = await runtime.exec_as_root(
            f"cd {quoted} && mkdir mount && mount -t tmpfs -o size=1m tmpfs mount && "
            "trap 'umount mount' EXIT && touch mount/check && test -e mount/check"
        )
        assert mount.exit_code == 0
    finally:
        await runtime.delete_session(probe)


async def test_windows_native_click_and_key_echo(record_property):
    if (
        os.getenv("SANDBOX_TEST_WINDOWS_DESKTOP") != "1"
        or "daytona" not in requested_sandbox_providers()
    ):
        pytest.skip(
            "Set SANDBOX_TEST_WINDOWS_DESKTOP=1 and select the Daytona provider"
        )
    if not os.getenv("DAYTONA_API_KEY"):
        pytest.fail("Windows desktop acceptance requires DAYTONA_API_KEY")

    sdk = AsyncDaytona(
        DaytonaConfig(
            api_key=os.environ["DAYTONA_API_KEY"],
            api_url=os.getenv("DAYTONA_BASE_URL", "https://app.daytona.io/api"),
        )
    )
    sandbox = None
    provider = None
    try:
        snapshot = os.getenv("SANDBOX_TEST_WINDOWS_WSL_SNAPSHOT")
        if snapshot:
            config = WorkspaceConfig(
                api_key=os.environ["DAYTONA_API_KEY"],
                base_url=os.getenv("DAYTONA_BASE_URL", "https://app.daytona.io/api"),
                os_platform="windows",
                windows_wsl_snapshot=snapshot,
                windows_wsl_distro=os.environ["SANDBOX_TEST_WSL_DISTRO"],
                auto_stop_interval=300,
                auto_archive_interval=600,
                auto_delete_interval=900,
            )
            provider = DaytonaWindowsProvider(config)
            created = await provider.create()
            sandbox = created.raw
            native = await provider.get(created.id)
            await _check_wsl_workspace(native)
        else:
            sandbox = await sdk.create(
                CreateSandboxFromSnapshotParams(
                    snapshot="windows-small",
                    ephemeral=True,
                    auto_stop_interval=5,
                    ttl_minutes=15,
                ),
                timeout=180,
            )
            native = DaytonaRuntime(sandbox)
        identity = await sandbox.process.exec("cmd.exe /d /c ver")
        assert identity.exit_code == 0 and "windows" in identity.result.lower()
        await native.start_desktop()
        # Start in the interactive desktop's own logon session using Run. A
        # toolbox process may run in a service session invisible to the user.
        path = await sandbox.get_work_dir()
        fixture = path.rstrip("/\\") + "\\dsalpha-desktop-check.cmd"
        form_command = "; ".join(_FORM.strip().splitlines())
        launcher = f'@powershell.exe -NoProfile -STA -Command "{form_command}"\r\n'
        await sandbox.fs.upload_file(launcher.encode("ascii"), fixture)
        await native.desktop_key("r", ["meta"])
        # "windows-small" ships an English shell.
        async with asyncio.timeout(10):
            while True:
                current = await sandbox.computer_use.display.get_windows(
                    request_timeout=3
                )
                if any(
                    window.title == "Run" and window.is_active is not False
                    for window in current.windows or []
                ):
                    break
                await asyncio.sleep(0.1)
        await native.desktop_type(f'"{fixture}"')
        await native.desktop_key("Enter", [])

        xy = await _wait_for_colour(native, (211, 71, 151), 20)
        # Sample away from the cursor, which may cover its click coordinates.
        started = monotonic()
        await native.desktop_click(xy[0] + 30, xy[1])
        await _wait_for_colour(native, (34, 187, 103), 5)
        click_ms = (monotonic() - started) * 1000
        started = monotonic()
        await native.desktop_key("Enter", [])
        await _wait_for_colour(native, (67, 93, 201), 5)
        key_ms = (monotonic() - started) * 1000
        record_property("windows_click_echo_ms", round(click_ms))
        record_property("windows_key_echo_ms", round(key_ms))
        assert max(click_ms, key_ms) < 800, (click_ms, key_ms)
    finally:
        try:
            if sandbox is not None:
                await sdk.delete(sandbox, wait=True, timeout=120)
        finally:
            try:
                if provider is not None:
                    await provider.close()
            finally:
                await sdk.close()
