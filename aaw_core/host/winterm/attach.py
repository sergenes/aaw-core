"""`aaw-term attach -t NAME`: show a session in this terminal and type into it, as
`tmux attach` does. Ctrl+B then D detaches; the agent keeps running."""

from __future__ import annotations

import queue
import shutil
import sys
import threading
import time

from aaw_core.host.winterm import registry

DETACH_PREFIX, DETACH_KEY = "\x02", "d"  # Ctrl+B, then d: tmux's own


def attach(name: str) -> int:
    conn = registry.connect(name)
    if conn is None:
        print(f"can't find session: {name}", file=sys.stderr)
        return 1
    size = shutil.get_terminal_size()
    conn.send({"op": "attach", "cols": size.columns, "rows": size.lines})
    console = _Console()
    done = threading.Event()

    def output() -> None:
        try:
            while not done.is_set():
                data = conn.recv_bytes()
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
        except (EOFError, OSError):
            pass
        done.set()

    def follow_size() -> None:
        last = size
        while not done.is_set():
            time.sleep(0.5)
            now = shutil.get_terminal_size()
            if now != last:
                last = now
                try:
                    conn.send({"op": "resize", "cols": now.columns, "rows": now.lines})
                except OSError:
                    return

    threading.Thread(target=output, daemon=True).start()
    threading.Thread(target=follow_size, daemon=True).start()
    with console:
        prefix = False
        while not done.is_set():
            text = console.read()
            if not text:
                continue
            if prefix:
                prefix = False
                if text.lower() == DETACH_KEY:
                    break
                text = DETACH_PREFIX + text
            elif text == DETACH_PREFIX:
                prefix = True
                continue
            try:
                conn.send({"op": "keys", "data": text})
            except OSError:
                break
    done.set()
    try:
        conn.send({"op": "detach"})
        conn.close()
    except OSError:
        pass
    sys.stdout.write(f"\r\n[detached from {name}]\r\n")
    return 0


class _Console:
    """This terminal in raw mode: keys as the bytes a terminal sends, VT output on."""

    def __enter__(self):
        if registry.WINDOWS:
            import ctypes

            k32 = ctypes.windll.kernel32
            self._in, self._out = k32.GetStdHandle(-10), k32.GetStdHandle(-11)
            self._modes = (ctypes.c_ulong(), ctypes.c_ulong())
            k32.GetConsoleMode(self._in, ctypes.byref(self._modes[0]))
            k32.GetConsoleMode(self._out, ctypes.byref(self._modes[1]))
            k32.SetConsoleMode(self._in, 0x0200)  # VIRTUAL_TERMINAL_INPUT only: raw, no echo
            k32.SetConsoleMode(self._out, self._modes[1].value | 0x0004 | 0x0001)  # VT processing
            # ReadConsoleW cannot be given a timeout, and a session that ends while it
            # waits would leave this terminal stuck until a key is pressed. So a thread
            # of its own does the waiting, and read() looks at what it has collected.
            self._keys: queue.Queue[str] = queue.Queue()
            threading.Thread(target=self._pump, daemon=True).start()
        else:
            import termios
            import tty

            self._fd = sys.stdin.fileno()
            self._saved = termios.tcgetattr(self._fd)
            tty.setraw(self._fd)
        return self

    def _pump(self) -> None:
        import ctypes

        buf = ctypes.create_unicode_buffer(256)
        n = ctypes.c_ulong()
        while ctypes.windll.kernel32.ReadConsoleW(self._in, buf, 256, ctypes.byref(n), None):
            self._keys.put(buf.value[: n.value])

    def read(self) -> str:
        if registry.WINDOWS:
            try:
                return self._keys.get(timeout=0.2)
            except queue.Empty:
                return ""
        import os
        import select

        ready, _, _ = select.select([self._fd], [], [], 0.2)
        if not ready:
            return ""
        return os.read(self._fd, 1024).decode("utf-8", errors="replace")

    def __exit__(self, *exc):
        if registry.WINDOWS:
            import ctypes

            k32 = ctypes.windll.kernel32
            k32.SetConsoleMode(self._in, self._modes[0].value)
            k32.SetConsoleMode(self._out, self._modes[1].value)
        else:
            import termios

            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
