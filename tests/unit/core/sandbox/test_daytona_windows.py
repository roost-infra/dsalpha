"""Windows SDK boundary: named snapshot, WSL commands and POSIX file semantics."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ptc_agent.core.sandbox.providers.daytona_windows import (
    DaytonaWindowsProvider,
    DaytonaWindowsRuntime,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def sdk():
    return SimpleNamespace(
        id="vm",
        snapshot="windows-wsl2",
        labels={"dsalpha-wsl-distro": "Ubuntu-22.04"},
        env={"WSLENV": "PERSIST/u"},
        delete=AsyncMock(),
        update_env=AsyncMock(),
        update_secrets=AsyncMock(),
        fs=AsyncMock(),
        process=SimpleNamespace(
            exec=AsyncMock(return_value=SimpleNamespace(result="ok", exit_code=0)),
            execute_session_command=AsyncMock(
                return_value=SimpleNamespace(cmd_id="cmd")
            ),
        ),
    )


@pytest.fixture
def provider(sdk):
    provider = object.__new__(DaytonaWindowsProvider)
    provider._config = SimpleNamespace(
        windows_wsl_snapshot="windows-wsl2",
        windows_wsl_distro="Ubuntu-22.04",
        auto_stop_interval=1800,
        auto_archive_interval=3600,
        auto_delete_interval=7200,
    )
    provider._working_dir = "/home/workspace"
    provider._client = SimpleNamespace(
        get=AsyncMock(return_value=sdk), create=AsyncMock(return_value=sdk)
    )
    return provider


def script(command: str) -> str:
    return base64.b64decode(command.rsplit(" ", 1)[1]).decode()


async def test_create_and_reconnect(provider, sdk):
    created = await provider.create(
        env_vars={"PERSIST": "one"},
        platform_secret_bindings={"SDK_KEY": "secret-id"},
        auto_stop_minutes=7,
    )
    params = provider._client.create.await_args.args[0]
    assert params.snapshot == "windows-wsl2"
    assert params.env_vars["WSLENV"] == "PERSIST/u:SDK_KEY/u"
    assert params.secrets == {"SDK_KEY": "secret-id"}
    assert params.auto_stop_interval == 7
    assert "test -c /dev/fuse" in script(sdk.process.exec.await_args.args[0])
    connected = await provider.get("vm")
    assert isinstance(created, DaytonaWindowsRuntime) and isinstance(
        connected, DaytonaWindowsRuntime
    )
    assert await connected.fetch_working_dir() == "/home/workspace"
    assert provider.desktop_transports == ("screenshot",)


@pytest.mark.parametrize(
    "field,replacement", [("snapshot", "linux"), ("labels", {}), ("id", "unrelated")]
)
async def test_get_refuses_identity_drift_without_changing_machine(
    provider, sdk, field, replacement
):
    setattr(sdk, field, replacement)
    with pytest.raises(ValueError, match="differs"):
        await provider.get("vm")
    sdk.delete.assert_not_awaited()
    sdk.process.exec.assert_not_awaited()


async def test_failed_new_vm_check_rolls_back_only_new_machine(provider, sdk):
    sdk.process.exec.return_value.exit_code = 2
    with pytest.raises(RuntimeError, match="WSL2"):
        await provider.create()
    sdk.delete.assert_awaited_once_with()


async def test_invalid_config_never_creates_linux(provider):
    provider._config.windows_wsl_snapshot = ""
    with pytest.raises(ValueError):
        await provider.create()
    provider._config.windows_wsl_snapshot = "configured"
    with pytest.raises(ValueError):
        await provider.create(tier="large")
    provider._config.windows_wsl_distro = "bad distro/"
    with pytest.raises(ValueError):
        await provider.create()
    provider._client.create.assert_not_awaited()


async def test_commands_preserve_cwd_shell_input_and_private_env(provider, sdk):
    runtime = await provider.get("vm")
    command = """printf '%s' "中文 & $(pwd)"
echo hello"""
    await runtime.exec(command, timeout=75, env={"SHORT_LIVED": "private-value"})
    outer = sdk.process.exec.await_args.args[0]
    assert outer.startswith("wsl.exe --distribution Ubuntu-22.04 --cd / ")
    assert script(outer) == "cd -- /home/workspace || exit 1\n" + command
    assert "private-value" not in outer
    assert sdk.process.exec.await_args.kwargs == {
        "env": {"SHORT_LIVED": "private-value", "WSLENV": "PERSIST/u:SHORT_LIVED/u"},
        "timeout": 75,
    }
    await runtime.exec_as_root("id -u")
    assert "--user root" in sdk.process.exec.await_args.args[0]
    assert await runtime.session_execute("sid", command) == "cmd"
    session_command = sdk.process.execute_session_command.await_args.args[1].command
    async with runtime.stream_command(command) as stream:
        assert stream == session_command == outer
    await runtime.stream_signal("kill -TERM 123")
    assert (
        script(sdk.process.exec.await_args.args[0])
        == "cd -- / || exit 1\nkill -TERM 123"
    )


async def test_env_updates_preserve_forwarded_names(provider, sdk):
    runtime = await provider.get("vm")
    await runtime.update_env({"NEW": "value"}, unset=("PERSIST",))
    sdk.update_env.assert_awaited_with(
        {"NEW": "value", "WSLENV": "NEW/u"}, unset=["PERSIST"]
    )
    await runtime.update_secrets({"SECRET": "bound"})
    sdk.update_secrets.assert_awaited_once_with({"SECRET": "bound"})
    sdk.update_env.assert_awaited_with({"WSLENV": "NEW/u:SECRET/u"}, unset=[])


async def test_sdk_files_share_configured_distro(provider, sdk):
    rt = await provider.get("vm")
    path = "/home/workspace/文 件.txt"
    unc = r"\\wsl.localhost\Ubuntu-22.04\home\workspace\文 件.txt"
    await rt.upload_file(b"insert", path)
    assert sdk.fs.upload_file.await_args.args == (b"insert", unc)
    await rt.upload_files([(b"batch", path)])
    assert sdk.fs.upload_files.await_args.args[0][0].destination == unc
    await rt.download_file(path)
    assert sdk.fs.download_file.await_args.args[0] == unc

    async def chunks():
        yield b"data"

    sdk.fs.download_file_stream.return_value = chunks()
    assert [chunk async for chunk in rt.download_file_stream(path)] == [b"data"]
    assert sdk.fs.download_file_stream.await_args.args[0] == unc
    await rt.list_files("/home/workspace")
    assert sdk.fs.list_files.await_args.args == (unc.rsplit("\\", 1)[0],)


@pytest.mark.parametrize(
    "path", ["../x", "/tmp/../x", "//other/share", r"/tmp\bad", "/file:ads", "/tmp/x."]
)
async def test_file_paths_cannot_address_a_different_windows_host(provider, sdk, path):
    with pytest.raises(ValueError):
        await (await provider.get("vm")).download_file(path)
    sdk.fs.download_file.assert_not_awaited()


@pytest.mark.parametrize("mode", ["exec", "root", "session", "stream"])
async def test_long_utf8_script_reaches_bash_with_stdin(provider, sdk, tmp_path, mode):
    import asyncio
    from pathlib import Path

    provider._working_dir = str(tmp_path)
    runtime = await provider.get("vm")
    payload = "# " + "中" * 11000 + "\nread -r line && printf '%s' \"$line\" > result"
    staged = []

    async def run(command, **kwargs):
        assert len(command) <= 7000
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            script(command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await proc.communicate(b"typed\n")
        return SimpleNamespace(result=output.decode(), exit_code=proc.returncode)

    async def upload(content, dest, **kwargs):
        name = Path("/" + dest.split("Ubuntu-22.04\\", 1)[1].replace("\\", "/"))
        assert name.parent.stat().st_mode & 0o777 == 0o700
        name.write_bytes(content)
        staged.append(name)

    async def session(sid, request):
        result = await run(request.command)
        assert result.exit_code == 0, result.result
        return SimpleNamespace(cmd_id="cmd")

    sdk.process.exec.side_effect = run
    sdk.fs.upload_file.side_effect = upload
    sdk.process.execute_session_command.side_effect = session
    if mode == "session":
        await runtime.session_execute("sid", payload)
    elif mode == "stream":
        async with runtime.stream_command(payload) as wrapped:
            assert (await run(wrapped)).exit_code == 0
    elif mode == "root":
        assert (await runtime.exec_as_root(payload)).exit_code == 0
        assert all(
            "--user root" in call.args[0] for call in sdk.process.exec.await_args_list
        )
    else:
        assert (await runtime.exec(payload)).exit_code == 0
    assert (tmp_path / "result").read_text() == "typed"
    assert all(not path.parent.exists() for path in staged)
