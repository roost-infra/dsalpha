"""Run the agent inside an operator-provisioned WSL2 distro on a Windows snapshot."""

import base64
import re
import shlex
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from uuid import uuid4

from daytona import CreateSandboxFromSnapshotParams

from ptc_agent.core.sandbox.providers.daytona import DaytonaProvider
from ptc_agent.core.sandbox.providers.daytona_runtime import DaytonaRuntime

# No dynamic text is interpreted by the outer Windows command shell. The WSL
# child inherits stdin, stdout and stderr, including session stream traffic.
_LAUNCH = "import base64,os,sys;os.execl('/bin/bash','bash','-c',base64.b64decode(sys.argv[1]))"
_WSL_CHECK = "test -c /dev/fuse && grep -iq microsoft /proc/sys/kernel/osrelease && grep -iq wsl2 /proc/sys/kernel/osrelease"
_WSL_LABEL = "dsalpha-wsl-distro"


def _distro(name: str) -> str:
    if not name or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", name):
        raise ValueError("Invalid operator-assigned WSL distribution")
    return name


def _wsl_env(names) -> str:
    selected = sorted(set(names))
    if any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key.upper() == "WSLENV"
        for key in selected
    ):
        raise ValueError("Invalid WSL environment variable name")
    return ":".join(f"{name}/u" for name in selected)


class DaytonaWindowsRuntime(DaytonaRuntime):
    def __init__(self, sdk_sandbox, *, distro: str, **kwargs):
        super().__init__(sdk_sandbox, **kwargs)
        self._distro = _distro(distro)
        daemon_env = sdk_sandbox.env or {}
        self._forwarded = {
            item.split("/")[0]
            for item in daemon_env.get("WSLENV", "").split(":")
            if item
        }

    def _command(self, command: str, cwd: str, *, root: bool = False) -> str:
        script = f"cd -- {shlex.quote(cwd)} || exit 1\n{command}"
        payload = base64.b64encode(script.encode()).decode("ascii")
        user = " --user root" if root else ""
        return f'wsl.exe --distribution {self._distro}{user} --cd / --exec python3 -c "{_LAUNCH}" {payload}'

    def _file_path(self, path: str) -> str:
        # Components must be unambiguous to both POSIX and the Windows UNC parser.
        if (
            not path.startswith("/")
            or path.startswith("//")
            or ".." in path.split("/")
            or any(c in path for c in '\\:\x00<>|"?*')
            or any(ord(c) < 32 for c in path)
            or any(part.endswith((" ", ".")) for part in path.split("/") if part != ".")
        ):
            raise ValueError("Expected an absolute WSL filesystem path")
        return (
            "\\\\wsl.localhost\\"
            + self._distro
            + str(PurePosixPath(path)).replace("/", "\\")
        )

    async def exec(
        self, command: str, timeout: int = 60, *, env: dict[str, str] | None = None
    ):
        return await self._exec(command, timeout, env, root=False)

    async def exec_as_root(
        self, command: str, timeout: int = 60, env: dict[str, str] | None = None
    ):
        return await self._exec(command, timeout, env, root=True)

    async def _exec(self, command: str, timeout: int, env, *, root: bool):
        environment = None
        if env:
            environment = {**env, "WSLENV": _wsl_env(self._forwarded | env.keys())}
        async with self._prepare(command, root=root) as outer:
            return await super().exec(outer, timeout, env=environment)

    @asynccontextmanager
    async def _prepare(self, command: str, *, root: bool = False):
        outer = self._command(command, self.working_dir, root=root)
        if len(outer) <= 7000:  # cmd.exe accepts at most 8191 characters
            yield outer
            return

        directory = f"/tmp/.dsalpha-command-{uuid4().hex}"
        path = directory + "/command"

        async def control(script: str):
            result = await super(DaytonaWindowsRuntime, self).exec(
                self._command(script, "/", root=root)
            )
            if result.exit_code != 0:
                raise RuntimeError("Could not stage the WSL command")

        await control(f"mkdir -m 700 -- {directory}")
        cleanup = f"rm -f -- {path} && rmdir -- {directory}"
        try:
            content = command.encode()
            if root:
                # UNC runs as the distro's default user. Stage privileged work
                # directly under the root-owned private directory instead.
                for offset in range(0, len(content), 2800):
                    chunk = base64.b64encode(content[offset : offset + 2800]).decode(
                        "ascii"
                    )
                    await control(f"printf %s {chunk} | base64 -d >> {path}")
            else:
                await self.upload_file(content, path)
            # The descriptor survives unlink and leaves stdin available for
            # streamed programs. An accepted async session may start later.
            launch = f"exec 3< {path} && {cleanup} && cd -- {shlex.quote(self.working_dir)} && exec bash -c 'source /dev/fd/3'"
            yield self._command(launch, "/", root=root)
        except BaseException:
            await control(
                f"rm -f -- {path}; test ! -d {directory} || rmdir -- {directory}"
            )
            raise

    async def update_env(
        self, env: dict[str, str], *, unset: Sequence[str] = ()
    ) -> None:
        _wsl_env(unset)
        forwarded = self._forwarded.difference(unset).union(env)
        await super().update_env({**env, "WSLENV": _wsl_env(forwarded)}, unset=unset)
        self._forwarded = forwarded

    async def update_secrets(self, secrets: dict[str, str]) -> None:
        forwarded = self._forwarded.union(secrets)
        names = _wsl_env(forwarded)
        await super().update_secrets(secrets)
        await super().update_env({"WSLENV": names})
        self._forwarded = forwarded

    async def session_execute(self, session_id: str, command: str) -> str:
        async with self._prepare(command) as outer:
            return await super().session_execute(session_id, outer)

    def stream_command(self, command: str):
        return self._prepare(command)

    async def stream_signal(self, command: str):
        return await self._sandbox.process.exec(self._command(command, "/"), timeout=10)

    async def upload_file(self, content: bytes, dest_path: str):
        await super().upload_file(content, self._file_path(dest_path))

    async def upload_files(self, files):
        await super().upload_files(
            [(source, self._file_path(dest)) for source, dest in files]
        )

    async def download_file(self, path: str) -> bytes:
        return await super().download_file(self._file_path(path))

    def download_file_stream(self, path: str) -> AsyncIterator[bytes]:
        return super().download_file_stream(self._file_path(path))

    async def list_files(self, directory: str):
        return await super().list_files(self._file_path(directory))


class DaytonaWindowsProvider(DaytonaProvider):
    label = "Daytona Windows"
    os_platforms = ("windows",)
    desktop_transports = ("screenshot",)

    def _runtime(self, sandbox, *, expected_id: str):
        distro = _distro(self._config.windows_wsl_distro)
        snapshot = self._config.windows_wsl_snapshot
        if (
            not snapshot
            or sandbox.id != expected_id
            or sandbox.snapshot != snapshot
            or (sandbox.labels or {}).get(_WSL_LABEL) != distro
        ):
            raise ValueError(
                "Windows sandbox differs from its configured snapshot or distribution"
            )
        return DaytonaWindowsRuntime(
            sandbox,
            distro=distro,
            snapshot_name=snapshot,
            default_working_dir=self._working_dir,
        )

    async def create(
        self,
        *,
        env_vars=None,
        platform_secret_bindings=None,
        mcp_packages=None,
        tier=None,
        auto_stop_minutes=None,
        **kwargs,
    ):
        distro = _distro(self._config.windows_wsl_distro)
        snapshot = self._config.windows_wsl_snapshot
        if not snapshot or tier not in (None, "standard"):
            raise ValueError(
                "Windows requires an operator-provided fixed-size snapshot"
            )
        env = env_vars or {}
        secrets = platform_secret_bindings or {}
        params = CreateSandboxFromSnapshotParams(
            snapshot=snapshot,
            labels={_WSL_LABEL: distro},
            env_vars={**env, "WSLENV": _wsl_env(env.keys() | secrets.keys())},
            secrets=secrets or None,
            auto_stop_interval=self._config.auto_stop_interval // 60
            if auto_stop_minutes is None
            else auto_stop_minutes,
            auto_archive_interval=self._config.auto_archive_interval // 60,
            auto_delete_interval=self._config.auto_delete_interval // 60,
        )
        sandbox = await self._client.create(params)
        try:
            runtime = self._runtime(sandbox, expected_id=sandbox.id)
            check = await runtime.exec(_WSL_CHECK, timeout=30)
            if check.exit_code != 0:
                raise RuntimeError(
                    "Windows snapshot does not provide its configured WSL2 workspace and FUSE"
                )
            return runtime
        except BaseException:
            # Only this newly created VM is ours to roll back.
            await sandbox.delete()
            raise

    async def get(self, sandbox_id: str):
        return self._runtime(await self._client.get(sandbox_id), expected_id=sandbox_id)
