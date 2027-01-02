"""tmux plumbing: every tmux call the host makes goes through here.

Session targets are exact-matched ("=name:"): tmux resolves "-t aaw-ideas" by prefix
when no session has that exact name, so with "aaw-ideas" stopped and "aaw-ideas-claude"
alive, every command aimed at the primary silently hit the parallel session. The
colon makes the target valid for pane and window commands too.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from aaw_core import compat, transcript
from aaw_core.host.detect import (
    SESSION_ENDED_SENTINEL,
    blocking_view_key,
    dialog_is_open,
    has_claude_history,
    has_scoot_history,
    pane_input_is_empty,
    session_ended,
    strip_ansi,
)


def _aaw_term_bin() -> str:
    """Windows has no tmux. aaw-term (host/winterm) takes the same arguments and answers the
    same way. The copy next to this Python first: another Python's on PATH may be older."""
    here = Path(sys.executable).parent
    for path in (here / "aaw-term.exe", here / "Scripts" / "aaw-term.exe", shutil.which("aaw-term")):
        if path and Path(path).is_file():
            return str(path)
    return "aaw-term"


_TMUX_BIN = _aaw_term_bin() if compat.WINDOWS else (shutil.which("tmux") or "tmux")
TERMINAL = "aaw-term" if compat.WINDOWS else "tmux"  # the command a person runs to attach
SEND_ATTEMPTS = 5



def sh_quote(text: str) -> str:
    """Always in single quotes. shlex.quote leaves "=aaw-x" bare, and zsh reads a word
    that starts with "=" as a command's path ("zsh: aaw-x not found", 2026-12-06)."""
    return "'" + text.replace("'", "'\"'\"'") + "'"

def tmux_run(args: list, **kwargs) -> subprocess.CompletedProcess:
    """Run one tmux command with exact-match session targets. close_fds=False plus an
    absolute path lets CPython use posix_spawn instead of fork+exec."""
    kwargs.setdefault("close_fds", False)
    args = list(args)
    for i, a in enumerate(args[:-1]):
        if a == "-t" and not str(args[i + 1]).startswith("="):
            args[i + 1] = "=" + str(args[i + 1]) + ":"
    if compat.WINDOWS and kwargs.get("text"):  # aaw-term prints UTF-8; the default is the code page
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
    return subprocess.run([_TMUX_BIN, *args], check=kwargs.pop("check", False), **kwargs)


def has_session(session: str, timeout: float | None = None) -> bool:
    """With a ``timeout``, a server that does not answer in time counts as "no": the
    caller must treat that as transient (see ``session_confirmed_gone``)."""
    try:
        return tmux_run(["has-session", "-t", session], capture_output=True, timeout=timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def session_confirmed_gone(session: str) -> bool:
    """True only when tmux positively confirms the session is gone: the server answers
    without it in the list, or no server is running at all. has-session fails
    transiently, so any ambiguous error counts as "still there"."""
    try:
        r = tmux_run(["list-sessions", "-F", "#{session_name}"],
                     capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode == 0:
        return session not in r.stdout.splitlines()
    err = r.stderr or ""
    return "no server running" in err or "error connecting to" in err


def _pane_has_child(session: str) -> bool | None:
    """Whether the pane's shell has a child process, or None when that cannot be told.
    `ps`, not `pgrep -P`: on macOS pgrep leaves out its own ancestors.
    Windows has no `ps`, and aaw-term's host knows whether its agent still runs."""
    if compat.WINDOWS:
        try:
            r = tmux_run(["display-message", "-p", "-t", session, "#{aaw_agent_running}"],
                         capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return {"1": True, "0": False}.get(r.stdout.strip()) if r.returncode == 0 else None
    try:
        pane_pid = tmux_run(["list-panes", "-t", session, "-F", "#{pane_pid}"],
                            capture_output=True, text=True, timeout=5).stdout.split()
        if not pane_pid:
            return None
        ps = subprocess.run(["ps", "-axo", "ppid=,pid="], capture_output=True, text=True, timeout=5, check=False)
        if ps.returncode != 0:
            return None
        return any(ln.split()[:1] == pane_pid[:1] for ln in ps.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        return None


def agent_gone(session: str, pane_text: str | None = None) -> bool:
    """True only when the agent has certainly ended while its pane is still open: the
    start script printed its ended line and the pane's shell has no child left.

    Both, never one alone. A killed agent runs no hook and its last frame stays drawn,
    so the pane alone reads as an idle prompt; a session the user made by hand
    (`tmux new -s aaw-x claude`) has no shell and no child while the agent runs; and an
    agent may print the ended line itself. Anything unclear counts as still running."""
    if not session_ended(visible_pane(session) if pane_text is None else pane_text):
        return False
    return _pane_has_child(session) is False


def send_keys(session: str, *keys: str) -> bool:
    """Send key names (e.g. "1", "y", "Down", "Enter") without literal interpretation."""
    r = tmux_run(["send-keys", "-t", session, *keys], capture_output=True, timeout=5)
    return r.returncode == 0


def send_literal(session: str, text: str) -> bool:
    """Type text as it is: "Enter" in it is five letters, not the key."""
    r = tmux_run(["send-keys", "-t", session, "-l", text], capture_output=True, timeout=5)
    return r.returncode == 0


def pane(session: str, scrollback: int = 60) -> str:
    """The pane with some scrollback, ANSI-stripped."""
    try:
        r = tmux_run(["capture-pane", "-t", session, "-p", "-S", f"-{scrollback}"],
                     capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return strip_ansi(r.stdout) if r.returncode == 0 else ""


def visible_pane(session: str) -> str:
    """Only the visible pane (no scrollback), ANSI-stripped: what prompt detection reads."""
    try:
        r = tmux_run(["capture-pane", "-t", session, "-p"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return strip_ansi(r.stdout) if r.returncode == 0 else ""


# A dialog in a small terminal. A window tiler (tilewall) keeps the unfocused agents in
# tiles of about 80x8, and Claude Code folds a menu into what fits: `/model` shows one
# option between "↑ 1 more" and "↓ 4 more" with its title scrolled away, so nothing on
# the screen says what the menu is or what it offers, and the phone got no card until
# the tile was focused and grew (seen 2026-11-16). The options are not in the scrollback
# either; the only way to read them is to give the agent room for a moment.
SMALL_COLS, SMALL_ROWS = 100, 24      # below either, a dialog may be folded
READ_COLS, READ_ROWS = 120, 40        # the room a dialog is read in
REDRAW_S = 0.6                        # an agent redraws within this after a resize
GROW_EVERY_S = 3.0                    # at most one resize per session in this long
# Claude Code writes its footers in small letters since 2.1.346. Only at the end of a row of
# hints: Gemini CLI's running turn says "(esc to cancel, 12s)", which is no dialog.
_DIALOG_FOOTER = re.compile(r"Esc to (cancel|exit|go back|close)|· esc to (cancel|exit|go back|close)\s*$|[↑↓] \d+ more",
                            re.MULTILINE)
# session -> (the small screens this reading stands for, the reading, when it was taken)
_readings: dict[str, tuple[set[str], str, float]] = {}


def _window_size(session: str) -> tuple[int, int] | None:
    try:
        r = tmux_run(["display-message", "-p", "-t", session, "#{window_width} #{window_height}"],
                     capture_output=True, text=True, timeout=5)
        cols, rows = (int(v) for v in r.stdout.split())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return cols, rows


def dialog_pane(session: str) -> str:
    """The visible pane, read with room when a small terminal folds a dialog: what the
    dialog detectors get. The window grows for a moment and returns to the size its
    terminal gives it, so the tile flickers once per dialog, not on every poll: the
    reading is kept for as long as the small screen stays the same."""
    pane = visible_pane(session)
    if not pane or not _DIALOG_FOOTER.search("\n".join(pane.rstrip().splitlines()[-4:])):
        _readings.pop(session, None)
        return pane
    size = _window_size(session)
    if size is None or (size[0] >= SMALL_COLS and size[1] >= SMALL_ROWS):
        _readings.pop(session, None)
        return pane
    seen, reading, at = _readings.get(session, (set(), "", 0.0))
    if pane in seen:
        return reading
    if reading and time.monotonic() - at < GROW_EVERY_S:
        return reading  # the dialog is changing fast (a cursor moving); do not thrash the window
    try:
        grown = tmux_run(["resize-window", "-t", session, "-x", str(max(size[0], READ_COLS)),
                          "-y", str(max(size[1], READ_ROWS))], capture_output=True, timeout=5)
        if grown.returncode != 0:
            return pane
        time.sleep(REDRAW_S)
        reading = visible_pane(session)
    finally:
        # Back to the size the attached terminal gives it, and following it again: -A
        # alone leaves window-size at "manual", and the tile would stop resizing.
        tmux_run(["resize-window", "-A", "-t", session], capture_output=True, timeout=5)
        tmux_run(["set-window-option", "-u", "-t", session, "window-size"], capture_output=True, timeout=5)
    time.sleep(REDRAW_S)
    # The agent may redraw the folded dialog a line off from before: both stand for it.
    _readings[session] = ({pane, visible_pane(session)}, reading or pane, time.monotonic())
    return reading or pane


def _paste(text: str, session: str) -> tuple[bool, str]:
    """Deliver text as one bracketed paste via a tmux buffer. Returns (ok, stderr)."""
    buf = f"aaw-{os.getpid()}"
    try:
        r = tmux_run(["load-buffer", "-b", buf, "-"], input=text.encode("utf-8"), capture_output=True, timeout=5)
        if r.returncode != 0:
            return False, (r.stderr or b"").decode(errors="replace").strip()
        r = tmux_run(["paste-buffer", "-p", "-d", "-b", buf, "-t", session], capture_output=True, timeout=5)
        return r.returncode == 0, (r.stderr or b"").decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"


TMUX_BACK_S = 30.0  # how long to wait for a tmux server that stopped answering
# How long typed text may take to show in the agent's input. An agent draws it at once; on
# a computer that is very busy it can take seconds (2026-12-09: over 1.8 s, the old wait,
# with a load average over 150).
LANDING_WAIT_S = 20.0
# Text that never showed in that time is looked for a while longer (late_text): it may
# still be drawn, and text left in the input is sent along with the next prompt.
LATE_TEXT_S = 180.0
SLOW_LANDING_S = 3.0  # typed text that took this long to show: the computer is busy
BUSY_FOR_S = 120.0
_unconfirmed: dict[str, tuple[str, float, str]] = {}  # session -> (probe, when it was typed, its end)
_slow_at = 0.0  # the last time this computer was seen to be slow


def computer_is_busy() -> bool:
    """True when the computer was slow a moment ago (typed text drawn late, or tmux not
    answering in time), or its load is far over what its processors can do."""
    if time.monotonic() - _slow_at < BUSY_FOR_S and _slow_at:
        return True
    try:
        return os.getloadavg()[0] > 4 * (os.cpu_count() or 1)
    except (AttributeError, OSError):  # Windows has no load average
        return False


def _saw_slow() -> None:
    global _slow_at
    _slow_at = time.monotonic()


def late_text(session: str, before_enter=None) -> bool:
    """Text that send_text gave up on has shown in the agent's input after all: press
    Enter, once. True when it did. Only text that can be read in the input counts (its
    start, in the bottom rows): an input that merely holds something may be the user's.
    ``before_enter`` runs when the text is found, before the key."""
    probe, since, end = _unconfirmed.get(session, ("", 0.0, ""))
    if not probe:
        return False
    if time.monotonic() - since > LATE_TEXT_S:
        _unconfirmed.pop(session, None)
        return False
    if not _probe_in_input(session, probe, end):
        return False
    _unconfirmed.pop(session, None)
    if before_enter:
        before_enter()
    try:
        ok = tmux_run(["send-keys", "-t", session, "Enter"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    print(f"[daemon] the text showed in the agent's input {int(time.monotonic() - since)} s late; "
          + ("sent it" if ok else "Enter failed"), flush=True)
    return ok


def _timed_out(err: str) -> bool:
    return err.startswith("TimeoutExpired")


def _wait_for_tmux(seconds: float = TMUX_BACK_S) -> bool:
    """Block until the tmux server answers again (it was stopped, or the machine is out
    of memory). True when it does within ``seconds``."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if tmux_run(["display-message", "-p", "ok"], capture_output=True, timeout=5).returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            return False
        time.sleep(0.5)
    return False


def _input_state(session: str, agent: str, probe: str) -> tuple[int, bool | None]:
    """What the pane says about typed text: how often ``probe`` shows, and for Claude
    whether its input box is empty."""
    pane_now = visible_pane(session)
    return (pane_now.count(probe) if probe else 0,
            pane_input_is_empty(pane_now) if agent == "claude" else None)


def _text_landed(before: tuple[int, bool | None], after: tuple[int, bool | None]) -> bool:
    """A send that timed out did reach the pane: the text shows once more than before, or
    Claude's input box went from empty to holding text (a paste shows as a placeholder,
    not as the text). Unclear means no, and the text is typed again as before."""
    return after[0] > before[0] or (before[1] is True and after[1] is False)


INPUT_ROWS = 10  # the bottom rows of a pane, where every agent draws its input
END_CHARS = 40   # how much of a text's end is looked for, without its spaces


def _end_of(text: str) -> str:
    """The end of a long text without its white space, to find it across the rows it wraps
    over. A text too short to fill a terminal has none: its start is in view."""
    squeezed = "".join(text.split())
    return squeezed[-END_CHARS:] if len(squeezed) >= 3 * END_CHARS else ""


def _end_shows(pane_now: str, end: str) -> bool:
    """The end of a text is in the bottom rows. A long prompt in a small terminal (a
    tiled window of 80 by 8) fills it: the agent keeps the end of its input in view, and
    the start, with the "❯" in front, scrolls away (seen 2026-12-09: a prompt of 600
    characters sat in Claude Code's input, reported as not delivered)."""
    if not end:
        return False
    rows = [ln for ln in pane_now.splitlines() if ln.strip()]
    return end in "".join("".join(rows[-INPUT_ROWS:]).split())


def _probe_in_input(session: str, probe: str, end: str = "") -> bool:
    """The text shows in the bottom rows of the pane, where every agent draws its input:
    its start, or the end of a long one whose start is out of view. The count in
    _text_landed misses the start when the pane is full and the typed text pushed an older
    copy of the same words off the top."""
    if not probe:
        return False
    pane_now = visible_pane(session)
    rows = [ln for ln in pane_now.splitlines() if ln.strip()]
    return any(probe in ln for ln in rows[-INPUT_ROWS:]) or _end_shows(pane_now, end)


def _landing_is_checkable(agent: str, probe: str, use_paste: bool, before: tuple[int, bool | None]) -> bool:
    """Whether the pane can show that typed text reached the agent's input: the text has a
    probe the pane would show, or Claude's input box was seen empty (a paste shows there
    as a placeholder). Scoot hides its input line while it works, and other agents show a
    paste as a placeholder of their own, so those cannot be checked."""
    if agent == "scoot":
        return False
    if agent == "claude" and before[1] is True:
        return True
    return bool(probe) and not use_paste


def send_text(text: str, session: str, agent: str = "claude") -> bool:
    """Type a message into the agent and submit it. True on success.

    Text and Enter are separate commands with a pause between: a TUI treats a fast
    burst as a paste and swallows an Enter inside it. Multi-line or long text goes in
    as a bracketed paste so its newlines do not act as Enter. For Claude the pane is
    checked afterwards and Enter is re-sent while the input line still holds text.
    Every tmux call is retried; a message typed but never submitted is reported as
    undelivered rather than retyped, so it is never duplicated.

    A call that times out is not a failed call: the client had handed the keys to the
    server, which delivers them once it runs again (seen 2026-11-27 on a Mac out of
    memory: the text was typed twice and the agent got "text!text!"). So after a
    timeout the server is waited for and the pane is read before anything is sent again."""

    def run(args: list) -> tuple[bool, str]:
        try:
            r = tmux_run(args, capture_output=True, timeout=5)
            return r.returncode == 0, (r.stderr or b"").decode(errors="replace").strip()
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"{type(e).__name__}: {e}"

    for _ in range(2):  # a view that swallows typed text: close it, then type
        key = blocking_view_key(visible_pane(session), agent)
        if not key:
            break
        print(f"[daemon] closing a view that hides the input ({key}) before typing", flush=True)
        run(["send-keys", "-t", session, key])
        time.sleep(0.5)
    if dialog_is_open(dialog_pane(session), agent):
        print("[daemon] not typing: a dialog is open in the pane", flush=True)
        return False
    use_paste = ("\n" in text) or len(text) > 200
    # The start of the text as the pane would show it; too short to tell apart is no probe.
    probe = next((ln.strip()[:40] for ln in text.split("\n") if ln.strip()), "")
    probe = probe if len(probe) >= 4 else ""
    # The end of a long text, unless the pane shows those words already (the same prompt
    # sent twice): then only the start can say that this one arrived.
    end = _end_of(text) if probe else ""
    end = "" if _end_shows(visible_pane(session), end) else end
    before = _input_state(session, agent, probe)
    typed = False
    for attempt in range(1, SEND_ATTEMPTS + 1):
        ok, err = _paste(text, session) if use_paste else run(["send-keys", "-t", session, "-l", "--", text])
        if not ok and _timed_out(err):
            print(f"[daemon] tmux send timed out ({attempt}/{SEND_ATTEMPTS}): {err[:160]}; "
                  "waiting for tmux before typing again", file=sys.stderr, flush=True)
            _saw_slow()
            if not _wait_for_tmux():
                continue
            time.sleep(0.5)  # the agent draws what it was handed
            ok = _text_landed(before, _input_state(session, agent, probe))
            if ok:
                print("[daemon] the text did reach the pane; not typing it again", flush=True)
        if ok:
            typed = True
            if attempt > 1:
                print(f"[daemon] tmux send succeeded on attempt {attempt}", flush=True)
            break
        print(f"[daemon] tmux send failed ({attempt}/{SEND_ATTEMPTS}): {err[:160]}", file=sys.stderr, flush=True)
        time.sleep(0.5)
    if not typed:
        return False
    time.sleep(min(2.0, 0.2 + len(text) / 1000.0))  # let the TUI absorb the text before Enter
    if _landing_is_checkable(agent, probe, use_paste, before):
        landed = False
        typed_at = time.monotonic()
        while time.monotonic() - typed_at < LANDING_WAIT_S:
            if _text_landed(before, _input_state(session, agent, probe)) or _probe_in_input(session, probe, end):
                landed = True
                break
            time.sleep(0.3)
        took = time.monotonic() - typed_at
        if landed and took >= SLOW_LANDING_S:  # text that never shows says nothing about speed
            _saw_slow()
        if not landed:
            # The keys went somewhere that is not the input (a view, a menu, a pager): Enter
            # there could pick something, and the prompt is not in the agent. Say so. Or the
            # computer is too busy to draw it: late_text sends it when it shows.
            print(f"[daemon] the text never showed in the agent's input in {int(took)} s; not pressing Enter",
                  file=sys.stderr, flush=True)
            if probe:
                _unconfirmed[session] = (probe, typed_at, end)
            return False
        if took >= SLOW_LANDING_S:
            print(f"[daemon] the text took {took:.1f} s to show in the agent's input", flush=True)
    for attempt in range(1, SEND_ATTEMPTS + 1):
        unsent = visible_pane(session)
        ok, err = run(["send-keys", "-t", session, "Enter"])
        if not ok and _timed_out(err):
            # The same for Enter: a second one can submit an empty prompt. The pane
            # changing says the first one arrived.
            print(f"[daemon] tmux Enter timed out ({attempt}/{SEND_ATTEMPTS}); waiting for tmux",
                  file=sys.stderr, flush=True)
            if _wait_for_tmux():
                time.sleep(0.5)
                ok = visible_pane(session) != unsent
        if not ok:
            print(f"[daemon] tmux Enter failed ({attempt}/{SEND_ATTEMPTS}): {err[:160]}", file=sys.stderr, flush=True)
            time.sleep(0.5)
            continue
        if agent != "claude":
            return True
        for _ in range(6):  # Claude: confirm the input line emptied
            time.sleep(0.25)
            state = pane_input_is_empty(visible_pane(session))
            if state is None or state:
                if attempt > 1:
                    print(f"[daemon] message submitted after Enter attempt {attempt}", flush=True)
                return True
        print(f"[daemon] input still holds text after Enter ({attempt}/{SEND_ATTEMPTS}); sending Enter again", flush=True)
    return False


def resumes_conversation(agent: str, project_dir) -> bool:
    """True when `agent_command` restarts this agent inside its previous conversation
    (Claude and Scoot with `--continue`, when the folder has history). The other agents
    always start a fresh conversation."""
    if project_dir is None:
        return False
    if agent == "scoot":
        return has_scoot_history(Path(project_dir))
    if agent in ("gemini", "grok", "cursor", "codex", "copilot", "antigravity"):
        return False
    return has_claude_history(project_dir)


def agent_command(agent: str, project_dir, conversation: str | None = None) -> str:
    """The command line that starts an agent in a fresh tmux session. ``conversation``
    names the one to open, for the agents that can be started on a given conversation
    (after a trim of its file, see aaw_core.transcript); the others ignore it."""
    if conversation and agent == "claude" and transcript.CONVERSATION_ID.fullmatch(conversation):
        return f"claude --resume {conversation}"
    if agent == "gemini":
        return "command gemini --yolo"  # bypass a shell function that would start a second host
    if agent == "grok":
        return "grok --yolo"
    if agent == "cursor":
        return "cursor-agent --trust"  # never bare "agent": Grok installs a binary by that name
    if agent == "codex":
        return "codex"
    if agent == "copilot":
        return "copilot"
    if agent == "antigravity":
        # `command` skips our own shell function, as for gemini. No mode flag: the user's
        # own mode stays, and the PreToolUse hook is asked before every tool in each of them.
        return "command agy"
    resume = " --continue" if resumes_conversation(agent, project_dir) else ""
    if agent == "scoot":
        return f"scoot --approval auto-read --scope anywhere{resume}"
    return f"claude{resume}"


def create_session(session: str, project_dir, agent: str, project_id: str,
                   extra_env: dict[str, str] | None = None, conversation: str | None = None) -> tuple[bool, str]:
    """A detached tmux session running the agent, tagged with the session's identity so
    the hooks find their feed. Returns (ok, error text).

    -e PATH: a tmux session inherits the tmux *server's* environment, and that server may
    have been spawned by the supervisor (a systemd user service, PATH without ~/.local/bin),
    so "claude" would be "command not found" in the pane even though the launching shell
    finds it. The agent's own exit leaves a sentinel line and a paused shell behind, so a
    crash stays readable and the daemon can tell "ended" from "still starting".

    The pause must hold in whatever shell tmux runs (the user's login shell): `read -p` is
    a bash-ism and in zsh it is not a prompt, so the read returns at once and the pane
    exits, taking a crashing agent's error off screen with it. `printf` for the prompt plus
    a bare `read` holds in both bash and zsh."""
    cmd = agent_command(agent, project_dir, conversation)
    # `stty sane`: an agent that was killed leaves the terminal raw, and then Enter is a
    # bare carriage return that never ends the `read` (seen 2026-11-28).
    full_cmd = (f"{cmd}; stty sane 2>/dev/null; echo '{SESSION_ENDED_SENTINEL}'; "
                f"printf 'Press Enter to close '; read -r _aaw_done")
    if compat.WINDOWS:
        # aaw-term's host writes the ended line and waits for Enter itself. It starts the
        # program with no shell, so the shell builtin in front of Gemini's command would
        # be taken for the program's name.
        full_cmd = cmd.removeprefix("command ")
    env = {"AAW_PROJECT": project_id, "AAW_AGENT": agent, "PATH": os.environ.get("PATH", "")}
    env.update(extra_env or {})
    # A detached session is 80x24 unless told otherwise, and nobody attaches a terminal
    # on a headless Linux box. Claude Code folds its pickers to the rows it has (two
    # models plus "… +9 models" in 24 rows), so the phone saw two options. A terminal
    # that attaches later resizes the window to itself (window-size latest), so an
    # explicit size only matters while nobody is looking.
    args = ["new-session", "-d", "-s", session, "-c", str(project_dir), "-x", "200", "-y", "50"]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    try:
        result = tmux_run([*args, full_cmd], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    if result.returncode != 0:
        return False, (result.stderr or b"").decode(errors="replace").strip()[:200]
    return True, ""


def restart_agent(session: str, project_dir, agent: str, project_id: str, conversation: str | None = None) -> bool:
    """Kill the session and recreate it (reliable whatever state the agent is in). The new
    session carries the same identity: hooks read the project variable to find their feed.
    ``conversation`` starts the agent on that one, not on the folder's latest."""
    print(f"[daemon] /restart: killing session {session}", flush=True)
    tmux_run(["kill-session", "-t", session], capture_output=True)
    time.sleep(0.5)
    if project_dir is None:
        print("[daemon] /restart: no project dir; session killed, not restarted", flush=True)
        return False
    ok, err = create_session(session, project_dir, agent, project_id, conversation=conversation)
    if not ok:
        print(f"[daemon] /restart: failed to create session: {err}", file=sys.stderr, flush=True)
        return False
    print(f"[daemon] /restart: new session started ({agent_command(agent, project_dir, conversation)})", flush=True)
    if sys.platform == "darwin":  # best effort: show it in Terminal.app
        try:
            # The session name goes in as an argument and is quoted by AppleScript itself,
            # never pasted into the script's text (review, 2026-12-06).
            subprocess.run(["osascript", "-e", "on run argv",
                            "-e", 'tell application "Terminal" to do script "tmux attach -t " & quoted form of (item 1 of argv)',
                            "-e", "end run", f"={session}"],
                           capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        target = f"={session}" if compat.WINDOWS else sh_quote("=" + session)
        print(f"[daemon] /restart: attach with: {TERMINAL} attach -t {target}", flush=True)
    return True
