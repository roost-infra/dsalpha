from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.services import cloud_computers as cloud

pytestmark = pytest.mark.asyncio


@pytest.fixture
def deployment(monkeypatch):
    settings = SimpleNamespace(multi_os_cloud_computers_enabled=False)
    monkeypatch.setattr(cloud, "get_infrastructure_config", lambda: settings)
    monkeypatch.setattr(cloud, "provider_class", lambda kind: SimpleNamespace(
        os_platforms=("linux", "macos", "windows"),
    ))
    binding = SimpleNamespace(sandbox_id="vm", computer_id="computer", reservation_id="allocation",
                              expires_at=datetime.now(UTC) + timedelta(hours=2))
    monkeypatch.setattr(cloud, "_daytona_settings", lambda: SimpleNamespace(
        macos_bindings={"owner": binding}, windows_wsl_snapshot=None, windows_wsl_distro=None,
    ))
    lookup = AsyncMock(return_value=2)
    monkeypatch.setattr(cloud, "get_platform_access_tier", lookup)
    return settings, lookup


async def test_rollout_preserves_linux_and_user_owned_mac(deployment):
    _, lookup = deployment
    assert await cloud.offered_platforms("daytona", "owner") == ["linux"]
    assert await cloud.offered_platforms("ssh", "owner") == ["linux", "macos"]
    lookup.assert_not_awaited()


@pytest.mark.parametrize("bridge", [False, True])
async def test_windows_ssh_offer_and_row_require_rdp(deployment, monkeypatch, bridge):
    from ptc_agent.core.sandbox.providers import _rdp_stream
    from src.server.app.computers import computer_desktop_transport

    settings, _ = deployment
    settings.multi_os_cloud_computers_enabled = True
    monkeypatch.setattr(_rdp_stream, "rdp_bridge_available", lambda: bridge)
    assert ("windows" in await cloud.offered_platforms("ssh", "owner")) is bridge
    row = {"kind": "ssh", "os_platform": "windows",
           "provider_config": {"os": "Linux", "wsl_rdp": True}}
    assert computer_desktop_transport(row) == ("rdp-ssh" if bridge else None)
    for unverified in ({"os": "Linux"}, {"os": "Linux", "wsl_rdp": True, "helper": True}):
        assert computer_desktop_transport({**row, "provider_config": unverified}) is None


@pytest.mark.parametrize("tier,allowed", [(None, False), (1, False), (2, True), (3, True)])
async def test_managed_mac_needs_pro_and_live_reservation(deployment, tier, allowed):
    settings, lookup = deployment
    settings.multi_os_cloud_computers_enabled = True
    lookup.return_value = tier
    row = {"kind": "daytona", "user_id": "owner", "os_platform": "macos",
           "provider_config": {"macos_sandbox_id": "vm"}, "computer_id": "computer",
           "reservation_id": "allocation", "reservation_expires_at": datetime.now(UTC) + timedelta(hours=2)}
    assert ("macos" in await cloud.offered_platforms("daytona", "owner")) is allowed
    assert await cloud.cloud_os_accessible(row) is allowed
    assert not await cloud.cloud_os_accessible({**row, "reservation_id": None})
    assert not await cloud.cloud_os_accessible({**row, "reservation_expires_at": datetime.now(UTC)})


async def test_toggle_alone_cannot_enable_unsupported_provider(deployment, monkeypatch):
    settings, lookup = deployment
    settings.multi_os_cloud_computers_enabled = True
    monkeypatch.setattr(cloud, "provider_class", lambda kind: SimpleNamespace(os_platforms=("linux",)))
    assert await cloud.offered_platforms("daytona", "owner") == ["linux"]
    assert not await cloud.cloud_os_accessible({"kind": "daytona", "user_id": "owner", "os_platform": "windows"})
    lookup.assert_not_awaited()
