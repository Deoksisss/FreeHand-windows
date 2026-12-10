"""User-operated PTYs. They do not send commands or output to the agent."""
from __future__ import annotations

import codecs
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any


def _is_windows() -> bool:
    return os.name == "nt"


class Terminal:
    def __init__(self, cwd: Path, owner: str) -> None:
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.lock = threading.Lock()
        self.output, self.offset = "", 0
        self.started = time.time()
        self.fd: int | None = None
        if not _is_windows() and os.name == "posix":
            import fcntl
            import termios
            self.fd, slave = os.openpty()
            try:
                os.set_blocking(self.fd, False)
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
                shell = os.environ.get("SHELL") or "/bin/bash"
                env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
                command = ([sys.executable, "__terminal__", shell] if getattr(sys, "frozen", False)
                           else [sys.executable, "-m", "freehand.terminal_child", shell])
                self.process = subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                                start_new_session=True, env=env)
            except BaseException:
                os.close(self.fd)
                raise
            finally:
                os.close(slave)
        else:
            from freehand.runtime.agent import _find_shell
            shell, _ = _find_shell()
            args = [shell, "-i"] if Path(shell).stem.lower() == "bash" else [shell]
            env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
            flags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            self.process = subprocess.Popen(
                args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=flags, env=env,
            )
        threading.Thread(target=self._read, daemon=True, name="freehand-terminal").start()

    def _read(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            if self.fd is not None:
                while True:
                    select.select([self.fd], [], [])
                    try:
                        data = os.read(self.fd, 16384)
                    except BlockingIOError:
                        continue
                    if not data:
                        break
                    with self.lock:
                        self.output += decoder.decode(data)
                        cut = max(0, len(self.output) - 1_000_000)
                        self.output = self.output[cut:]
                        self.offset += cut
            else:
                assert self.process.stdout is not None
                while True:
                    data = self.process.stdout.read1(16384)
                    if not data:
                        break
                    with self.lock:
                        self.output += decoder.decode(data)
                        cut = max(0, len(self.output) - 1_000_000)
                        self.output = self.output[cut:]
                        self.offset += cut
        except OSError:
            pass
        finally:
            self.process.wait()
            if self.fd is not None:
                os.close(self.fd)

    def read(self, after: int = 0) -> dict[str, Any]:
        with self.lock:
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started, "name": self.name,
                    "output": self.output[max(0, after - self.offset):], "reset": after < self.offset,
                    "cursor": self.offset + len(self.output), "exit": self.process.poll()}

    def write(self, text: str) -> None:
        if self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        data = text.encode()
        if len(data) > 65536:
            raise ValueError("Terminal input is limited to 64 KB.")
        if self.fd is None:
            assert self.process.stdin is not None
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except OSError:
                raise ValueError("This terminal has closed.") from None
            return
        deadline = time.monotonic() + 2
        while data:
            if time.monotonic() >= deadline:
                raise ValueError("Terminal input is blocked; only part of the paste may have been accepted.")
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                select.select([], [self.fd], [], 0.1)
            except OSError:
                raise ValueError("This terminal has closed.") from None

    def resize(self, rows: int, cols: int) -> None:
        if self.fd is None:
            return
        import fcntl
        import termios
        if self.process.poll() is None:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(2, min(rows, 200)), max(10, min(cols, 500)), 0, 0))
            os.killpg(self.process.pid, signal.SIGWINCH)

    def close(self) -> None:
        if self.process.poll() is not None:
            return
        if self.fd is None:
            from freehand.runtime.agent import _kill_process_tree
            _kill_process_tree(self.process)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return
        try:
            os.killpg(self.process.pid, signal.SIGHUP)
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=2)
        except ProcessLookupError:
            pass
