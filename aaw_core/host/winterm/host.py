"""One session's host: owns the agent's terminal, keeps its screen, answers aaw-term.

It runs detached from whoever started it, so the agent lives on when the engine restarts,
as it does in a tmux session. (A console process on Windows dies with the process that
owns its console: the probe of 2026-12-07 showed it, hence a host per session.)

When the agent exits, the host does what the start script's tail does under tmux: it
writes the ended line and "Press Enter to close" under the agent's last screen, and goes
away on Enter. The engine's detect.py reads the end the same way on both.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from multiprocessing import AuthenticationError
from multiprocessing.connection import Connection, Listener
from pathlib import Path

import pyte

from aaw_core.host.detect import SESSION_ENDED_SENTINEL
from aaw_core.host.winterm import registry
from aaw_core.host.winterm.ptys import Pty
from aaw_core.host.winterm.screen import Screen, swallow


class Host:
    def __init__(self, spec: dict):
        self.name: str = spec["name"]
        self.cwd: str = spec["cwd"]
        self.env: dict[str, str] = spec["env"]
        self.session_env: dict[str, str] = spec.get("session_env", {})
        self.cols, self.rows = int(spec["cols"]), int(spec["rows"])
        self.size_set = (self.cols, self.rows)  # the size resize-window -A returns to
        self.created = int(time.time())
        self.lock = threading.Lock()
        self.screen = Screen(self.cols, self.rows)
        self.stream = pyte.Stream(self.screen)
        self.carry = ""  # an escape string cut off at the end of the last read
        self.ended = False
        self.closing = threading.Event()
        self.attached: list[Connection] = []
        self.pty = Pty(spec["argv"], self.cwd, self.env, self.cols, self.rows)
        self.screen.reply = self.pty.write

    # -- the agent's output

    def read_loop(self) -> None:
        while True:
            data = self.pty.read()
            if not data:
                break
            self.feed(data)
            for answer in self.screen.answers(data):
                self.pty.write(answer)
        self.agent_ended()

    def feed(self, data: str) -> None:
        with self.lock:
            self.screen.note_modes(data)
            data, self.carry = swallow(self.carry, data)
            try:
                self.stream.feed(data)
            except Exception as e:  # noqa: BLE001 - one bad sequence must not stop the reading
                print(f"[aaw-term] {self.name}: skipped output pyte could not read: {e!r}",
                      file=sys.stderr, flush=True)
            for conn in list(self.attached):
                try:
                    conn.send_bytes(data.encode("utf-8"))
                except OSError:
                    self.attached.remove(conn)

    def watch_agent(self) -> None:
        """ConPTY may keep the reader blocked after the agent exits: watch the process too."""
        while not self.ended:
            if not self.pty.alive():
                time.sleep(0.5)  # its last output first
                self.agent_ended()
                return
            time.sleep(0.5)

    def agent_ended(self) -> None:
        with self.lock:
            if self.ended:
                return
            self.ended = True
        # Collect the exited agent: left uncollected, it still shows as the host's child, and
        # the engine reads "the pane still has a child" as "the agent still runs".
        end = time.monotonic() + 3
        while self.pty.alive() and time.monotonic() < end:
            time.sleep(0.05)
        self.feed(f"\r\n{SESSION_ENDED_SENTINEL}\r\nPress Enter to close ")

    # -- requests from aaw-term

    def info(self) -> dict:
        return {"name": self.name, "pid": os.getpid(), "agent_pid": self.pty.pid,
                "agent_alive": not self.ended and self.pty.alive(), "ended": self.ended,
                "cwd": self.cwd, "cols": self.screen.columns, "rows": self.screen.lines,
                "env": self.session_env, "attached": len(self.attached), "created": self.created}

    def handle(self, req: dict) -> dict:
        op = req.get("op")
        if op == "info":
            return self.info()
        if op == "capture":
            with self.lock:
                lines = self.screen.scrollback(int(req.get("history", 0))) + self.screen.visible()
            return {"text": "\n".join(lines) + "\n"}
        if op == "keys":
            data = req["data"]
            if self.ended:
                if "\r" in data or "\n" in data:
                    self.close()
                return {"ok": True}
            self.pty.write(data)
            return {"ok": True}
        if op == "paste":
            text = req["text"] if req.get("raw") else req["text"].replace("\r\n", "\r").replace("\n", "\r")
            if req.get("bracketed") and self.screen.bracketed_paste:
                text = f"\x1b[200~{text}\x1b[201~"
            if not self.ended:
                self.pty.write(text)
            return {"ok": True}
        if op == "resize":
            cols, rows = req.get("cols"), req.get("rows")
            if req.get("auto"):
                cols, rows = self.size_set
            else:
                cols, rows = int(cols or self.screen.columns), int(rows or self.screen.lines)
            self.resize(cols, rows)
            return {"ok": True}
        if op == "kill":
            self.close()
            return {"ok": True}
        return {"error": f"unknown request: {op}"}

    def resize(self, cols: int, rows: int) -> None:
        with self.lock:
            self.screen.resize(rows, cols)
        self.pty.resize(cols, rows)

    def serve_connection(self, conn: Connection) -> None:
        try:
            while not self.closing.is_set():
                req = conn.recv()
                if req.get("op") == "attach":
                    self.attach(conn, req)
                    return
                conn.send(self.handle(req))
        except (EOFError, OSError):
            pass
        finally:
            if conn not in self.attached:
                conn.close()

    def attach(self, conn: Connection, req: dict) -> None:
        """A terminal shows this session: it gets the screen as it is, then the live output,
        and its keys go to the agent. Its size becomes the session's."""
        if req.get("cols") and req.get("rows"):
            self.size_set = (int(req["cols"]), int(req["rows"]))
            self.resize(*self.size_set)
        with self.lock:
            redraw = "\x1b[H\x1b[2J" + "\r\n".join(self.screen.visible())
            redraw += f"\x1b[{self.screen.cursor.y + 1};{self.screen.cursor.x + 1}H"
            conn.send_bytes(redraw.encode("utf-8"))
            self.attached.append(conn)
        try:
            while not self.closing.is_set():
                msg = conn.recv()
                if msg.get("op") == "detach":
                    break
                if msg.get("op") == "resize":
                    self.size_set = (int(msg["cols"]), int(msg["rows"]))
                    self.resize(*self.size_set)
                else:
                    self.handle(msg)
        except (EOFError, OSError):
            pass
        finally:
            with self.lock:
                if conn in self.attached:
                    self.attached.remove(conn)
            conn.close()

    def close(self) -> None:
        if self.closing.is_set():
            return
        self.closing.set()
        self.pty.kill()
        registry.remove_entry(self.name)
        for conn in list(self.attached):
            try:
                conn.close()
            except OSError:
                pass
        # The reply to the request that closed us goes out first.
        threading.Timer(0.2, lambda: os._exit(0)).start()


def run(spec_path: str) -> int:
    path = Path(spec_path)
    spec = json.loads(path.read_text(encoding="utf-8"))
    path.unlink(missing_ok=True)
    host = Host(spec)
    addr = registry.address(host.name)
    if not registry.WINDOWS:
        Path(addr).unlink(missing_ok=True)
    listener = Listener(addr, family=registry.FAMILY, authkey=registry.authkey())
    registry.write_entry(host.name, {"name": host.name, "pid": os.getpid(), "address": addr,
                                     "created": host.created})
    threading.Thread(target=host.read_loop, daemon=True).start()
    threading.Thread(target=host.watch_agent, daemon=True).start()
    while not host.closing.is_set():
        try:
            conn = listener.accept()
        except (OSError, EOFError, AuthenticationError):  # a client that failed the key, or hung up
            continue
        threading.Thread(target=host.serve_connection, args=(conn,), daemon=True).start()
    return 0
