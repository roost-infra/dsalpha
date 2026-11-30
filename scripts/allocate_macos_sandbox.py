# /// script
# requires-python = ">=3.13"
# dependencies = ["daytona==2.3.0"]
# ///
"""Allocate an acceptance sandbox on a Mac the operator already reserved.

With DAYTONA_API_KEY set, preview capacity and the existing reservation's price:
    uv run --script scripts/allocate_macos_sandbox.py --reservation ID --computer UUID
Add --apply to allocate an ephemeral sandbox until the reservation expires.
Use --workspace-check --apply with a fresh computer UUID to allocate a
persistent acceptance sandbox, check Darwin process/file access, pause it,
resume it on the same reservation, and read the file back. Delete this sandbox
when finished. Repeating the command reuses the same labeled sandbox.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from uuid import UUID

from daytona import AsyncDaytona, DaytonaError
from daytona.v2 import MacosResources


class AdmissionError(Exception):
    pass


async def active_reservation(api, reservation_id):
    if not reservation_id.strip() or reservation_id.strip().lower() == "new":
        raise AdmissionError("Supply an existing reservation ID")
    reservation = await api.reservations.get(reservation_id)
    if reservation.id != reservation_id or reservation.status != "active":
        raise AdmissionError("Reservation is inactive or has a different ID")
    if reservation.auto_renew or reservation.renewal_pending:
        raise AdmissionError(
            "An active sandbox on this reservation can trigger renewal"
        )
    if not reservation.period_end or reservation.period_end <= datetime.now(UTC):
        raise AdmissionError("Reservation has expired")
    return reservation


async def check_workspace(api, sandbox_id, reservation_id, labels):
    async def bound_sandbox():
        await active_reservation(api, reservation_id)
        target = await api.get(sandbox_id)
        if (
            target.id != sandbox_id
            or target.sandbox_class != "macos"
            or target.reservation_id != reservation_id
            or target.persistent is not True
            or not labels.items() <= (target.labels or {}).items()
        ):
            raise AdmissionError(
                "Expected the original persistent acceptance Mac on its reservation"
            )
        return target

    # A previous invocation can have been interrupted immediately after pause.
    target = await bound_sandbox()
    if target.state == "paused":
        await target.resume(timeout=90)
        target = await bound_sandbox()
    if target.state != "started":
        raise AdmissionError(
            "A stopped or transitioning Mac requires operator inspection"
        )
    tools = await target.process.run(
        'test "$(uname -s)" = Darwin && command -v python3 >/dev/null && '
        'command -v node >/dev/null && printf "%s" "$HOME"',
        login=True,
        execution_timeout=15,
        timeout=20,
    )
    home = PurePosixPath(tools.stdout.strip())
    if (
        tools.exit_code != 0
        or not home.is_relative_to("/Users")
        or len(home.parts) != 3
    ):
        raise AdmissionError("Darwin user home, Python or Node could not be confirmed")
    marker = secrets.token_hex(16)
    path = str(home / f".dsalpha-acceptance-{marker}")
    await target.fs.write_bytes(path, marker.encode(), atomic=True)
    try:
        response = await target.process.run(
            argv=["/bin/cat", path],
            execution_timeout=10,
            timeout=15,
        )
        if response.exit_code != 0 or response.stdout != marker:
            raise AdmissionError(
                "Process and filesystem APIs did not read the same file"
            )
        target = await bound_sandbox()
        await target.pause(timeout=90)
        target = await bound_sandbox()
        if target.state != "paused":
            raise AdmissionError("Pause did not retain a sandbox on its reservation")
        await target.resume(timeout=90)
        target = await bound_sandbox()
        if (
            target.state != "started"
            or await target.fs.read_bytes(path, max_response_bytes=128)
            != marker.encode()
        ):
            raise AdmissionError("Resume did not restore the original workspace file")
        return {
            "darwin_process_and_fs": True,
            "file_survived_resume": True,
            "mac_boot_mode": target.mac_boot_mode,
        }
    finally:
        # Never issue a general start: it may purchase capacity. A paused run
        # can be resumed by retrying this check with the same computer UUID.
        target = await bound_sandbox()
        if target.state == "started":
            await target.fs.remove(path)


async def allocate(
    api, reservation_id, computer_id, *, apply=False, workspace_check=False
):
    reservation = await active_reservation(api, reservation_id)
    catalog = await api.mac_models.catalog(region=reservation.region)
    option = next(
        (
            offer
            for region in catalog.regions
            if region.id == reservation.region
            for offer in region.models
            if offer.model.id == reservation.model
        ),
        None,
    )
    if option is None:
        raise AdmissionError("Reserved model is missing from its regional catalog")
    name = f"dsalpha-{computer_id}"
    labels = {
        "dsalpha-computer": str(computer_id),
        "dsalpha-reservation": reservation_id,
    }
    report = {
        "reservation": reservation_id,
        "region": reservation.region,
        "expires_at": reservation.period_end.isoformat(),
        "slots_used": reservation.slots_used,
        "slots_total": option.model.max_sandboxes,
        "period_price_cents": option.price.period_cents if option.price else None,
        "currency": option.price.currency if option.price else None,
        "period_seconds": reservation.period_seconds,
    }
    # Recover an existing successful create before inspecting remaining capacity.
    # The previous attempt may have filled the last slot before its reply was lost.
    matches = await api.find_by_name(name, region=reservation.region)
    if matches:
        if len(matches) != 1:
            raise AdmissionError(
                "The region has multiple sandboxes with this computer's name"
            )
        existing = await api.get(matches[0].id)
        if (
            existing.sandbox_class != "macos"
            or existing.reservation_id not in (None, reservation_id)
            or not labels.items() <= (existing.labels or {}).items()
        ):
            raise AdmissionError(
                "Existing sandbox does not match this computer and reservation"
            )
        if workspace_check and existing.persistent is not True:
            raise AdmissionError(
                "Use a fresh computer UUID for a persistent workspace check"
            )
        result = {**report, "sandbox": existing.id, "state": existing.state}
        if apply and workspace_check:
            result.update(
                await check_workspace(api, existing.id, reservation_id, labels)
            )
            result["state"] = "started"
        return result
    if reservation.period_end <= datetime.now(UTC) + timedelta(minutes=5):
        raise AdmissionError("The five-minute provisioning window extends past expiry")
    capacity = reservation.capacity
    used = reservation.resources_used
    if capacity is None or reservation.slots_used >= option.model.max_sandboxes:
        raise AdmissionError("No available slot on the reserved Mac")
    if (
        capacity.cores - used.cores < 4
        or capacity.memory_mib - used.memory_mib < 4096
        or capacity.disk_mib - used.disk_mib < 81920
    ):
        raise AdmissionError(
            "Insufficient capacity for 4 cores, 4 GiB RAM and an 80 GiB disk"
        )
    if not apply:
        return {**report, "state": "available"}
    # Daytona makes the final capacity decision if several clients pass the
    # preflight together. A concrete reservation ID forbids auto-reservation.
    sandbox = await api.create_macos(
        "base-macos",
        name=name,
        labels=labels,
        region=reservation.region,
        reservation=reservation.id,
        persistent=workspace_check,
        idempotency_key=name,
        resources=MacosResources(cpu=4, memory=4, disk=80),
        create_timeout_seconds=300,
        wait_seconds=30,
    )
    result = {**report, "sandbox": sandbox.id, "state": sandbox.state}
    if workspace_check:
        result.update(await check_workspace(api, sandbox.id, reservation_id, labels))
        result["state"] = "started"
    return result


async def main(args):
    if not os.getenv("DAYTONA_API_KEY"):
        raise AdmissionError("DAYTONA_API_KEY is missing")
    async with AsyncDaytona() as client:
        report = await allocate(
            client.v2,
            args.reservation,
            args.computer,
            apply=args.apply,
            workspace_check=args.workspace_check,
        )
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reservation", required=True)
    parser.add_argument("--computer", type=UUID, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--workspace-check",
        action="store_true",
        help="Check a persistent acceptance Mac's workspace and pause/resume under --apply",
    )
    try:
        asyncio.run(main(parser.parse_args()))
    except AdmissionError as exc:
        sys.exit(str(exc))
    except DaytonaError as exc:
        sys.exit(f"Daytona refused the operation ({type(exc).__name__})")
