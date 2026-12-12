"""Probe the actual display before publishing readiness for a computer run."""

import asyncio
import logging

from ptc_agent.core.sandbox.providers import provider_class
from src.server.database import desktop_sessions
from src.server.database.computer import get_computer
from src.server.database.session_lock import try_own_session_lock

logger = logging.getLogger(__name__)


class ComputerChanged(Exception):
    pass


async def prepare(manager, row: dict, transport: str) -> None:
    async def publish(state: str) -> None:
        if not await desktop_sessions.set_desktop_state(row, state, transport):
            raise ComputerChanged

    if row["desktop_state"] != "ready":
        await publish("starting")
    try:
        async with asyncio.timeout(43), manager.computer_runtime(row, str(row["provider_ref"])) as runtime:
            await runtime.start_desktop()
            await runtime.desktop_screenshot()
    except Exception:
        await publish("error")
        raise
    await publish("ready")


async def prepare_new_linux(manager, computer_id: str, provider_ref: str) -> None:
    """An optional desktop failure leaves the workspace available for file and agent work."""
    try:
        async with try_own_session_lock(f"desktop:start:{computer_id}") as acquired:
            if not acquired:
                return  # The owner's open request is already preparing the display.
            row = await get_computer(computer_id)
            if not row or row["status"] != "running" or row["provider_ref"] != provider_ref:
                return
            kind = row["kind"]
            if row.get("os_platform") != "linux" or kind == "ssh" or row.get("desktop_state") == "ready":
                return
            if kind == "docker" and not (row.get("provider_config") or {}).get("desktop_enabled"):
                return
            transports = provider_class(kind).desktop_transports
            if transports:
                await prepare(manager, row, transports[0])
    except Exception as exc:  # noqa: BLE001 - file and agent access survive optional display failures.
        logger.warning("Desktop preparation failed for computer %s (%s)", computer_id, type(exc).__name__)
