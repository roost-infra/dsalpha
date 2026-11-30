import json
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import default

import httpx
import pytest

from ptc_agent.config.core import DaytonaConfig, MacOSBinding
from ptc_agent.core.sandbox.providers import build_provider
from ptc_agent.core.sandbox.providers.daytona_macos import (
    MAC_WORKSPACE,
    DaytonaMacProvider,
    MacRuntime,
)
from ptc_agent.core.sandbox.runtime import RuntimeState


@pytest.fixture
def mac():
    computer = "49958544-d5d5-465c-bdad-cb342e85f43b"
    binding = MacOSBinding(
        computer_id=computer,
        sandbox_id="sbx_mac",
        reservation_id="res_mac",
        region="us",
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    vm = {
        "id": binding.sandbox_id,
        "class": "macos",
        "persistent": True,
        "region_id": "us",
        "status": "started",
        "reservation_id": binding.reservation_id,
        "toolbox_proxy_url": "https://toolbox.daytona.io/toolbox",
        "ssh_gateway_host": "ssh.daytona.io",
        "ssh_gateway_port": 2222,
        "labels": {
            "dsalpha-computer": computer,
            "dsalpha-reservation": binding.reservation_id,
        },
    }
    lease = {
        "id": binding.reservation_id,
        "region_id": "us",
        "status": "active",
        "auto_renew": False,
        "renewal_pending": False,
        "period_end": binding.expires_at.isoformat(),
    }
    writes = []
    files = {}

    def request(req):
        path = req.url.path
        if req.method == "GET" and path == "/sandboxes/sbx_mac":
            return httpx.Response(200, json=vm)
        if req.method == "GET" and path == "/reservations/res_mac":
            return httpx.Response(200, json=lease)
        writes.append(path)
        if path == "/sandboxes/sbx_mac/resume":
            vm["status"] = "started"
        elif path == "/sandboxes/sbx_mac/pause":
            vm["status"] = "paused"
        elif path == "/toolbox/sbx_mac/files/upload":
            assert req.url.params["atomic"] == "true"
            multipart = BytesParser(policy=default).parsebytes(
                b"Content-Type: "
                + req.headers["content-type"].encode()
                + b"\r\n\r\n"
                + req.content
            )
            (part,) = multipart.iter_parts()
            files[req.url.params["path"]] = part.get_payload(decode=True)
        elif path == "/toolbox/sbx_mac/files/download":
            return httpx.Response(200, content=files[req.url.params["path"]])
        elif path == "/toolbox/sbx_mac/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "name": name.rsplit("/", 1)[-1],
                        "size": len(value),
                        "mode": "-rw-------",
                        "owner": "501",
                        "group": "20",
                        "isDir": False,
                        "modifiedAt": "2026-11-30T08:00:00Z",
                    }
                    for name, value in files.items()
                ],
            )
        elif path == "/toolbox/sbx_mac/processes":
            body = json.loads(req.content)
            assert body["shell"] == "/bin/bash" and body["timeoutMs"] > 0
            if "/usr/sbin/screencapture" in body["shellCommand"]:
                files[body["shellCommand"].split()[-1]] = b"\xff\xd8\xff\xd9"
            elif "/bin/rm -f --" in body["shellCommand"]:
                del files[body["shellCommand"].split()[-1]]
            return httpx.Response(
                200,
                json={
                    "state": "terminal",
                    "exitCode": 0,
                    "id": "job",
                    "logs": {
                        "eof": True,
                        "frames": [{"channel": "stdout", "data": "current"}],
                    },
                },
            )
        elif path == "/sandboxes/sbx_mac/access-token":
            assert json.loads(req.content) == {
                "operations": ["ssh"],
                "ports": [],
                "ttl_seconds": 600,
            }
            return httpx.Response(
                200,
                json={"access_token": "example", "operations": ["ssh"], "ports": []},
            )
        else:
            pytest.fail(f"Unexpected Mac API route {req.method} {path}")
        return httpx.Response(204)

    return (
        vm,
        lease,
        writes,
        MacRuntime(httpx.AsyncClient(transport=httpx.MockTransport(request)), binding),
    )


@pytest.mark.asyncio
async def test_mac_file_panel_and_binary_desktop_capture(mac, tmp_path):
    *_, runtime = mac
    path = MAC_WORKSPACE + "/a résumé.txt"
    binary = b"\x00\x01\xff\x88"
    local = tmp_path / "payload.bin"
    local.write_bytes(binary)
    await runtime.upload_files([(str(local), path)])
    assert await runtime.download_file(path) == binary
    assert (
        b"".join([part async for part in runtime.download_file_stream(path)]) == binary
    )
    assert await runtime.desktop_screenshot() == b"\xff\xd8\xff\xd9"
    entries = await runtime.list_files(MAC_WORKSPACE)
    assert [(entry["name"], entry["is_dir"], entry["size"]) for entry in entries] == [
        ("a résumé.txt", False, len(binary))
    ]


@pytest.mark.asyncio
async def test_attached_mac_uses_only_pause_and_resume(mac):
    vm, _, writes, runtime = mac
    await runtime.stop()
    assert await runtime.get_state() == RuntimeState.STOPPED
    await runtime.start()
    assert await runtime.get_state() == RuntimeState.RUNNING
    assert (
        await runtime.ssh_command(10)
        == "ssh -p 2222 -l 'sbx_mac#example' -- ssh.daytona.io"
    )
    vm["status"] = "stopped"
    observed = writes.copy()
    with pytest.raises(RuntimeError, match="operator recovery"):
        await runtime.start()
    assert writes == observed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["renewal", "reservation", "identity", "expiry", "region", "persistent"]
)
async def test_mismatched_mac_cannot_resume_or_issue_keys(mac, change):
    vm, lease, writes, runtime = mac
    if change == "renewal":
        lease["auto_renew"] = True
    elif change == "reservation":
        vm["reservation_id"] = "different"
    elif change == "identity":
        vm["labels"]["dsalpha-computer"] = "other"
    elif change == "expiry":
        lease["period_end"] = datetime.now(UTC).isoformat()
    elif change == "region":
        lease["region_id"] = "another"
    else:
        vm["persistent"] = False
    with pytest.raises(RuntimeError):
        await runtime.start()
    with pytest.raises(RuntimeError):
        await runtime.ssh_command(10)
    assert writes == []


@pytest.mark.asyncio
async def test_provider_factory_resolves_matching_mac(mac):
    *_, runtime = mac
    binding = runtime.binding
    cfg = DaytonaConfig(
        api_key="example",
        os_platform="macos",
        macos_bindings={"owner": binding},
        macos_computer_id=binding.computer_id,
        macos_sandbox_id=binding.sandbox_id,
        macos_reservation_id=binding.reservation_id,
        target=binding.region,
    )
    provider = build_provider("daytona", cfg, working_dir=MAC_WORKSPACE)
    assert isinstance(provider, DaytonaMacProvider)
    assert not provider.mounts_livefs and not provider.recreatable
    with pytest.raises(ValueError, match="differs"):
        await provider.get("wrong")
    await provider.close()
