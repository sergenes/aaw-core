"""PostToolUse hook: a one-line progress summary on the phone during long tasks.

Fires after each tool call completes and merges a "running" status with a short
summary ("Wrote main.py", "Ran: npm test") into the project doc. No push. Never
blocks: it always exits 0 so the agent continues whatever happens.

When the command put text on the computer's clipboard (`pbcopy` and its Linux
counterparts), that text is sent as a `clipboard` event: an agent that says "the post is
on your clipboard" means this computer's, which is no use to someone reading on the
phone. The phone shows it on a card with a Copy button.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys

from aaw_core.compat import WINDOWS
from aaw_core.hooks.common import hook_log, open_transport, preamble, read_payload

# The largest clipboard text sent to the phone. An event is one relay frame (1 MiB), and
# encryption plus base64 grow the text by about 1.8 times.
CLIPBOARD_MAX_BYTES = 200_000
_SEGMENTS = re.compile(r"\|\||&&|[|;&\n]")


# What writes the clipboard on Windows: `clip` (cmd, Git Bash) and PowerShell's
# Set-Clipboard with its alias. Looked for on Windows alone.
WIN_CLIPBOARD_WRITERS = ("clip", "clip.exe", "set-clipboard", "scb")
# -Raw: the text as one string, not one line per object. UTF-8 out: the console's own code
# page would turn every accent into "?".
WIN_CLIPBOARD_READ = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                      "[Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-Clipboard -Raw"]


def copies_to_clipboard(command: str) -> bool:
    """Whether a shell command line writes the clipboard: one of its commands is pbcopy,
    wl-copy, or xclip / xsel used for input (their -o prints the clipboard instead); on
    Windows, clip or Set-Clipboard."""
    for segment in _SEGMENTS.split(command):
        try:
            # Windows: a backslash is a path separator there, not an escape to be removed.
            words = shlex.split(segment, comments=True, posix=not WINDOWS)
        except ValueError:
            words = segment.split()
        while words and (re.fullmatch(r"\w+=.*", words[0]) or words[0] in ("sudo", "command", "env", "exec")):
            words = words[1:]
        if not words:
            continue
        name, args = os.path.basename(words[0]), words[1:]
        if name in ("pbcopy", "wl-copy"):
            return True
        if WINDOWS and re.split(r"[\\/]", words[0].strip("\"'"))[-1].lower() in WIN_CLIPBOARD_WRITERS:
            return True
        if name == "xclip" and not any(a in ("-o", "-out") for a in args):
            return True
        if name == "xsel" and not any(a == "--output" or re.fullmatch(r"-[a-z]*o[a-z]*", a) for a in args):
            return True
    return False


def read_clipboard() -> str:
    """The computer's clipboard as text, or "" when there is none or no tool to read it.

    LC_CTYPE is set for the read: an agent started by a desktop app has no LANG, and
    then pbpaste answers in an old Mac encoding that turns every accent into "?"."""
    if WINDOWS:
        candidates = [WIN_CLIPBOARD_READ]
    elif sys.platform == "darwin":
        candidates = [["pbpaste"]]
    else:
        candidates = [["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"],
                      ["xsel", "--clipboard", "--output"]]
    env = {**os.environ, "LC_CTYPE": "UTF-8"}
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=3, env=env, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            text = r.stdout.decode("utf-8", errors="replace")
            # PowerShell ends what it prints with a line break of its own.
            return text.removesuffix("\r\n") if WINDOWS else text
    return ""


def command_of(tool_input: dict) -> str:
    """The shell command of a tool call, whatever the agent calls its shell tool. Codex
    sends an argument list."""
    cmd = tool_input.get("command") or ""
    if isinstance(cmd, list):
        cmd = " ".join(str(c) for c in cmd)
    return cmd if isinstance(cmd, str) else ""


def clipboard_event(agent: str, tool_input: dict, read=read_clipboard, log=lambda msg: None) -> dict | None:
    """The payload of a `clipboard` event for this tool call, or None. The clipboard is
    read only right after a command of the agent's own that wrote it, never otherwise:
    what the user copies on the computer is not the agent's to send."""
    if not copies_to_clipboard(command_of(tool_input)):
        return None
    text = read()
    if not text.strip():
        return None
    size = len(text.encode("utf-8"))
    if size > CLIPBOARD_MAX_BYTES:
        log(f"clipboard: {size} bytes is over the {CLIPBOARD_MAX_BYTES} byte limit; not sent")
        return None
    return {"content": text, "agent": agent}


def normalize(agent: str, payload: dict) -> dict:
    """Grok uses camelCase field names; everything downstream expects snake_case."""
    if agent == "grok":
        if "toolName" in payload and "tool_name" not in payload:
            payload["tool_name"] = payload["toolName"]
        if "toolInput" in payload and "tool_input" not in payload:
            payload["tool_input"] = payload["toolInput"]
    elif agent == "antigravity":
        from aaw_core.hooks.on_stop_antigravity import tool_call
        payload["tool_name"], payload["tool_input"] = tool_call(payload)
    return payload


def summarize(tool_name: str, tool_input: dict) -> str:
    """A short "what just happened" line for the status card."""
    fp = tool_input.get("file_path") or tool_input.get("path") or ""
    cmd = (tool_input.get("command") or "").strip()
    short_cmd = (cmd[:60] + "…") if len(cmd) > 60 else cmd
    if tool_name == "Write":
        return f"Wrote {fp}" if fp else "Wrote file"
    if tool_name in ("Edit", "MultiEdit", "search_replace"):  # search_replace: Grok's Edit
        return f"Edited {fp}" if fp else "Edited file"
    if (tool_name in ("Bash", "Shell", "run_terminal_cmd", "run_terminal_command")  # Shell: Cursor; run_terminal_*: Grok
            or (WINDOWS and tool_name == "PowerShell")):
        return f"Ran: {short_cmd}" if short_cmd else "Ran command"
    if tool_name in ("Read", "read_file"):  # read_file: Grok
        return f"Read {fp}" if fp else "Read file"
    return f"Completed {tool_name}"


def main() -> int:
    settings, project, agent = preamble()
    payload = normalize(agent, read_payload())
    tool_name = payload.get("tool_name", "")
    if not tool_name:
        return 0
    transport = open_transport(settings, project)
    if transport is not None:
        try:
            tool_input = payload.get("tool_input") or {}
            transport.set_project_status("running", last_event_summary=summarize(tool_name, tool_input))
            def log(msg: str) -> None:
                hook_log(settings, "post_tool", msg)
            copied = clipboard_event(agent, tool_input, log=log)
            if copied:
                transport.write_event("clipboard", copied)
                log(f"clipboard: sent {len(copied['content'])} characters to the phone")
        finally:
            transport.stop()
    if agent == "antigravity":
        print("{}")  # it counts an empty answer as a failed hook
    return 0


if __name__ == "__main__":
    sys.exit(main())
