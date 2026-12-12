from unittest.mock import AsyncMock, Mock

import pytest

from ptc_agent.core.sandbox.providers._rdp_probe import has_wsl_rdp

RELEASE = "6.6.91.2-microsoft-standard-WSL2"


@pytest.mark.asyncio
@pytest.mark.parametrize(("release", "helper"), [("6.8.0-linux", False), ("4.4-Microsoft", False), (RELEASE, True)])
async def test_only_probes_ssh_paired_wsl2(release, helper):
    connection = AsyncMock()
    assert not await has_wsl_rdp(connection, kernel_release=release, helper=helper)
    connection.open_connection.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("confirm", "expected"), [
    ("030000130ed000001234000200080002000000", True),
    ("030000130ed000001234000300080002000000", False),
    ("485454502f312e3120323030204f4b0d0a0d0a", False),
])
async def test_requires_secure_rdp_negotiation(confirm, expected):
    reader = AsyncMock()
    reader.readexactly.return_value = bytes.fromhex(confirm)
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    connection = AsyncMock()
    connection.open_connection.return_value = (reader, writer)
    assert await has_wsl_rdp(connection, kernel_release=RELEASE, helper=False) is expected
    connection.open_connection.assert_awaited_once_with("127.0.0.1", 3389)
    writer.close.assert_called_once()
