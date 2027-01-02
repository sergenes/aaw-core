"""The daemon of an app session: it runs the agent as a child process and speaks the
agent's machine interface, with no terminal and no tmux.

    python -m aaw_core.daemon --project-dir PATH --project-id ID --agent claude --app

Claude Code is started as

    claude -p --input-format stream-json --output-format stream-json --verbose
           --permission-prompt-tool stdio [--resume <conversation> | --continue]

and from then on one JSON object per line goes each way: a prompt in, messages out, and
a `control_request` whenever the agent wants to use a tool that needs the user's word.

What this daemon does itself, and what it leaves to the hooks:

- It delivers prompts, turns each request to use a tool into a question card and gives
  the answer back, ends and restarts the agent, and says when the agent is gone.
- The agent's hooks run in an app session as they do in a terminal (the child carries
  AAW_PROJECT and AAW_AGENT): they publish the prompt, the answer, the model, the
  background agents and the end of a turn. The feed is written in one place for both
  kinds of session, so the phone cannot tell them apart.
- One hook stays out: the pre-tool hook (it sees AAW_APP_SESSION). In a terminal it asks
  the phone in place of the desktop dialog. Here there is no dialog: the agent sends
  every request it would have shown to this daemon, which is then the only one asking.

The agent is this daemon's child, so it ends when the daemon does; the next daemon starts
it again in the same conversation (`--resume`), and a turn in flight at that moment is
lost. So an engine update does not end a daemon (0.1.36): the supervisor leaves a wish
in the session's record (`restart`), and the daemon acts on it when the turn is over.
While a turn runs the record says so (`working`). A daemon that has to end in the middle
of a turn all the same, or finds that its predecessor did, says in the feed that the
turn was cut off.

How the daemon acts on the wish (0.1.48). The agent's end took with it what the agent had
left running: a build, a dev server (2026-12-15).
- macOS and Linux: the daemon becomes the new engine's daemon in place (`exec`). The
  process stays, so the agent stays its child, with its pipes, and nothing the agent
  runs is touched. The new daemon is told of the agent it has (`ADOPT_ENV`).
- Windows has no `exec`, and the agent's job ends everything with the daemon. There the
  daemon ends and starts its successor, as before, but waits while the agent has work in
  the background, for a day at most (`BACKGROUND_WAIT_S`).
"""

from __future__ import annotations

import base64
import json
import os
import queue
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from aaw_core import __version__, answer_backstop, compat, transcript
from aaw_core.config import Settings
from aaw_core.hooks import on_stop_claude
from aaw_core.hooks.common import from_phone, set_mobile_mode
from aaw_core.hooks.on_pre_tool import OPTIONS as PERMISSION_OPTIONS
from aaw_core.hooks.on_pre_tool import asks_for_itself, build_question, is_powershell
from aaw_core.hooks.on_subagent import reconcile_subagents, update_subagents
from aaw_core.host import appsessions, tmux, usage
from aaw_core.transport.base import typed_for
from aaw_core.transport.relay import RelayTransport

LOOP_SLEEP_S = 0.2
COMMAND_POLL_S = 2.0
HEARTBEAT_S = 30.0
STOP_GRACE_S = 5.0
# An agent in the middle of a turn does not finish it for a closed input. Whoever replaces this
# daemon kills it 5 s after asking (sessions.start_daemon), so close, terminate and kill fit in
# less: an agent that outlived its daemon worked on beside its successor, on one conversation.
CUT_OFF_GRACE_S = 1.0
# A prompt handed to the agent that the agent never announced as a turn (it folded it into
# the turn it was in): how long it still counts as work to come.
UNANNOUNCED_PROMPT_S = 60.0
CUT_OFF = ("The engine restarted while Claude Code was working, so its turn was cut off. "
           "Send the prompt again to continue.")
DENIED = "Denied by the user."


# The agent a daemon hands to the one it becomes: its pid, its three pipes, what it offers.
ADOPT_ENV = "AAW_ADOPT_AGENT"
# Windows: how long an engine update waits for the agent's background work.
BACKGROUND_WAIT_S = 24 * 3600
READ_WAIT_S = 0.2


def log(msg: str, *, err: bool = False) -> None:
    from aaw_core import daemon
    daemon.log(msg, err=err)


# ── the agent as a child process ─────────────────────────────────────────────


class AdoptedProcess:
    """The agent of the daemon this one was before its `exec`: still this process's child,
    known by its pid alone. The part of `subprocess.Popen` that `AgentProcess` uses."""

    def __init__(self, pid: int):
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            self.returncode = compat.child_exit(self.pid)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        end = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if end is not None and time.monotonic() >= end:
                raise subprocess.TimeoutExpired("agent", timeout)
            time.sleep(0.05)
        return self.returncode  # type: ignore[return-value]

    def terminate(self) -> None:
        os.kill(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        os.kill(self.pid, getattr(signal, "SIGKILL", signal.SIGTERM))


class AgentProcess:
    """Claude Code on its JSON stream. Lines it writes are parsed on a reader thread and
    handed over through a queue; `{"type": "_eof"}` is the last one.

    macOS and Linux read and write the pipes themselves (`_in`, `_out`, `_err`), so that a
    daemon can hand them to the one it becomes: nothing waits in a buffer of its own, and
    `read_lock` stops the readers between two lines. Windows keeps Python's text pipes."""

    def __init__(self, project_dir: Path, project_id: str, agent: str, *,
                 resume: str | None = None, continue_last: bool = False, adopt: dict | None = None):
        self.resumed = bool(resume)
        self.ready = False  # its first message has arrived: the conversation is open
        self.messages: queue.Queue = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=20)
        self._write_lock = threading.Lock()
        self.read_lock = threading.Lock()
        self._partial: dict[int, bytes] = {}  # a line whose end has not arrived, per pipe
        self._job = None
        self._adopted = adopt is not None
        if adopt is not None:
            # The agent of the daemon before the exec: running, its conversation open.
            self.proc = AdoptedProcess(int(adopt["pid"]))
            self._in, self._out, self._err = int(adopt["stdin"]), int(adopt["stdout"]), int(adopt["stderr"])
            for fd in (self._in, self._out, self._err):
                os.fstat(fd)  # OSError: the pipes did not come along
            if self.proc.poll() is not None:
                raise OSError("the agent handed over has ended")
            self._partial[self._out] = base64.b64decode(adopt.get("partial") or "")
            self.ready = True
            self._start_readers()
            return
        binary = shutil.which("claude")
        if not binary:
            raise FileNotFoundError("claude is not installed, or not on PATH")
        cmd = [binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--permission-prompt-tool", "stdio"]
        if resume:
            cmd += ["--resume", resume]
        elif continue_last:
            cmd.append("--continue")
        # The hooks find their feed by these two, as in a tmux session. A terminal the
        # daemon was started from must not leak in: there is none here.
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env.update({"AAW_PROJECT": project_id, "AAW_AGENT": agent, "AAW_APP_SESSION": "1"})
        env.pop(ADOPT_ENV, None)
        if compat.WINDOWS:
            self.proc, self._job = compat.popen_owned(
                cmd, cwd=str(project_dir), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
            self._in = self._out = self._err = -1
        else:
            self.proc, self._job = compat.popen_owned(
                cmd, cwd=str(project_dir), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0)
            self._in, self._out, self._err = (f.fileno() for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr))
        self._start_readers()
        self.send({"type": "control_request", "request_id": f"aaw-{uuid.uuid4().hex[:8]}",
                   "request": {"subtype": "initialize", "hooks": None}})

    def _start_readers(self) -> None:
        if compat.WINDOWS:
            readers = ((self._read_stdout,), (self._read_stderr,))
        else:
            readers = ((self._read_pipe, self._out, self._on_stdout, lambda: self.messages.put({"type": "_eof"})),
                       (self._read_pipe, self._err, self._on_stderr, None))
        for target, *args in readers:
            threading.Thread(target=target, args=tuple(args), daemon=True).start()

    def _on_stdout(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            return
        if isinstance(msg, dict):
            self.messages.put(msg)

    def _on_stderr(self, line: str) -> None:
        line = line.rstrip()
        if line:
            self.stderr_tail.append(line)

    def _read_pipe(self, fd: int, on_line, at_end) -> None:
        """macOS and Linux. Bytes are taken from the pipe only under `read_lock`, and every
        whole line is handed on before the lock is let go: whoever holds the lock knows
        that the rest is still in the pipe (or in `_partial`), for the next daemon."""
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], READ_WAIT_S)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            with self.read_lock:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if data:
                    *lines, self._partial[fd] = (self._partial.get(fd, b"") + data).split(b"\n")
                    for line in lines:
                        on_line(line.decode("utf-8", "replace"))
            if not data:
                break
        if self._adopted:  # no file object owns it
            try:
                os.close(fd)
            except OSError:
                pass
        if at_end:
            at_end()

    def _read_stdout(self) -> None:  # Windows
        for line in self.proc.stdout:
            self._on_stdout(line)
        self.messages.put({"type": "_eof"})

    def _read_stderr(self) -> None:  # Windows
        for line in self.proc.stderr:
            self._on_stderr(line)

    def send(self, obj: dict) -> bool:
        try:
            with self._write_lock:
                if compat.WINDOWS:
                    self.proc.stdin.write(json.dumps(obj) + "\n")
                    self.proc.stdin.flush()
                else:
                    rest = memoryview((json.dumps(obj) + "\n").encode("utf-8"))
                    while rest:
                        rest = rest[os.write(self._in, rest):]
            return True
        except (OSError, ValueError):  # the pipe is closed: the agent is gone
            return False

    def handed_over(self) -> dict:
        """What the daemon this one becomes needs to go on with the agent. Called with
        `read_lock` held, right before the exec, which the three pipes are let through."""
        for fd in (self._in, self._out, self._err):
            os.set_inheritable(fd, True)
        return {"pid": self.proc.pid, "stdin": self._in, "stdout": self._out, "stderr": self._err,
                "partial": base64.b64encode(self._partial.get(self._out, b"")).decode("ascii")}

    def _close_input(self) -> None:
        with self._write_lock:
            fd, self._in = self._in, -1  # the number may be given to another file: never write to it again
            try:
                if self._adopted:
                    os.close(fd)
                else:
                    self.proc.stdin.close()
            except OSError:
                pass

    def prompt(self, text: str) -> bool:
        return self.send({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                          "parent_tool_use_id": None})

    def respond(self, request_id: str, body: dict) -> bool:
        return self.send({"type": "control_response",
                          "response": {"subtype": "success", "request_id": request_id, "response": body}})

    def refuse(self, request_id: str, error: str) -> bool:
        return self.send({"type": "control_response",
                          "response": {"subtype": "error", "request_id": request_id, "error": error}})

    def interrupt(self) -> bool:
        return self.send({"type": "control_request", "request_id": f"aaw-{uuid.uuid4().hex[:8]}",
                          "request": {"subtype": "interrupt"}})

    def set_model(self, model: str) -> str | None:
        """Ask the agent to use another model from its next turn on. The id of the request,
        whose `control_response` says whether the agent took it; None when its input is closed."""
        request_id = f"aaw-model-{uuid.uuid4().hex[:8]}"
        sent = self.send({"type": "control_request", "request_id": request_id,
                          "request": {"subtype": "set_model", "model": model}})
        return request_id if sent else None

    def drain(self) -> list[dict]:
        out = []
        while True:
            try:
                out.append(self.messages.get_nowait())
            except queue.Empty:
                return out

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def end(self, grace: float = STOP_GRACE_S) -> None:
        """Close its input (it finishes and exits), then terminate, then kill. On Windows its
        job goes last: terminate reaches only the cmd.exe in front of the agent there."""
        try:
            self._end(grace)
        finally:
            job, self._job = self._job, None
            if job:
                compat.win_close(job)

    def _end(self, grace: float) -> None:
        self._close_input()
        for stop in (None, self.proc.terminate, self.proc.kill):
            if stop:
                try:
                    stop()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue


# ── a request to use a tool, as a card ───────────────────────────────────────


def describe_tool(request: dict) -> str:
    """The question on the card for a tool the agent asks to use: the same words a
    terminal session's card has (the pre-tool hook's)."""
    data = request.get("input") if isinstance(request.get("input"), dict) else {}
    return build_question(str(request.get("tool_name") or request.get("display_name") or "a tool"), data)


def own_command(request: dict) -> bool:
    """A plain `aaw tell`, `aaw peers` or `aaw know`: its own card follows, so a card in
    front of it would ask twice."""
    data = request.get("input") if isinstance(request.get("input"), dict) else {}
    tool, command = str(request.get("tool_name") or ""), str(data.get("command") or "")
    return (tool == "Bash" or is_powershell(tool)) and asks_for_itself(command, is_powershell(tool))


class PendingRequest:
    """One `can_use_tool` request while its card is open. An AskUserQuestion request may
    hold several questions; they are asked one after another."""

    def __init__(self, msg: dict):
        self.request_id: str = msg.get("request_id") or ""
        self.request: dict = msg.get("request") or {}
        self.input: dict = self.request.get("input") if isinstance(self.request.get("input"), dict) else {}
        self.is_question = self.request.get("tool_name") == "AskUserQuestion"
        self.questions: list[dict] = [q for q in (self.input.get("questions") or []) if isinstance(q, dict)]
        self.answers: dict[str, str] = {}
        self.event_id: str | None = None
        self.options: list[str] = []

    def next_question(self) -> dict | None:
        for q in self.questions:
            if q.get("question") not in self.answers:
                return q
        return None


def pick_option(answer: str, options: list[str]) -> str | None:
    """The option an answer names: by its text, or by a stable "o<index>" id."""
    if answer in options:
        return answer
    if answer.startswith("o") and answer[1:].isdigit() and int(answer[1:]) < len(options):
        return options[int(answer[1:])]
    return None


# ── the session ──────────────────────────────────────────────────────────────


def handed_agent() -> dict | None:
    """The agent the daemon before the exec left to this one, if it did. Read once: the
    agent's own children must not find it."""
    raw = os.environ.pop(ADOPT_ENV, None)
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def forget_background_agents(settings: Settings, transport, project_id: str) -> bool:
    """The agent process is a new one: what the one before ran in the background ended
    with it. True when there was something to forget."""
    try:
        if not update_subagents(settings, project_id):
            return False
        update_subagents(settings, project_id, clear=True)
        transport.update_project(background_agents=[])
        log("a new agent process: the background agents of the one before are gone")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"could not clear the background agents: {e}", err=True)
        return False


def recheck_background_agents(settings: Settings, transport, project_id: str) -> None:
    """Drop the background agents that ended without a word (see on_subagent)."""
    try:
        ids = reconcile_subagents(settings, project_id)
        if ids is not None:
            transport.update_project(background_agents=ids)
            log(f"background agents reconciled: {len(ids)} still running")
    except Exception as e:  # noqa: BLE001
        log(f"subagent reconcile failed: {e}", err=True)


def run_app_session(settings: Settings, project_dir: Path, agent: str, project_id: str) -> int:
    from aaw_core import daemon

    if not settings.enabled_flag.exists():
        return 0  # the host is off; skip silently
    if agent not in appsessions.AGENTS:
        log(f"an app session cannot run {agent}", err=True)
        return 1
    transport = daemon.build_transport(settings, project_id)
    if transport is None:
        return 1
    if not transport.wait_connected(15):
        log("relay not reachable yet; continuing, the transport reconnects on its own")

    running = True

    def shutdown(signum, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    record = appsessions.read(settings, project_id) or {}
    conversation = str(record.get("conversation") or "") or None
    # A known conversation is a session going on (a daemon restart, a start after a stop):
    # its feed stays. Without one this is a new session, and the feed starts empty.
    is_reconnect = conversation is not None and daemon.project_doc(transport).get("agent", agent) == agent
    log(f"app session {project_id} ({agent}), reconnect={is_reconnect}, aaw-core {__version__}")
    try:
        if not is_reconnect:
            transport.clear_events()
            update_subagents(settings, project_id, clear=True)
            on_stop_claude.auth_alert_file(settings, project_id).unlink(missing_ok=True)
            transport.update_project(background_agents=[], last_event_summary="", last_event_ts=int(time.time()))
        transport.init_local_log(is_reconnect)
        # What the session is goes before "idle": a reader that saw idle found no agent
        # yet (CI, Ubuntu with Python 3.13, 2026-12-06).
        transport.update_project(project_path=transport.encrypt_field(str(project_dir)), agent=agent, app=True,
                                 agent_variant=usage.agent_variant(agent))
        transport.set_project_status("idle", pending_question_id="")
        transport.update_computer(status="running", daemon_version=__version__)
    except Exception as e:  # noqa: BLE001
        log(f"init failed: {e}", err=True)

    session = AppSession(settings, transport, project_dir, agent, project_id)
    adopted = session.adopt_agent(handed_agent())
    if record.get("working") or record.get("restart"):
        if record.get("working") and not adopted:
            # The daemon before this one ended in the middle of a turn and could not say so.
            log("the previous daemon ended while the agent was working; saying so in the feed")
            session.say_cut_off()
        appsessions.write(settings, project_id, working=0, restart=False, restart_at=0)
    if not adopted and not session.start_agent(conversation):
        session.ended("could not be started")
        transport.stop()
        return 1
    if is_reconnect and not adopted:
        # A new Claude process: the background agents of the one before lived in it and
        # ended with it (a reboot, a kill), and no record of theirs says so.
        forget_background_agents(settings, transport, project_id)

    last_heartbeat = 0.0
    last_reconcile = time.time()
    last_cmd_poll = 0.0
    backoff_until = 0.0
    hand_over = False
    transport_stopped = False
    while running:
        now = time.time()
        if now - last_heartbeat >= HEARTBEAT_S:
            if not settings.enabled_flag.exists():
                log("host disabled; exiting")
                break
            try:
                transport.update_computer()
                last_heartbeat = now
            except Exception as e:  # noqa: BLE001
                log(f"heartbeat failed: {e}", err=True)

        if agent == "claude" and now - last_reconcile >= daemon.SUBAGENT_RECONCILE_S:
            # As in a terminal session: an idle session has no hook to do it.
            last_reconcile = now
            recheck_background_agents(settings, transport, project_id)

        if transport.delete_requested.is_set():
            # The phone removed this session and the relay wiped its rows: end the agent and
            # leave quietly. Writing a status now would recreate what the user deleted.
            log("session deleted from the phone; ending the agent and exiting")
            session.agent_proc.end()
            appsessions.remove(settings, project_id)
            update_subagents(settings, project_id, clear=True)
            try:
                transport.delete_local_log()
                transport.delete_local_mirror()
            except Exception as e:  # noqa: BLE001
                log(f"could not delete the local log: {e}", err=True)
            session.finished = True
            break

        record = appsessions.read(settings, project_id)
        if record is None or record.get("stopped"):
            # `aaw stop`, or a stop from the phone through the supervisor.
            log("the session was stopped; ending the agent")
            session.stop()
            break
        if record.get("restart") and session.may_hand_over(record):
            # The engine was updated, and no turn runs.
            if compat.WINDOWS:
                log("restarting for the updated engine, now that the agent is not working")
                hand_over = True
                break
            if session.become_next_daemon() == "failed":  # it does not return when it works
                hand_over = transport_stopped = True
                break

        try:
            session.tick()
        except Exception as e:  # noqa: BLE001 - the loop must survive any single tick
            log(f"tick error: {e}", err=True)
        if session.finished:
            break

        if now - last_cmd_poll >= COMMAND_POLL_S and now >= backoff_until:
            last_cmd_poll = now
            try:
                daemon.collect_peer_requests(settings, project_id)
                for cmd in transport.poll_commands():  # execute, then mark done (at-least-once)
                    try:
                        notice = daemon.stale_notice(cmd)
                        if notice:
                            log(f"stale command {str(cmd.get('id'))[:8]} dropped with a feed notice")
                            transport.write_notification(notice, level="error")
                            transport.mark_command_done(cmd.get("id"), ok=False)
                            continue
                        session.handle_command(cmd)
                        transport.mark_command_done(cmd.get("id"), ok=True)
                    except Exception as e:  # noqa: BLE001
                        log(f"command handler error for {str(cmd.get('id'))[:8]}: {e}", err=True)
                        transport.mark_command_done(cmd.get("id"), ok=False)
                backoff_until = 0.0
            except Exception as e:  # noqa: BLE001
                log(f"command poll error: {e}; retrying in 30 s", err=True)
                backoff_until = now + 30
            if session.finished:
                break

        time.sleep(LOOP_SLEEP_S)

    if not session.finished:
        # Told to go (an engine restart, the host turned off): the agent ends with this
        # daemon and the record stays, so the next daemon continues the conversation.
        log("daemon ending; the agent ends with it and resumes with the next daemon")
        busy = session.busy
        if busy:
            log("the agent was working: its turn is cut off", err=True)
            session.say_cut_off()
        session.agent_proc.end(CUT_OFF_GRACE_S if busy else STOP_GRACE_S)
    if not transport_stopped:
        try:
            transport.update_computer(status="offline")
        except Exception as e:  # noqa: BLE001
            log(f"could not update the stop status: {e}", err=True)
        transport.stop()
    if hand_over:
        from aaw_core.host import sessions
        try:
            sessions.spawn_daemon(settings, project_dir, project_id, agent)
        except OSError as e:  # the supervisor starts one for a session that has none
            log(f"could not start the next daemon: {e}", err=True)
    return 0


class AppSession:
    def __init__(self, settings: Settings, transport: RelayTransport, project_dir: Path, agent: str,
                 project_id: str):
        self.settings = settings
        self.transport = transport
        self.project_dir = project_dir
        self.agent = agent
        self.project_id = project_id
        self.agent_proc: AgentProcess = None  # type: ignore[assignment]  # set by start_agent
        self.requests: deque[PendingRequest] = deque()
        self.current: PendingRequest | None = None
        # 0.1.30, `/model`: what the agent offers (from its answer to `initialize`), the
        # card that asks which one, and the changes asked of the agent and not yet answered.
        self.models: list[dict] = []
        # 0.1.32: a slash command sent as a prompt (/context, /usage, /clear, /compact).
        # The agent answers it itself, and its Stop hook does not run, so the answer is
        # written to the conversation from the turn's result.
        self.local_command: str | None = None
        self.model_card: str | None = None
        self.model_asked: dict[str, dict] = {}
        self.finished = False  # the session is over: stopped, or its agent ended
        self.retried_fresh = False
        # A trim of the conversation file the user asked for (aaw_core.transcript): said,
        # then cut and since once the agent was started on the new conversation.
        self.trim: dict = {}
        self.archiving = None  # the thread that puts the old file away
        # Is the agent working? A prompt handed over waits to be announced (the agent says
        # `system/init` when it takes one up); a turn runs from there to its `result`.
        self.prompts_waiting = 0
        self.in_turn = False
        self.last_turn_event = 0.0  # the last prompt handed over or turn finished
        self.marked_working = False
        # What the agent runs in the background (its `background_tasks_changed`): a build,
        # a dev server. They end with the agent.
        self.background: list[dict] = []
        self.said_waiting = False
        # The turn's answer reaches the phones through the Stop hook; if the hook could not
        # (cancelled on a sleeping Mac, 2026-12-15), the daemon writes it from `result`.
        self.answer_watch = answer_backstop.TurnWatch()

    # ── is the agent working ───────────────────────────────────────────────

    @property
    def busy(self) -> bool:
        """True while a turn runs, a prompt waits for its turn, or a card is open."""
        if self.in_turn or self.current is not None or self.requests:
            return True
        return self.prompts_waiting > 0 and time.time() - self.last_turn_event < UNANNOUNCED_PROMPT_S

    def mark_working(self) -> None:
        """Keep the record's `working` in step: the supervisor reads it before it replaces
        this daemon, and the next daemon reads it to learn that a turn was cut off."""
        busy = self.busy
        if busy != self.marked_working:
            self.marked_working = busy
            appsessions.write(self.settings, self.project_id, working=int(time.time()) if busy else 0)

    def may_hand_over(self, record: dict) -> bool:
        """An engine update asks this daemon to go. Not in a turn, not with a card open or an
        answer still to be written; and on Windows, where the agent ends with the daemon,
        not while the agent has work in the background, for BACKGROUND_WAIT_S at most."""
        if self.busy or self.model_card or self.model_asked or self.answer_watch.due is not None:
            return False
        if self.trim or (self.archiving is not None and self.archiving.is_alive()):
            return False  # a trim in hand would be forgotten, a copy under way cut short
        if compat.WINDOWS and self.background:
            if time.time() - float(record.get("restart_at") or 0) < BACKGROUND_WAIT_S:
                if not self.said_waiting:
                    self.said_waiting = True
                    log(f"an engine update waits for {len(self.background)} background task(s) of the agent")
                return False
            log("the agent's background work ran for a day: the engine update ends it", err=True)
        return True

    def become_next_daemon(self) -> str:
        """macOS and Linux: this process becomes the updated engine's daemon (`exec`), and
        the agent stays its child. Does not return when it works. "later": the agent took
        up work meanwhile, and the wish stays. "failed": the exec did not happen and the
        relay is closed, so the daemon ends and starts its successor the old way."""
        proc = self.agent_proc
        with proc.read_lock:  # the readers take nothing more from the pipes
            for msg in proc.drain():
                self.on_message(msg)
            self.mark_working()
            if self.finished or not proc.alive or not self.may_hand_over({}):
                return "later"
            log(f"the engine was updated: becoming its daemon; the agent (pid {proc.proc.pid}) stays as it is")
            state = {**proc.handed_over(), "models": self.models, "background": self.background}
            self.transport.stop()
            argv = [sys.executable] + [a for a in sys.orig_argv[1:] if a != "--new-agent"]
            os.environ[ADOPT_ENV] = json.dumps(state)
            sys.stdout.flush()
            sys.stderr.flush()
            try:
                os.execv(sys.executable, argv)
            except OSError as e:
                os.environ.pop(ADOPT_ENV, None)
                log(f"could not become the next daemon ({e}); starting it instead", err=True)
                return "failed"
        return "failed"  # not reached

    def adopt_agent(self, state: dict | None) -> bool:
        """Go on with the agent of the daemon this one was before its exec."""
        if not state:
            return False
        try:
            self.agent_proc = AgentProcess(self.project_dir, self.project_id, self.agent, adopt=state)
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"the agent handed over could not be taken ({e}); starting it again", err=True)
            return False
        self.models = [m for m in state.get("models") or [] if isinstance(m, dict)]
        self.background = [t for t in state.get("background") or [] if isinstance(t, dict)]
        log(f"took over the agent (pid {self.agent_proc.proc.pid}) from the daemon before the engine update")
        return True

    def say_cut_off(self) -> None:
        try:
            self.transport.write_notification(CUT_OFF, level="error")
            self.transport.set_project_status("idle", pending_question_id="")
        except Exception as e:  # noqa: BLE001
            log(f"could not say that the turn was cut off: {e}", err=True)
        self.marked_working = False
        appsessions.write(self.settings, self.project_id, working=0)

    # ── the agent's process ────────────────────────────────────────────────

    def start_agent(self, conversation: str | None) -> bool:
        try:
            self.agent_proc = AgentProcess(
                self.project_dir, self.project_id, self.agent, resume=conversation,
                continue_last=conversation is None and tmux.resumes_conversation(self.agent, self.project_dir))
        except (OSError, ValueError) as e:
            log(f"could not start the agent: {e}", err=True)
            return False
        log(f"agent started (pid {self.agent_proc.proc.pid})"
            + (f", resuming conversation {conversation[:8]}" if conversation else ""))
        return True

    def ended(self, why: str) -> None:
        """The agent is gone and nobody asked for it: say so, and the session is stopped."""
        tail = " ".join(self.agent_proc.stderr_tail)[-300:] if self.agent_proc else ""
        log(f"the agent {why}" + (f": {tail}" if tail else ""), err=True)
        self._write_stopped(notice=f"Claude Code {why}." + (f" {tail}" if tail else "")
                            + " Start the session again to continue.")

    def stop(self) -> None:
        """A stop the user asked for."""
        if self.agent_proc and self.agent_proc.alive:
            self.agent_proc.end()
        self._write_stopped()

    def _write_stopped(self, notice: str | None = None) -> None:
        self.finished = True
        appsessions.mark_stopped(self.settings, self.project_id)
        try:
            update_subagents(self.settings, self.project_id, clear=True)
            if notice:
                self.transport.write_notification(notice, level="error")
            self.transport.set_project_status("stopped", pending_question_id="")
            self.transport.update_project(background_agents=[])
        except Exception as e:  # noqa: BLE001
            log(f"could not write the stopped status: {e}", err=True)

    # ── one pass of the loop ───────────────────────────────────────────────

    def tick(self) -> None:
        for msg in self.agent_proc.drain():
            self.on_message(msg)
            if self.finished:
                return
        self.answer_watch.check(self.transport, self.agent, log, settings=self.settings)
        if self.current is None and self.requests:
            self.current = self.requests.popleft()
            self.ask(self.current)
        if self.current is not None and self.current.event_id:
            answer = self.transport.poll_perm_answer_once(self.current.event_id)
            if answer is not None:
                self.answered(self.current, answer)
        elif self.model_card:
            answer = self.transport.poll_perm_answer_once(self.model_card)
            if answer is not None:
                self.model_answered(answer)
        self.trim_step()
        self.mark_working()

    def on_message(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "_eof":
            self.on_agent_exit()
        elif kind == "system" and msg.get("subtype") == "init":
            self.agent_proc.ready = True
            if self.prompts_waiting:  # it takes up a prompt (it also says init when it starts)
                self.prompts_waiting -= 1
                self.in_turn = True
            conversation = str(msg.get("session_id") or "")
            if conversation:
                appsessions.write(self.settings, self.project_id, conversation=conversation)
            cut = self.trim.get("cut")
            if cut is not None and conversation == cut.conversation:
                self.trim_done(cut)
        elif kind == "system" and msg.get("subtype") == "background_tasks_changed":
            tasks = msg.get("tasks")
            self.background = [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
            self.said_waiting = False
        elif kind == "control_request":
            request = msg.get("request") or {}
            if request.get("subtype") == "can_use_tool":
                self.requests.append(PendingRequest(msg))
            else:
                # Nothing this host offers (a hook or MCP callback): say so, or the agent waits.
                self.agent_proc.refuse(msg.get("request_id") or "", f"unsupported request: {request.get('subtype')}")
        elif kind == "control_response":
            self.on_control_response(msg.get("response") or {})
        elif kind == "control_cancel_request":
            self.cancel(str(msg.get("request_id") or ""))
        elif kind == "result":
            self.in_turn = False
            self.last_turn_event = time.time()
            if self.current is None and not self.requests:
                # The turn is over. The Stop hook has written the answer and its summary;
                # the status is written here too, for a turn whose hook did not run.
                was_local = self.local_command is not None
                self.command_answered(str(msg.get("result") or ""))
                if not was_local and not msg.get("is_error") and msg.get("subtype", "success") == "success":
                    self.answer_watch.turn_ended(answer_backstop.APP_HOOK_GRACE_S, str(msg.get("result") or ""))
                self.transport.set_project_status("idle")

    def on_agent_exit(self) -> None:
        code = self.agent_proc.proc.wait()
        cut = self.trim.get("cut")
        if cut is not None:
            # It ended on the trimmed conversation before saying a word: back to the old
            # file, which was not touched.
            self.trim = {}
            log(f"trim: the agent ended on the new conversation (exit {code}); back to the old file", err=True)
            transcript.discard(cut)
            appsessions.write(self.settings, self.project_id, conversation=cut.old_conversation)
            if self.start_agent(cut.old_conversation):
                self.transport.set_project_status("idle", pending_question_id="")
                self.transport.write_notification(transcript.FAILED_NOTICE, level="error")
                return
        if self.agent_proc.resumed and not self.agent_proc.ready and not self.retried_fresh:
            # It ended before saying a word: the conversation could not be opened (its
            # file is gone). A fresh one, once.
            self.retried_fresh = True
            log(f"the agent could not resume its conversation (exit {code}); starting a fresh one")
            appsessions.write(self.settings, self.project_id, conversation="")
            if self.start_agent(None):
                return
        self.ended(f"ended (exit {code})")

    # ── questions ──────────────────────────────────────────────────────────

    def ask(self, pending: PendingRequest) -> None:
        if pending.is_question:
            q = pending.next_question()
            if q is None:
                self.close(pending, {"behavior": "allow",
                                     "updatedInput": {**pending.input, "answers": pending.answers}})
                return
            pending.options = [str(o.get("label") or "") for o in (q.get("options") or []) if isinstance(o, dict)]
            pending.event_id = self._card(str(q.get("question") or ""), pending.options, "choice",
                                          str(q.get("header") or "Claude Code question"))
            return
        if own_command(pending.request) or self._auto_approve():
            log(f"allowed without asking: {pending.request.get('tool_name')}")
            self.agent_proc.respond(pending.request_id, {"behavior": "allow", "updatedInput": pending.input})
            self.current = None
            return
        pending.options = list(PERMISSION_OPTIONS)
        pending.event_id = self._card(describe_tool(pending.request), pending.options, "permission",
                                      "Claude Code permission prompt")

    def _card(self, question: str, options: list[str], kind: str, context: str) -> str:
        event_id = self.transport.write_event("question", {"question": question, "options": options, "kind": kind,
                                                           "context": context, "agent": self.agent})
        self.transport.set_project_status("waiting", pending_question_id=event_id)
        return event_id

    def _auto_approve(self) -> bool:
        from aaw_core import daemon
        return bool(daemon.project_doc(self.transport).get("auto_approve"))

    def answered(self, pending: PendingRequest, answer: str) -> None:
        set_mobile_mode(self.settings)
        if pending.is_question:
            q = pending.next_question() or {}
            # A choice by its label; anything else is the user's own words, which the
            # agent takes as the answer too.
            pending.answers[str(q.get("question") or "")] = pick_option(answer, pending.options) or answer
            pending.event_id = None
            log(f"question answered: {answer!r}")
            self.ask(pending)  # the next question of this request, or the reply
            if self.current is pending and pending.event_id is None:
                self.current = None
            return
        choice = pick_option(answer, pending.options)
        if choice in ("Yes", "Yes for this session"):
            body = {"behavior": "allow", "updatedInput": pending.input}
            if choice == "Yes for this session":
                self.transport.update_project(auto_approve=True)
        else:
            body = {"behavior": "deny", "message": DENIED if choice == "No" else answer}
        log(f"permission answered {answer!r}: {body['behavior']}")
        self.close(pending, body)

    def close(self, pending: PendingRequest, body: dict) -> None:
        self.agent_proc.respond(pending.request_id, body)
        self.transport.set_project_status("running", pending_question_id="")
        if self.current is pending:
            self.current = None

    def cancel(self, request_id: str) -> None:
        """The agent took a request back (an interrupt, a timeout of its own)."""
        self.requests = deque(r for r in self.requests if r.request_id != request_id)
        if self.current is not None and self.current.request_id == request_id:
            self.current = None
            self.transport.set_project_status("running", pending_question_id="")
            log("the agent withdrew its request; the card is closed")

    # ── the model ──────────────────────────────────────────────────────────

    def on_control_response(self, response: dict) -> None:
        """The agent's answer to a request of ours: the models it offers (in its answer to
        `initialize`), or whether it took a model change."""
        body = response.get("response") if isinstance(response.get("response"), dict) else {}
        if isinstance(body.get("models"), list):
            self.models = [m for m in body["models"] if isinstance(m, dict) and m.get("value")]
        asked = self.model_asked.pop(str(response.get("request_id") or ""), None)
        if asked is None:
            return
        if response.get("subtype") == "success":
            resolved = str(asked.get("resolvedModel") or body.get("model") or asked.get("value") or "")
            self.transport.update_project(model=resolved)
            self.transport.write_notification(f"Model: {asked.get('displayName') or resolved}. It applies from the next prompt.",
                                              level="info")
            log(f"/model: now {resolved}")
        else:
            self.transport.write_notification(f"The model was not changed: {response.get('error') or 'the agent refused it'}",
                                              level="error")

    def model_choices(self) -> list[dict]:
        """The models to offer on a card: the current ones, not the long tail of old versions."""
        return [m for m in self.models if not m.get("overflow")] or self.models

    def find_model(self, name: str) -> dict | None:
        """A model by what a person may call it: its alias, its name on the card, or its id."""
        wanted = name.strip().lower()
        for m in self.models:
            if wanted in (str(m.get("value") or "").lower(), str(m.get("displayName") or "").lower(),
                          str(m.get("resolvedModel") or "").lower()):
                return m
        return None

    def change_model(self, name: str) -> None:
        """`/model` asks which one on a card; `/model <name>` changes to it."""
        if not name:
            choices = self.model_choices()
            if not choices:
                self.transport.write_notification("Claude Code has not said yet which models it offers. Try again in a moment.",
                                                  level="info")
                return
            if self.current is not None:
                self.transport.write_notification("Answer the open question first, then change the model.", level="info")
                return
            options = [str(m.get("displayName") or m.get("value")) for m in choices]
            self.model_card = self._card("Which model should Claude Code use?", options, "choice", "Claude Code model")
            return
        # A name the agent did not list is passed on as it is: the agent says if it is none.
        model = self.find_model(name) or {"value": name, "displayName": name}
        request_id = self.agent_proc.set_model(str(model["value"]))
        if request_id is None:
            self.transport.write_notification("Claude Code is no longer running. Restart the session to continue.",
                                              level="error")
            return
        self.model_asked[request_id] = model

    def model_answered(self, answer: str) -> None:
        options = [str(m.get("displayName") or m.get("value")) for m in self.model_choices()]
        self.model_card = None
        self.transport.set_project_status("running" if self.current is not None else "idle", pending_question_id="")
        choice = pick_option(answer, options) or answer
        self.change_model(choice)

    # ── commands from the phone ────────────────────────────────────────────

    def handle_command(self, cmd: dict) -> None:
        payload = cmd.get("payload") or {}
        command = payload.get("command", "")
        args = (payload.get("args") or "").strip()
        if from_phone(payload):
            set_mobile_mode(self.settings)
        if command == "stop" or (command == "text" and args == "/stop"):
            self.stop()
        elif command == "restart" or (command == "text" and args.startswith("/restart")):
            self.restart()
        elif command == "status" or (command == "text" and args == "/status"):
            state = "running" if self.agent_proc.alive else "not running"
            self.transport.write_event("message", {"role": "assistant",
                                                   "content": f"Session '{self.project_id}' is {state}."})
        elif command == "text" and args == "/interrupt":
            # The turn ends where it is and the session stays usable. A card that was open
            # is taken back by the agent itself (control_cancel_request).
            log("/interrupt: asking the agent to stop its turn")
            if not self.agent_proc.interrupt():
                self.transport.write_notification("Claude Code is no longer running. Restart the session to continue.",
                                                  level="error")
        elif command == "text" and args == "/trim":
            self.trim_wanted()
        elif command == "text" and (args == "/model" or args.startswith("/model ")):
            self.change_model(args[len("/model"):].strip())
        elif command in ("text", "btw", "prompt") and args:
            self.deliver(args, cmd)

    def command_answered(self, result: str) -> None:
        """The answer to a slash command, into the conversation, once."""
        command, self.local_command = self.local_command, None
        if not command or not result.strip():
            return
        from aaw_core.host import detect
        log_path = self.settings.sessions_dir / f"{self.project_id}.jsonl"
        if result.strip() == detect.last_logged_assistant_message(log_path).strip():
            return  # a hook wrote it already
        self.transport.write_event("message", {"role": "assistant", "content": result, "agent": self.agent})
        log(f"{command}: its answer written ({len(result)} chars)")

    def deliver(self, text: str, cmd: dict) -> None:
        self.answer_watch.check(self.transport, self.agent, log, now=True, settings=self.settings)  # the last turn first
        sender = self.transport.sender_of(cmd)
        typed = typed_for(text, sender)
        payload = {"role": "user", "content": text, "agent": self.agent, **(sender or {})}
        if cmd.get("id"):
            payload["command_id"] = cmd["id"]
        # The agent's prompt hook reports the same prompt and may be first: it writes this entry.
        self.transport.expect_typed(typed, payload)
        if not self.agent_proc.prompt(typed):
            self.transport.expect_typed(typed, None)
            log(f"prompt NOT delivered, the agent's input is closed: {text[:60]!r}", err=True)
            self.transport.write_notification("Claude Code is no longer running. Restart the session to continue.",
                                              level="error")
            return
        self.prompts_waiting += 1
        self.last_turn_event = time.time()
        self.transport.write_event("message", payload, via="daemon", typed=typed)
        self.transport.set_project_status("running")
        self.local_command = text.split()[0] if text.startswith("/") and len(text) > 1 else None

    # ── trimming the conversation file ─────────────────────────────────────

    def trim_wanted(self) -> None:
        if self.trim:
            self.transport.write_notification("The conversation file is already being trimmed.", level="info")
            return
        self.trim = {"said": False}

    @property
    def quiet_for_a_trim(self) -> bool:
        """Nothing is running that ending the agent would cut off."""
        if self.busy or self.model_card or self.model_asked or self.answer_watch.due is not None:
            return False
        return not self.background and not update_subagents(self.settings, self.project_id)

    def trim_step(self) -> None:
        """One look at the trim in hand, every tick: wait for a quiet moment, write the
        new conversation, start the agent on it. Its first word (`init`, with the new
        conversation's id) ends the trim in trim_done; its exit before that, in
        on_agent_exit, puts the session back on the old file."""
        if not self.trim:
            return
        cut = self.trim.get("cut")
        if cut is not None:
            if time.time() - self.trim["since"] > transcript.CONFIRM_S:
                self.trim = {}
                log("trim: the agent did not confirm the new conversation; both files are kept", err=True)
                self.transport.write_notification(transcript.UNCONFIRMED_NOTICE, level="warning")
            return
        if not self.quiet_for_a_trim:
            if not self.trim["said"]:
                self.trim["said"] = True
                self.transport.write_notification(transcript.QUEUED_NOTICE, level="info")
                log("trim: the agent is busy; waiting for it to be idle")
            return
        cut, problem = transcript.prepare(self.settings, self.project_id, self.agent, "Claude Code")
        if cut is None:
            self.trim = {}
            self.transport.write_notification(problem, level="info")
            log(f"trim: not done: {problem}")
            return
        log(f"trim: conversation {cut.old_conversation[:8]} cut to {cut.path.stat().st_size} bytes "
            f"as {cut.conversation[:8]}; starting the agent on it")
        self.trim.update(cut=cut, since=time.time())
        self.agent_proc.end()
        self.agent_proc.drain()
        self.requests.clear()
        self.current = None
        self.prompts_waiting, self.in_turn = 0, False
        if not self.start_agent(cut.conversation):
            self.trim = {}
            transcript.discard(cut)
            if not self.start_agent(cut.old_conversation):
                self.ended("could not be restarted")
                return
            self.transport.write_notification(transcript.FAILED_NOTICE, level="error")

    def trim_done(self, cut) -> None:
        self.trim = {}
        self.transport.set_project_status("idle", pending_question_id="")
        self.archiving = transcript.finish(self.settings, self.transport, self.project_id, cut, log)

    def restart(self) -> None:
        """End the agent and start it again in the same conversation."""
        record = appsessions.read(self.settings, self.project_id) or {}
        log("/restart: ending the agent")
        self.agent_proc.end()
        self.agent_proc.drain()
        self.requests.clear()
        self.current = None
        self.prompts_waiting, self.in_turn = 0, False
        update_subagents(self.settings, self.project_id, clear=True)
        conversation = str(record.get("conversation") or "") or None
        if not self.start_agent(conversation):
            self.ended("could not be restarted")
            return
        self.transport.set_project_status("idle", pending_question_id="")
        self.transport.update_project(background_agents=[])
        # With no terminal to redraw, nothing else shows that the restart happened.
        self.transport.write_notification(
            "Claude Code was started again. " + ("It continues this conversation." if conversation
                                                 else "This is a new conversation."), level="info")
