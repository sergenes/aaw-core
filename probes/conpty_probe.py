"""W3c probe (2026-12-07): can the engine drive an agent's terminal UI on Windows without
tmux? Each agent runs in a ConPTY through pywinpty, its output is rendered into a screen
with pyte (what tmux capture-pane gives on Unix), and keys are typed into it.

No agent is logged in: each one shows its own first-run or sign-in screen, which is a real
full-screen TUI with a menu. Nothing here is engine code; it never leaves this branch."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pyte
from winpty import PtyProcess

COLS, ROWS = 120, 40
OUT = Path("probe-out")
OUT.mkdir(exist_ok=True)
KEYS = {"down": "\x1b[B", "up": "\x1b[A", "enter": "\r", "esc": "\x1b", "ctrl_c": "\x03"}


def _agent_env(name: str = "") -> dict:
    """The runner's environment without the CI markers: an agent may skip its TUI in CI."""
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS")}
    env["TERM"] = "xterm-256color"
    if name == "gemini-norelaunch":
        env["GEMINI_CLI_NO_RELAUNCH"] = "true"  # Gemini restarts itself in a child by default
    return env


class AnsweringScreen(pyte.Screen):
    """A real terminal answers queries (cursor position, device attributes): tmux does.
    Gemini CLI waits for those answers before it draws anything."""

    reply = None

    def write_process_input(self, data: str) -> None:
        if self.reply:
            self.reply(data)

    # pyte raises TypeError on private forms it does not know (Copilot's `ESC[?996n`,
    # Gemini's `ESC[>4;?m`), which killed the reader thread and froze the screen.
    def report_device_status(self, mode: int, **kwargs) -> None:
        if not kwargs.get("private"):
            super().report_device_status(mode)

    def select_graphic_rendition(self, *attrs, **kwargs) -> None:
        if not kwargs.get("private"):
            super().select_graphic_rendition(*attrs)


# Queries pyte does not answer, with the answers a terminal like tmux gives.
EXTRA_ANSWERS = {
    "\x1b]10;?": "\x1b]10;rgb:ffff/ffff/ffff\x1b\\",  # foreground colour: light
    "\x1b]11;?": "\x1b]11;rgb:0000/0000/0000\x1b\\",  # background colour: dark
    "\x1b[?u": "\x1b[?0u",                              # kitty keyboard flags: none
    "\x1b[>q": "\x1bP>|tmux 3.5a\x1b\\",               # XTVERSION
    "\x1b[>0q": "\x1bP>|tmux 3.5a\x1b\\",
    "\x1b[?996n": "\x1b[?997;1n",                        # colour scheme: dark
    "\x1b[14t": "\x1b[4;800;1200t",                      # window size in pixels
    "\x1b[16t": "\x1b[6;20;10t",                         # cell size in pixels
    "\x1b[18t": "\x1b[8;40;120t",                        # text area in cells
}
_DECRQM = re.compile(r"\x1b\[(\??)(\d+)\$p")                # is mode N set?
_PALETTE = re.compile(r"\x1b\]4;(\d+);\?(?:\x1b\\|\x07)")    # palette colour N


def answers(data: str) -> list[str]:
    out = [a for q, a in EXTRA_ANSWERS.items() if q in data]
    out += [f"\x1b[{m.group(1)}{m.group(2)};2$y" for m in _DECRQM.finditer(data)]  # 2: reset
    out += [f"\x1b]4;{m.group(1)};rgb:8080/8080/8080\x1b\\" for m in _PALETTE.finditer(data)]
    return out


class Term:
    """One agent in a pseudo-console, with a rendered screen."""

    def __init__(self, argv: list[str], cwd: str, name: str = ""):
        self.screen = AnsweringScreen(COLS, ROWS)
        self.stream = pyte.Stream(self.screen)
        self.raw = []
        self.lock = threading.Lock()
        self.proc = PtyProcess.spawn(argv, cwd=cwd, dimensions=(ROWS, COLS),
                                     env=_agent_env(name))
        self.screen.reply = self.proc.write
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        while True:
            try:
                data = self.proc.read(4096)
            except EOFError:
                return
            except Exception as e:  # noqa: BLE001
                self.raw.append(f"<read error {e!r}>")
                return
            if data:
                with self.lock:
                    self.raw.append(data)
                    try:
                        self.stream.feed(data)
                    except Exception as e:  # noqa: BLE001 - one bad sequence must not stop the reader
                        self.raw.append(f"<feed error {e!r}>")
                for answer in answers(data):
                    self.proc.write(answer)

    def lines(self) -> list[str]:
        with self.lock:
            return [line.rstrip() for line in self.screen.display]

    def text(self) -> str:
        return "\n".join(self.lines()).rstrip()

    def type(self, s: str):
        if self.proc.isalive():
            self.proc.write(s)

    def resize(self, rows: int, cols: int):
        self.proc.setwinsize(rows, cols)
        with self.lock:
            self.screen.resize(rows, cols)

    def wait_for(self, pred, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if pred(self.text()):
                return True
            time.sleep(0.25)
        return False

    def settle(self, quiet: float = 1.5, timeout: float = 20) -> None:
        """Wait until the screen stops changing for `quiet` seconds."""
        end = time.time() + timeout
        last, since = self.text(), time.time()
        while time.time() < end:
            time.sleep(0.25)
            now = self.text()
            if now != last:
                last, since = now, time.time()
            elif time.time() - since >= quiet:
                return


def snap(report: dict, name: str, term: Term, label: str):
    text = term.text()
    (OUT / f"{name}-{label}.txt").write_text(text + "\n", encoding="utf-8")
    report.setdefault("screens", {})[label] = text.splitlines()[:ROWS]
    print(f"\n===== {name}: {label} =====\n{text}\n", flush=True)


def probe_agent(name: str, argv: list[str]) -> dict:
    report: dict = {"agent": name, "argv": argv}
    exe = shutil.which(argv[0])
    report["found"] = exe
    if not exe:
        report["result"] = "not installed"
        return report
    argv = [exe, *argv[1:]]
    work = Path("work-" + name).resolve()
    work.mkdir(exist_ok=True)
    t0 = time.time()
    term = Term(argv, str(work), name)
    report["pid"] = term.proc.pid
    report["first_output"] = term.wait_for(lambda s: s.strip() != "", 60)
    report["first_output_s"] = round(time.time() - t0, 1)
    term.settle(quiet=3, timeout=60)
    snap(report, name, term, "1-start")
    # Unicode survives: the box and arrow characters agents draw
    report["non_ascii_seen"] = sorted({c for c in term.text() if ord(c) > 127})[:40]
    before = term.text()
    term.type(KEYS["down"])
    term.settle()
    snap(report, name, term, "2-after-down")
    report["down_changed_screen"] = term.text() != before
    term.resize(30, 100)
    term.settle()
    snap(report, name, term, "3-after-resize-100x30")
    before = term.text()
    term.type(KEYS["enter"])
    term.settle(quiet=3, timeout=30)
    snap(report, name, term, "4-after-enter")
    report["enter_changed_screen"] = term.text() != before
    # bracketed paste of a multi-line text, as the engine pastes prompts
    term.type("\x1b[200~line one\r\nline two\x1b[201~")
    term.settle()
    snap(report, name, term, "5-after-paste")
    # stop it: Ctrl+C twice, then terminate the tree
    term.type(KEYS["ctrl_c"])
    time.sleep(0.5)
    term.type(KEYS["ctrl_c"])
    exited = term.wait_for(lambda s: not term.proc.isalive(), 10)
    report["exited_on_ctrl_c"] = exited
    if term.proc.isalive():
        term.proc.terminate(force=True)
        time.sleep(1)
    report["alive_after_terminate"] = term.proc.isalive()
    tree = subprocess.run(["tasklist", "/FI", f"PID eq {report['pid']}"], capture_output=True, text=True, check=False).stdout
    report["pid_in_tasklist_after"] = str(report["pid"]) in tree
    report["raw_bytes"] = sum(len(r) for r in term.raw)
    (OUT / f"{name}-raw.txt").write_text("".join(term.raw), encoding="utf-8", errors="replace")
    report["result"] = "ran"
    return report


HOLDER = r'''
import sys, time
from winpty import PtyProcess
p = PtyProcess.spawn(["ping", "-n", "60", "127.0.0.1"])
open(sys.argv[1], "w").write(str(p.pid))
time.sleep(3)
'''


def probe_survival() -> dict:
    """tmux keeps an agent running when the engine restarts. Does a ConPTY child outlive
    the process that created its console?"""
    pidfile = Path("holder.pid").resolve()
    script = Path("holder.py").resolve()
    script.write_text(HOLDER, encoding="utf-8")
    subprocess.run([sys.executable, str(script), str(pidfile)], timeout=60, check=False)
    pid = pidfile.read_text().strip()
    time.sleep(2)
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True, check=False).stdout
    alive = pid in out
    print(f"\n===== survival: child pid {pid} alive after its console's owner exited: {alive}\n{out}")
    return {"child_alive_after_owner_exit": alive}


def main() -> int:
    agents = {
        "claude": ["claude"],
        "codex": ["codex"],
        "gemini": ["gemini"],
        "gemini-norelaunch": ["gemini"],
        "grok": ["grok"],
        "scoot": ["scoot"],
        "copilot": ["copilot"],
        "python-repl": [sys.executable, "-q"],
    }
    only = sys.argv[1:] or list(agents)
    results = {"survival": probe_survival()}
    for name in only:
        try:
            results[name] = probe_agent(name, agents[name])
        except Exception as e:  # noqa: BLE001
            results[name] = {"agent": name, "result": f"error: {e!r}"}
            print(f"\n===== {name}: ERROR {e!r}", flush=True)
    (OUT / "report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    summary = {k: {kk: vv for kk, vv in v.items() if kk != "screens"} for k, v in results.items()}
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
