"""Deployment and plan availability for cloud computer operating systems."""

from datetime import UTC, datetime

from ptc_agent.config.core import MacOSBinding
from ptc_agent.core.sandbox.providers import provider_class
from src.config.settings import get_infrastructure_config
from src.server.dependencies.usage_limits import get_platform_access_tier


def platform_deployed(kind: str, platform: str) -> bool:
    if platform not in provider_class(kind).os_platforms:
        return False
    if platform == "linux" or (kind == "ssh" and platform == "macos"):
        return True
    if not get_infrastructure_config().multi_os_cloud_computers_enabled:
        return False
    if kind == "ssh" and platform == "windows":
        from ptc_agent.core.sandbox.providers._rdp_stream import rdp_bridge_available

        return rdp_bridge_available()
    return True


def _daytona_settings():
    from src.server.services.computer_manager import ComputerManager

    return ComputerManager.get_instance().config.sandbox.settings_for("daytona")


def mac_assignment(user_id: str) -> MacOSBinding | None:
    binding = _daytona_settings().macos_bindings.get(user_id)
    return binding if binding and binding.expires_at > datetime.now(UTC) else None


async def _platform_allowed(kind: str, platform: str, user_id: str) -> bool:
    if not platform_deployed(kind, platform):
        return False
    if kind == "daytona" and platform == "windows":
        settings = _daytona_settings()
        return bool(settings.windows_wsl_snapshot and settings.windows_wsl_distro)
    if platform == "macos" and kind != "ssh":
        if mac_assignment(user_id) is None:
            return False
        tier = await get_platform_access_tier(user_id)
        return tier is not None and tier >= 2
    return True


async def offered_platforms(kind: str, user_id: str) -> list[str]:
    return [
        platform for platform in provider_class(kind).os_platforms
        if await _platform_allowed(kind, platform, user_id)
    ]


async def cloud_os_accessible(row: dict) -> bool:
    """Called with an owned row before starting, reconnecting or issuing access."""
    platform = row.get("os_platform")
    if platform is None or platform == "linux":
        return True
    kind = row["kind"]
    if not await _platform_allowed(kind, platform, row["user_id"]):
        return False
    if platform == "macos" and kind != "ssh":
        expires = row.get("reservation_expires_at")
        assigned = mac_assignment(row["user_id"])
        config = row.get("provider_config") or {}
        return bool(
            assigned and expires and expires > datetime.now(UTC)
            and row.get("reservation_id") == assigned.reservation_id
            and config.get("macos_sandbox_id") == assigned.sandbox_id
            and str(row.get("computer_id")) == str(assigned.computer_id)
            and row.get("provider_ref") in (None, assigned.sandbox_id)
        )
    return True
