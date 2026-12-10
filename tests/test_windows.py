"""Offline tests for native Windows support across runtime, CLI, ACP, terminals, and packaging."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freehand import acp, cli, control, session, terminals, workbench
from freehand.runtime import agent, auth, shellenv

ROOT = Path(__file__).resolve().parents[1]


def test_windows_core_env_vars_preserved():
    env = {
        "PATH": r"C:\Windows\System32",
        "SYSTEMROOT": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "USERPROFILE": r"C:\Users\dev",
        "APPDATA": r"C:\Users\dev\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\dev\AppData\Local",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "SECRET_TOKEN": "should-not-pass",
    }
    filtered = shellenv.filter_env(env, {"inherit": "core"})
    for key in ("PATH", "SYSTEMROOT", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PATHEXT"):
        assert filtered[key] == env[key]
    assert "SECRET_TOKEN" not in filtered


def test_find_shell_windows_prefers_git_bash_over_wsl_and_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(agent, "_is_windows", lambda: True)
    git_bash = tmp_path / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.write_text("", encoding="utf-8")

    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "x86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(agent.shutil, "which", lambda name: r"C:\Windows\System32\bash.exe" if name == "bash" else None)

    shell, args = agent._find_shell()
    assert shell == str(git_bash)
    assert args == ["-lc"]

    # Without Git Bash, fall back to pwsh, then cmd.exe.
    git_bash.unlink()
    monkeypatch.setattr(agent.shutil, "which", lambda name: r"C:\Program Files\PowerShell\7\pwsh.exe" if name == "pwsh" else None)
    shell, args = agent._find_shell()
    assert shell.endswith("pwsh.exe")
    assert args == ["-NoProfile", "-Command"]

    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    shell, args = agent._find_shell()
    assert shell == r"C:\Windows\System32\cmd.exe"
    assert args == ["/c"]


def test_kill_process_tree_windows_uses_taskkill(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(agent, "_is_windows", lambda: True)
    monkeypatch.setattr(
        agent.subprocess,
        "run",
        lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0),
    )
    agent._kill_process_tree(SimpleNamespace(pid=4321))
    assert calls == [["taskkill", "/F", "/T", "/PID", "4321"]]


def test_msvcrt_locking_fallbacks(monkeypatch, tmp_path):
    calls: list[tuple[int, int]] = []

    class FakeMsvcrt:
        LK_LOCK = 1
        LK_NBLCK = 2
        LK_UNLCK = 3

        @staticmethod
        def locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append((mode, nbytes))

    # auth.Store._locked
    monkeypatch.setattr(auth, "fcntl", None)
    monkeypatch.setattr(auth, "msvcrt", FakeMsvcrt)
    store = auth.Store(tmp_path / "auth.json")
    with store._locked():
        store.save({"active": None, "accounts": {}})
    assert (FakeMsvcrt.LK_LOCK, 1) in calls
    assert (FakeMsvcrt.LK_UNLCK, 1) in calls

    # session._settings_lock and session.trash
    calls.clear()
    monkeypatch.setattr(session, "fcntl", None)
    monkeypatch.setattr(session, "msvcrt", FakeMsvcrt)
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    with session._settings_lock():
        pass
    assert (FakeMsvcrt.LK_LOCK, 1) in calls

    sdir = tmp_path / "sess1"
    sdir.mkdir()
    trashed = session.trash(sdir)
    assert trashed.exists()
    assert not sdir.exists()

    # workbench.locked and control.locked_elsewhere
    sdir2 = tmp_path / "sess2"
    (sdir2 / ".state").mkdir(parents=True)
    (sdir2 / ".state" / "session.lock").write_text("0", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    assert workbench.locked(sdir2) is False

    fake_agent = SimpleNamespace(state_dir=sdir2 / ".state")
    ctrl = control.Controller.__new__(control.Controller)
    ctrl.agent = fake_agent
    ctrl.busy = False
    monkeypatch.setattr(control, "fcntl", None)
    assert ctrl.locked_elsewhere() is False


def test_cli_does_not_block_win32(monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "platform", "win32")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    assert "freehand" in capsys.readouterr().out.lower()


def test_acp_stdio_windows_avoids_select_and_set_blocking(monkeypatch):
    monkeypatch.setattr(acp, "_is_windows", lambda: True)
    monkeypatch.setattr(acp.os, "set_blocking", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("set_blocking")))
    monkeypatch.setattr(acp.select, "select", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("select")))

    written = bytearray()
    monkeypatch.setattr(acp.sys, "stdout", SimpleNamespace(fileno=lambda: 99))
    monkeypatch.setattr(acp.os, "write", lambda fd, data: written.extend(data) or len(data))

    wire = acp.Stdio()
    wire.send({"jsonrpc": "2.0", "id": 1, "result": "ok"})
    wire.done.set()
    wire.write()
    assert json.loads(written.decode().strip())["result"] == "ok"


def test_windows_terminal_pipe_fallback(monkeypatch, tmp_path):
    import threading
    monkeypatch.setattr(terminals, "_is_windows", lambda: True)
    killed: list[int] = []
    done = threading.Event()

    class FakeStdout:
        def __init__(self) -> None:
            self._sent = False

        def read1(self, n: int) -> bytes:
            if not self._sent:
                self._sent = True
                return b"hello\r\n"
            done.wait(2)
            return b""

    class FakeProc:
        pid = 9876
        stdin = io.BytesIO()
        stdout = FakeStdout()

        def __init__(self) -> None:
            self.rc: int | None = None

        def poll(self):
            return self.rc

        def wait(self, timeout=None):
            self.rc = 0
            return 0

    proc = FakeProc()

    monkeypatch.setattr(terminals.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(agent, "_find_shell", lambda: ("cmd.exe", ["/c"]))
    monkeypatch.setattr(agent, "_kill_process_tree", lambda p: (killed.append(p.pid), done.set()))

    term = terminals.Terminal(tmp_path, "owner1")
    term.write("echo hi\r\n")
    assert b"echo hi\r\n" in proc.stdin.getvalue()
    term.resize(40, 120)
    term.close()
    assert killed == [9876]


def test_windows_packaging_files_exist():
    ps1 = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "freehand-ai" in ps1
    assert "uv tool install" in ps1
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "Operating System :: Microsoft :: Windows" in pyproject
    assert (ROOT / "desktop" / "scripts" / "bundle-cli.js").is_file()
