"""The agent's terminal: a ConPTY on Windows (pywinpty, as IntelliJ's terminal uses pty4j),
a pty elsewhere. Both give text in and out, a size, and the process's life."""

from __future__ import annotations

import codecs
import os
import shutil
import signal
import sys


def resolve(argv: list[str], env: dict[str, str]) -> list[str]:
    """The program found on the session's PATH, with Windows' extensions (`claude.cmd`)."""
    found = shutil.which(argv[0], path=env.get("PATH") or env.get("Path"))
    return [found or argv[0], *argv[1:]]


class WinPty:
    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
        from winpty import PtyProcess  # Windows only

        self.proc = PtyProcess.spawn(resolve(argv, env), cwd=cwd, env=env, dimensions=(rows, cols))
        self.pid = self.proc.pid

    def read(self) -> str:
        """Blocks until output; "" when the terminal is closed."""
        try:
            return self.proc.read(65536)
        except EOFError:
            return ""

    def write(self, text: str) -> None:
        if self.proc.isalive():
            self.proc.write(text)

    def resize(self, cols: int, rows: int) -> None:
        self.proc.setwinsize(rows, cols)

    def alive(self) -> bool:
        return self.proc.isalive()

    def kill(self) -> None:
        try:
            self.proc.terminate(force=True)
        except Exception:  # noqa: BLE001, S110 - already gone
            pass


class PosixPty:
    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
        import pty

        argv = resolve(argv, env)
        pid, fd = pty.fork()
        if pid == 0:  # the child: the agent
            try:
                os.chdir(cwd)
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._status: int | None = None
        self.resize(cols, rows)

    def read(self) -> str:
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError:  # EIO: the child closed the terminal
                return ""
            if not data:
                return ""
            text = self._decoder.decode(data)
            if text:
                return text

    def write(self, text: str) -> None:
        data = text.encode("utf-8")
        while data:
            try:
                n = os.write(self.fd, data)
            except OSError:
                return
            data = data[n:]

    def resize(self, cols: int, rows: int) -> None:
        import fcntl
        import struct
        import termios

        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def alive(self) -> bool:
        if self._status is not None:
            return False
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self._status = 0
            return False
        if pid == 0:
            return True
        self._status = status
        return False

    def kill(self) -> None:
        for sig in (signal.SIGHUP, signal.SIGKILL):
            if not self.alive():
                return
            try:
                os.killpg(self.pid, sig)
            except OSError:
                pass


Pty = WinPty if sys.platform == "win32" else PosixPty
