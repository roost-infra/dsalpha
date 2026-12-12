"""Attach an assigned persistent Daytona Cloud Mac using the v2 HTTP API.

The Linux provider keeps its legacy SDK, including self-hosted endpoints.
An assignment can only pause and resume its original VM.
"""

import asyncio
import logging
import posixpath
import re
import shlex
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect

from ptc_agent.config.core import DaytonaConfig
from ptc_agent.core.paths import SandboxLayout
from ptc_agent.core.sandbox.providers import _ssh_bootstrap
from ptc_agent.core.sandbox.providers._exec_sessions import ExecSessionRuntime
from ptc_agent.core.sandbox.runtime import ExecResult, RuntimeState, SandboxProvider

API = "https://api.daytona.com"
MAC_HOME = "/Users/lume"
MAC_WORKSPACE = MAC_HOME + "/workspace"
_wire_log = logging.getLogger(__name__ + ".upstream")
_wire_log.setLevel(logging.WARNING)


def _cloud_host(host: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9.-]+\.(?:daytona\.io|daytona\.com)", host))


class _FixedWebSocket(connect):
    def process_redirect(self, exc):
        return exc


class DaytonaMacProvider(SandboxProvider):
    label = "Daytona Mac"
    os_platforms = ("macos",)
    desktop_transports = ("vnc-ws",)
    supports_ssh = True
    requires_reservation = True
    mounts_livefs = False
    recreatable = False
    holds_always_on = False
    browser_use = False
    converges_env = True

    def __init__(self, config: DaytonaConfig, *, working_dir=None, platform_secrets=()):
        config.require_api_key()
        matches = [
            entry
            for entry in config.macos_bindings.values()
            if (entry.sandbox_id, entry.reservation_id, entry.computer_id, entry.region)
            == (
                config.macos_sandbox_id,
                config.macos_reservation_id,
                config.macos_computer_id,
                config.target,
            )
        ]
        if len(matches) != 1:
            raise ValueError("Mac does not have a unique operator assignment")
        if working_dir and working_dir != MAC_WORKSPACE:
            raise ValueError("Unexpected managed Mac workspace root")
        self.binding = matches[0]
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {config.api_key}"},
            timeout=15,
            follow_redirects=False,
        )

    @classmethod
    def trusted_host(cls, sandbox):
        return False

    async def get(self, sandbox_id):
        if sandbox_id != self.binding.sandbox_id:
            raise ValueError("Sandbox differs from its Mac assignment")
        runtime = MacRuntime(self.client, self.binding)
        await runtime.bound()
        return runtime

    async def create(self, *, env_vars=None, platform_secret_bindings=None, **kwargs):
        if platform_secret_bindings:
            raise ValueError("Managed Mac does not mount platform secrets")
        runtime = await self.get(self.binding.sandbox_id)
        await runtime.start()
        await runtime.replace_env(env_vars or {})
        return runtime

    async def close(self):
        await self.client.aclose()

    async def prepare_reconnect(self, runtime, *, tier=None):
        # The first attach may already have a provider_ref and a running VM.
        # The ordinary reconnect path skips start() for that case.
        if await runtime.get_state() == RuntimeState.RUNNING:
            await runtime.prepare_workspace()


class MacRuntime(ExecSessionRuntime):
    def __init__(self, client, binding):
        self.client = client
        self.binding = binding
        self.api = f"{API}/sandboxes/{quote(binding.sandbox_id, safe='')}"
        self._env = self._darwin_env({})

    @property
    def id(self):
        return self.binding.sandbox_id

    @property
    def working_dir(self):
        return MAC_WORKSPACE

    @property
    def image_prebuilt(self):
        # start() installs the same user-space Darwin runtime as an SSH Mac.
        return True

    async def login_home(self):
        return MAC_HOME

    async def bound(self):
        """Revalidate the remote identities, billing guard and local assignment."""
        now = datetime.now(UTC)
        if self.binding.expires_at <= now:
            raise RuntimeError("The Mac assignment has expired")
        details, lease = await asyncio.gather(
            self.client.get(self.api),
            self.client.get(
                f"{API}/reservations/{quote(self.binding.reservation_id, safe='')}"
            ),
        )
        vm = details.raise_for_status().json()
        lease = lease.raise_for_status().json()
        expiry = datetime.fromisoformat(lease.get("period_end") or "")
        labels = vm.get("labels") or {}
        if (
            vm.get("id") != self.id
            or vm.get("class") != "macos"
            or vm.get("persistent") is not True
            or vm.get("reservation_id") != self.binding.reservation_id
            or vm.get("region_id") != self.binding.region
            or labels.get("dsalpha-computer") != self.binding.computer_id
            or labels.get("dsalpha-reservation") != self.binding.reservation_id
            or lease.get("id") != self.binding.reservation_id
            or lease.get("region_id") != self.binding.region
            or lease.get("status") != "active"
            or lease.get("auto_renew") is not False
            or lease.get("renewal_pending") is not False
            or expiry.tzinfo is None
            or expiry <= now
        ):
            raise RuntimeError(
                "The Mac or its reservation differs from the assigned resource"
            )
        return vm, min(expiry, self.binding.expires_at)

    async def _endpoint(self):
        vm, _ = await self.bound()
        if vm.get("status") != "started":
            raise RuntimeError("Mac workspace is not running")
        parts = urlsplit(vm.get("toolbox_proxy_url") or "")
        if (
            parts.scheme != "https"
            or not _cloud_host(parts.hostname or "")
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or parts.port not in (None, 443)
        ):
            raise RuntimeError("Daytona returned an invalid Mac toolbox endpoint")
        path = parts.path.rstrip("/")
        sandbox_id = quote(self.id, safe="")
        if "{sandbox_id}" in path:
            path = path.replace("{sandbox_id}", sandbox_id)
        else:
            path += "/" + sandbox_id
        return parts.hostname, f"https://{parts.hostname}{path}"

    async def get_metadata(self):
        vm, expiry = await self.bound()
        return {
            "id": self.id,
            "working_dir": self.working_dir,
            "state": vm["status"],
            "region": vm["region_id"],
            "reservation_id": self.binding.reservation_id,
            "reservation_expires_at": expiry,
            "cpu": vm.get("cpu"),
            "memory": (vm.get("memory_mib") or 0) / 1024,
            "disk": (vm.get("disk_mib") or 0) / 1024,
        }

    async def get_state(self):
        vm, _ = await self.bound()
        return {
            "started": RuntimeState.RUNNING,
            "paused": RuntimeState.STOPPED,
            "starting": RuntimeState.STARTING,
            "pausing": RuntimeState.STOPPING,
        }.get(vm.get("status"), RuntimeState.ERROR)

    async def _transition(self, action, source, transitioning, destination, timeout):
        async with asyncio.timeout(timeout):
            vm, _ = await self.bound()
            if vm["status"] == destination:
                return
            if vm["status"] == source:
                response = await self.client.post(f"{self.api}/{action}")
                if response.status_code == 409:
                    # A concurrent worker may already have submitted it. Only
                    # join a transition whose direction the provider confirms.
                    vm, _ = await self.bound()
                    if vm["status"] not in (transitioning, destination):
                        response.raise_for_status()
                else:
                    response.raise_for_status()
            elif vm["status"] != transitioning:
                raise RuntimeError(
                    "Mac needs operator recovery on its original reservation"
                )
            while True:
                vm, _ = await self.bound()
                if vm["status"] == destination:
                    return
                if vm["status"] not in (source, transitioning):
                    raise RuntimeError("Mac lifecycle transition did not complete")
                await asyncio.sleep(1)

    async def start(self, timeout=120):
        await self._transition("resume", "paused", "starting", "started", timeout)
        await self.prepare_workspace()

    async def prepare_workspace(self):
        prep = await self._exec_at(
            'test "$(uname -s)" = Darwin && test "$HOME" = /Users/lume && mkdir -p -m 700 /Users/lume/workspace',
            MAC_HOME,
            15,
        )
        if prep.exit_code:
            raise RuntimeError("Could not initialize the managed Mac workspace")
        stamp = await self._exec_at(_ssh_bootstrap.stamp_check_script(), MAC_HOME, 15)
        if stamp.stdout.strip() != "current":
            install = await self._exec_at(
                _ssh_bootstrap.bootstrap_script(lock_wait_s=480), MAC_HOME, 600
            )
            if install.exit_code:
                raise RuntimeError("Could not install the Darwin workspace runtime")

    async def stop(self, timeout=60, *, force=False):
        await self._transition("pause", "started", "pausing", "paused", timeout)

    async def delete(self):
        # This sandbox was allocated before the application computer. Leave its
        # disk to its operator; releasing the computer pauses its running VM.
        await self.stop()

    def _darwin_env(self, env):
        paths = _ssh_bootstrap.paths(MAC_HOME)
        return {
            **env,
            "GINLIX_TOKEN_FILE": SandboxLayout(self.working_dir).mcp_tokens,
            "PLAYWRIGHT_BROWSERS_PATH": paths.browsers,
            "NODE_PATH": "/opt/homebrew/lib/node_modules",
            "VIRTUAL_ENV": paths.venv,
        }

    async def replace_env(self, env):
        effective = self._darwin_env(env)
        changed = self._env != effective
        self._env = effective
        return changed

    async def _exec_at(self, command, cwd, timeout, env=None):
        _, base = await self._endpoint()
        kwargs = {
            "kind": "exec",
            "shellCommand": command,
            "shell": "/bin/bash",
            "login": True,
            "cwd": cwd,
            "env": {**self._env, **(env or {})},
            "stdin": "closed",
            "timeoutMs": timeout * 1000,
        }
        async with asyncio.timeout(timeout + 12):
            result = (
                (
                    await self.client.post(
                        base + "/processes",
                        json=kwargs,
                        params={"waitMs": timeout * 1000, "logs": "text"},
                        timeout=timeout + 5,
                    )
                )
                .raise_for_status()
                .json()
            )
            proc = base + "/processes/" + quote(result["id"], safe="")
            if result.get("state") != "terminal":
                finish = (
                    (
                        await self.client.get(
                            proc + "/wait",
                            params={"timeoutMs": timeout * 1000},
                            timeout=timeout + 5,
                        )
                    )
                    .raise_for_status()
                    .json()
                )
            else:
                finish = result
            page = result.get("logs") if result.get("state") == "terminal" else None
            if not page or not page.get("eof"):
                page = (
                    (await self.client.get(proc + "/logs", params={"encoding": "text"}))
                    .raise_for_status()
                    .json()
                )
            output = []
            while True:
                output.extend(
                    frame["data"]
                    for frame in page["frames"]
                    if frame["channel"] in ("stdout", "stderr", "pty")
                )
                if page.get("eof") or not page.get("nextCursor"):
                    break
                page = (
                    (
                        await self.client.get(
                            proc + "/logs",
                            params={
                                "encoding": "text",
                                "cursor": page["nextCursor"],
                            },
                        )
                    )
                    .raise_for_status()
                    .json()
                )
            code = finish.get("exitCode")
            return ExecResult(
                "".join(output), "", code if isinstance(code, int) else -1
            )

    async def exec(self, command, timeout=60, *, env=None):
        paths = _ssh_bootstrap.paths(MAC_HOME)
        prefix = f"export PATH={paths.venv_bin}:{paths.bin}:/opt/homebrew/bin:$PATH; "
        return await self._exec_at(prefix + command, self.working_dir, timeout, env)

    async def upload_file(self, content, dest_path):
        _, base = await self._endpoint()
        (
            await self.client.post(
                base + "/files/upload",
                params={"path": dest_path, "atomic": "true"},
                files={"file": (posixpath.basename(dest_path), content)},
            )
        ).raise_for_status()

    async def upload_files(self, files):
        for source, dest in files:
            content = (
                await asyncio.to_thread(Path(source).read_bytes)
                if isinstance(source, str)
                else source
            )
            await self.upload_file(content, dest)

    async def download_file(self, path):
        _, base = await self._endpoint()
        return (
            (await self.client.get(base + "/files/download", params={"path": path}))
            .raise_for_status()
            .content
        )

    async def download_file_stream(self, path):
        _, base = await self._endpoint()
        async with self.client.stream(
            "GET", base + "/files/download", params={"path": path}
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(65536):
                yield chunk

    async def list_files(self, directory):
        _, base = await self._endpoint()
        params = {"path": directory}
        entries = []
        while True:
            page = (
                (await self.client.get(base + "/files", params=params))
                .raise_for_status()
                .json()
            )
            for item in page if isinstance(page, list) else page["items"]:
                entries.append(
                    {
                        "name": item["name"],
                        "is_dir": item["isDir"],
                        "size": item["size"],
                        "permissions": item["mode"][1:],
                        "owner": item["owner"],
                        "group": item["group"],
                        "mod_time": item.get("modifiedAt") or item["modTime"],
                    }
                )
            if isinstance(page, list) or not page.get("nextCursor"):
                return entries
            params["cursor"] = page["nextCursor"]

    async def start_desktop(self):
        await self._endpoint()

    async def desktop_heartbeat(self):
        await self._endpoint()

    @asynccontextmanager
    async def desktop_stream(self):
        host, _ = await self._endpoint()
        async with _FixedWebSocket(
            f"wss://{host}/vnc/{quote(self.id, safe='')}",
            additional_headers={"Authorization": self.client.headers["Authorization"]},
            subprotocols=["binary"],
            open_timeout=5,
            logger=_wire_log,
            close_timeout=1,
            compression=None,
            proxy=None,
            max_size=32 * 1024 * 1024,
        ) as stream:
            yield stream

    async def desktop_screenshot(self):
        # Transfer pixels over the binary Files API. The process log has a
        # bounded history, and should not retain a user's image.
        path = f"/private/tmp/dsalpha-desktop-{uuid4().hex}.jpg"
        try:
            result = await self._exec_at(
                f"umask 077; /usr/sbin/screencapture -x -t jpg {path}", MAC_HOME, 8
            )
            if result.exit_code:
                raise RuntimeError("The Mac did not provide a desktop screenshot")
            image = await self.download_file(path)
        finally:
            await self._exec_at(f"/bin/rm -f -- {path}", MAC_HOME, 5)
        if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
            raise RuntimeError("Incomplete Mac desktop screenshot")
        return image

    async def ssh_command(self, minutes: int):
        vm, expiry = await self.bound()
        host = vm.get("ssh_gateway_host") or ""
        port = vm.get("ssh_gateway_port")
        if (
            vm.get("status") != "started"
            or not _cloud_host(host)
            or not isinstance(port, int)
            or not 0 < port < 65536
            or minutes < 1
            or minutes * 60 > (expiry - datetime.now(UTC)).total_seconds()
        ):
            raise RuntimeError("No SSH access within the assigned reservation")
        result = (
            (
                await self.client.post(
                    self.api + "/access-token",
                    json={
                        "operations": ["ssh"],
                        "ports": [],
                        "ttl_seconds": minutes * 60,
                    },
                )
            )
            .raise_for_status()
            .json()
        )
        if result.get("operations") != ["ssh"] or result.get("ports") != []:
            raise RuntimeError("Daytona returned an unexpected SSH token scope")
        return shlex.join(
            [
                "ssh",
                "-p",
                str(port),
                "-l",
                self.id + "#" + result["access_token"],
                "--",
                host,
            ]
        )
