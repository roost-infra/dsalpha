"""Opt-in on an assigned, dedicated, running acceptance Mac.

Set DAYTONA_API_KEY, SANDBOX_TEST_PROVIDERS=daytona and SANDBOX_TEST_MAC_BINDING
to the JSON for one deployment MacOSBinding. This test installs the Darwin
workspace runtime and pauses and resumes this one non-renewing sandbox.
"""

import asyncio
import io
import os
from time import monotonic
from uuid import uuid4

import pytest
from PIL import Image

from ptc_agent.config.core import DaytonaConfig, MacOSBinding
from ptc_agent.core.sandbox.providers import build_provider
from ptc_agent.core.sandbox.providers.daytona_macos import MAC_WORKSPACE
from ptc_agent.core.sandbox.runtime import RuntimeState
from tests.integration.conftest import requested_sandbox_providers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider_daytona,
    pytest.mark.asyncio,
]


async def test_mac_workspace_pause_resume_and_desktop():
    encoded = os.getenv("SANDBOX_TEST_MAC_BINDING")
    if (
        "daytona" not in requested_sandbox_providers()
        or not encoded
        or not os.getenv("DAYTONA_API_KEY")
    ):
        pytest.skip("Requires a dedicated Daytona Mac binding and API key")
    b = MacOSBinding.model_validate_json(encoded)
    settings = DaytonaConfig(
        api_key=os.environ["DAYTONA_API_KEY"],
        os_platform="macos",
        target=b.region,
        macos_bindings={"acceptance": b},
        macos_sandbox_id=b.sandbox_id,
        macos_reservation_id=b.reservation_id,
        macos_computer_id=b.computer_id,
    )
    provider = build_provider("daytona", settings, working_dir=MAC_WORKSPACE)
    try:
        runtime = await provider.get(b.sandbox_id)
        if await runtime.get_state() != RuntimeState.RUNNING:
            pytest.fail("Start the test with the assigned acceptance sandbox running")
        runtime = await provider.create()
        marker = uuid4().hex
        path = f"{MAC_WORKSPACE}/.desktop-check-{marker}"
        await runtime.upload_file(marker.encode(), path)
        try:
            echo = await runtime.exec(f'printf "%s " "$(uname -s)"; cat {path}')
            assert echo.exit_code == 0 and echo.stdout == "Darwin " + marker
            assert any(
                row["name"] == ".desktop-check-" + marker
                for row in await runtime.list_files(MAC_WORKSPACE)
            )
            await runtime.stop(timeout=120)
            assert await runtime.get_state() == RuntimeState.STOPPED
            await runtime.start(timeout=120)
            assert await runtime.download_file(path) == marker.encode()
            started = monotonic()
            with Image.open(io.BytesIO(await runtime.desktop_screenshot())) as frame:
                frame.load()
                assert min(frame.size) > 0
            assert monotonic() - started < 3
            async with asyncio.timeout(8), runtime.desktop_stream() as stream:
                assert (await anext(aiter(stream))).startswith(b"RFB ")
            await runtime.ssh_command(1)
        finally:
            if await runtime.get_state() == RuntimeState.STOPPED:
                await runtime.start(timeout=120)
            if await runtime.get_state() == RuntimeState.RUNNING:
                await runtime.exec(f"/bin/rm -f -- {path}")
    finally:
        await provider.close()
