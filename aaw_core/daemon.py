"""The session daemon: one per bridged agent session.

It keeps the relay socket, watches the agent's tmux pane for prompts and idle
states, forwards questions to the phone and types the answers back, and executes
commands from the phone (text, /restart, /stop, /status, /usage, /interrupt, /trim), including
scheduled prompts once their time comes.

    python -m aaw_core.daemon --project-dir PATH [--project-id ID] [--agent NAME]

The project id is the session identity (the feed's project id, the tmux name minus
"aaw-", the log file stem). It defaults to the folder basename; a parallel session on
the same folder is just a second id ("<base>-codex") passed explicitly. Nothing here
derives an id.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from aaw_core import __version__, answer_backstop, compat, transcript
from aaw_core.config import Settings, load_settings
from aaw_core.hooks import on_stop_claude
from aaw_core.hooks.common import (
    NO_KEY_MESSAGE,
    from_phone,
    is_mobile_mode,
    prompted_at,
    read_key,
    set_mobile_mode,
    tmux_session,
)
from aaw_core.hooks.on_stop_cursor import response_from_transcript as cursor_response_from_transcript
from aaw_core.hooks.on_stop_cursor import session_id_of as cursor_session_id_of
from aaw_core.hooks.on_stop_cursor import session_model as cursor_session_model
from aaw_core.hooks.on_subagent import reconcile_subagents, update_subagents
from aaw_core.host import claude_history, detect, tmux, usage
from aaw_core.host.identity import load_identity
from aaw_core.transport.base import typed_for
from aaw_core.transport.relay import RelayTransport

UNDELIVERED_NOTICE = "Your message did not reach the session. Please send it again."
# The same on a computer that is very busy: the text may be drawn late and go after all
# (2026-12-09: a prompt sent again on the first notice went twice, as one).
BUSY_UNDELIVERED_NOTICE = ("This computer is very busy, and your message may not have reached the session. "
                           "Look at the session before you send it again.")
LATE_NOTICE = "Your message reached the session after all: this computer was slow."
# The agent exited or was killed and its pane is still open (tmux.agent_gone).
AGENT_GONE_CHECK_S = 2.0
AGENT_GONE_STREAK = 3  # checks in a row before the session is called stopped
# A command that waited longer than this (sent while the session was stopped, delivered
# by the relay's replay on the next start) is dropped with a feed notice instead of
# surprising a session that has long moved on. Scheduled prompts age from deliver_at.
STALE_COMMAND_S = 30 * 60
COMMAND_POLL_S = 2.0
HEARTBEAT_S = 30.0
SUBAGENT_RECONCILE_S = 60.0  # a background agent that died without a SubagentStop clears within this
LOOP_SLEEP_S = 0.5  # short, so a prompt reaches the phone before the user answers it on the desktop


class TimedLog:
    """The daemon's output with the time before each line, as supervisor.log has it: a
    36 second delay of a /compact could not be traced, because no line said when it was
    written. A wrapper around the stream, so the lines of host/tmux.py get the time too."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.at_line_start = True

    def write(self, text: str) -> int:
        out = []
        for part in text.splitlines(keepends=True):
            if self.at_line_start:
                out.append(f"[{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}] ")
            out.append(part)
            self.at_line_start = part.endswith("\n")
        self.stream.write("".join(out))
        return len(text)

    def __getattr__(self, name: str):
        return getattr(self.stream, name)


def log(msg: str, *, err: bool = False) -> None:
    print(f"[daemon] {msg}", file=sys.stderr if err else sys.stdout, flush=True)


def trust_answer_keys(pane: str, agent: str, dialog_hash: str | None, answer: str) -> list[str]:
    """The keys for a phone's answer to a trust dialog, from the dialog as the screen shows
    it now: the keys worked out when the card went out moved from where the cursor was then,
    so a cursor moved on the Mac meanwhile chose another row, "Trust parent folder" for
    "Trust folder" (review, 2026-12-06). [] when the dialog is gone or is another one. An
    answer that is no option chooses the last, the safe "no"."""
    trust = detect.detect_trust_dialog(pane, agent)
    if not trust or trust["hash"] != dialog_hash:
        return []
    keys = trust["keys"].get(answer)
    if keys is None:
        keys = list(trust["keys"].values())[-1]
    return keys


def hook_card_waiting(transport: RelayTransport) -> bool:
    """A card is waiting on the phone that this daemon did not post (a hook's)."""
    return bool(project_doc(transport).get("pending_question_id"))


def retire_card(transport: RelayTransport, question_id: str | None) -> None:
    """The card this daemon posted is over: clear it, unless a newer card (a hook's) took
    its place meanwhile; clearing that one too left the agent waiting with no card on the
    phone (review, 2026-12-06). An unreadable project clears it, as before."""
    current = project_doc(transport).get("pending_question_id")
    if current and question_id and current != question_id:
        transport.set_project_status("running")
        log(f"a newer card ({str(current)[:8]}) waits; it stays")
        return
    transport.set_project_status("running", pending_question_id="")


def build_transport(settings: Settings, project_id: str) -> RelayTransport | None:
    if not settings.relay_url:
        log("no relay configured (set AAW_RELAY_URL); cannot bridge this session", err=True)
        return None
    ident = load_identity(settings)
    if ident is None:
        log("this host is not set up yet; run `aaw link` first", err=True)
        return None
    if read_key(settings) is None:
        log(NO_KEY_MESSAGE.format(path=settings.session_key_file), err=True)
        return None
    # The supervisor owns the computer's name in its document; a daemon's heartbeat carries
    # only last_seen and status.
    link = None
    if settings.hub:
        # The supervisor holds the computer's one socket: this daemon sends and receives
        # through it. With no supervisor forwarding it opens its own, as before 0.1.41,
        # and it does so later too if the supervisor goes away (RelayTransport._hub_main).
        from aaw_core.transport import hub
        beat = hub.usable(settings.state_dir)
        if beat is not None:
            try:
                link = hub.HubLink(settings.state_dir, project_id, port=int(beat.get("port") or 0))
            except OSError as e:
                log(f"the supervisor's connection cannot be used ({e}); opening this session's own")
    return RelayTransport(relay_url=settings.relay_url, token=ident.token, computer_id=ident.computer_id,
                          project_id=project_id, sessions_dir=settings.sessions_dir,
                          computer_name=ident.computer_name, enc_key=read_key(settings),
                          announces_name=False, hub=link).start()


NO_TURN_AFTER_S = 3.0


def turn_never_started(prompted: float, idle_written_at: float, now: float) -> bool:
    """The prompt hook wrote "running" after this daemon's last "idle", and the agent has
    sat at its input prompt ever since: what was submitted ran no turn (a command of the
    agent's own), so no Stop hook will write "idle". The caller is in an unbroken idle
    stretch; a turn that does start shows on the pane well within the wait."""
    return prompted > idle_written_at and now - prompted >= NO_TURN_AFTER_S


def project_doc(transport: RelayTransport) -> dict:
    """The project document, or {} when the relay cannot be reached in time."""
    try:
        return transport.get_project()
    except Exception as e:  # noqa: BLE001 - a failed read must never stop the loop
        log(f"project read failed: {e}", err=True)
        return {}


# ── commands from the phone ─────────────────────────────────────────────────


def collect_peer_requests(settings: Settings, project_id: str) -> None:
    """A sandboxed agent's `aaw tell` or `aaw know add` cannot start its own worker: it
    leaves the request in the outbox, and this session's daemon carries it on."""
    try:
        from aaw_core.host import peers
        taken = peers.collect_outbox(settings, project_id)
        if taken:
            log(f"peers: took {taken} request(s) from the outbox")
    except Exception as e:  # noqa: BLE001 - never the daemon's problem
        log(f"peers: outbox check failed: {e}", err=True)


def return_owed_answer(settings: Settings, project_id: str, agent: str, response: str) -> None:
    """A turn's answer captured here, not by the Stop hook (Gemini's and Cursor's hooks can
    stay silent): if that turn answered another agent's message, the answer goes back to it."""
    from aaw_core.hooks.common import open_transport
    from aaw_core.host import peers
    done = peers.return_answer(settings, project_id, agent, response, open_transport)
    if done:
        log(f"peers: {done}")


def stale_notice(cmd: dict, now_s: float | None = None) -> str | None:
    """The feed message for a command that waited too long to deliver, or None while it
    is fresh. Age counts from deliver_at for a scheduled prompt (its send time is the
    moment it was due, however long ago it was queued), else from the command's ts."""
    due_ms = cmd.get("deliver_at") or cmd.get("ts") or 0
    age_s = (now_s if now_s is not None else time.time()) - due_ms / 1000
    if not due_ms or age_s <= STALE_COMMAND_S:
        return None
    text = ((cmd.get("payload") or {}).get("args") or "").strip()
    name = f' "{text[:60]}"' if text else ""
    hours = age_s / 3600
    waited = f"{int(hours)}h" if hours >= 1 else f"{int(age_s / 60)}m"
    return (f"Not delivered: the prompt{name} arrived {waited} ago while the session "
            "was stopped and has expired. Send it again if you still want it.")


def forward_text(transport: RelayTransport, session: str, agent: str, text: str,
                 turn_watch: dict | None = None, command_id: str | None = None,
                 sender: dict | None = None) -> bool:
    """Type a message into the agent and echo it to the feed once it was actually
    delivered; otherwise say so, so the user resends instead of waiting. The echo names
    the command it delivered, so a phone can match its own prompt to the echo by id
    instead of by text (two prompts saying "continue" are two rows, not one).

    ``sender`` is the guest who wrote it in a shared session (``transport.sender_of``),
    empty for the owner. The agent reads a guest's prompt behind "[from guest Anna]";
    the feed shows the text as written, with the sender next to it. True when delivered."""
    typed = typed_for(text, sender)
    payload = {"role": "user", "content": text, "agent": agent, **(sender or {})}
    if command_id:
        payload["command_id"] = command_id
    # The last turn's answer is settled before a new prompt makes it the older one.
    _answer_watch.check(transport, agent, log, now=True)
    deliver_late(transport, session)  # an earlier prompt still in the input goes first, alone
    # The agent's prompt hook reports the same prompt and may be first: it writes this entry.
    transport.expect_typed(typed, payload)
    typed_at_ms = int(time.time() * 1000)
    if tmux.send_text(typed, session, agent) and claude_took(agent, typed, typed_at_ms):
        transport.write_event("message", payload, via="daemon", typed=typed)
        if turn_watch is not None:
            # Watched by the main loop: a prompt the agent refuses without starting a
            # turn (out of usage credits) must reach the phone as an error.
            turn_watch["text"], turn_watch["ts"] = typed, time.monotonic()
        return True
    transport.expect_typed(typed, None)
    _late[session] = (typed, payload)  # tmux.late_text looks for it a while longer
    log(f"message NOT delivered: {text[:60]!r}", err=True)
    return False


_late: dict[str, tuple[str, dict]] = {}  # session -> the prompt reported as not delivered
# session -> when a slash command of the agent's own was typed for an app or a phone. What
# it opens on the agent's screen belongs to whoever sent it: a menu becomes a card also with
# mobile mode off (until 0.1.46 only mobile mode sent one, and since 0.1.44 nothing switches
# it on by itself: `/model` from a desktop app showed nothing), and a screen no reader
# knows becomes a plain card (detect.unread_screen).
_command_typed: dict[str, float] = {}
COMMAND_MENU_WINDOW_S = 60.0   # a menu that opens this long after the command is its menu
UNREAD_SCREEN_AFTER_S = 4.0    # a reader had this long to know the screen, a turn to start
UNREAD_SCREEN_WINDOW_S = 45.0  # after that the command is over, whatever the screen shows
# Claude's answers reach the phones through its Stop hook; one the hook could not deliver
# (cancelled on a sleeping Mac, 2026-12-15) is written by the daemon (answer_backstop).
_answer_watch = answer_backstop.TurnWatch()

# How long Claude may take to record a typed prompt in its history (it does at once; a
# computer that is asleep with its lid closed or very busy is given longer).
TAKEN_WAIT_S = 10.0
TAKEN_WAIT_BUSY_S = 45.0
_history_works = False  # Claude's history confirmed a prompt of this daemon at least once


def claude_took(agent: str, typed: str, typed_at_ms: int) -> bool:
    """After the input emptied on Enter: did Claude take the prompt? An empty input is not
    proof (2026-12-14, the articles session: an idle Claude showed an empty input and the
    prompt was in neither its transcript nor its history). Claude records every prompt it
    accepts in its history at once, so the history is waited for.

    True for the other agents, and whenever the history cannot tell: no history file, or
    no prompt of this daemon confirmed by it yet (a Claude that keeps none must not make
    every prompt look lost)."""
    global _history_works
    if agent != "claude":
        return True
    wait = TAKEN_WAIT_BUSY_S if tmux.computer_is_busy() else TAKEN_WAIT_S
    deadline = time.monotonic() + wait
    while True:
        seen = claude_history.prompt_recorded(typed, typed_at_ms)
        if seen is None:
            return True
        if seen:
            _history_works = True
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.3)
    if not _history_works:
        log(f"Claude's history does not show the prompt after {int(wait)} s; it has confirmed none "
            "of this session's prompts yet, so the prompt counts as delivered")
        return True
    log(f"Claude did not take the prompt: the input emptied, but its history does not show it after "
        f"{int(wait)} s: {typed[:60]!r}", err=True)
    return False


def deliver_late(transport: RelayTransport, session: str) -> bool:
    """A prompt reported as not delivered has shown in the agent's input after all (a
    computer too busy to draw it in time): it is sent, and the feed says so. Left there,
    it would go out glued to the front of the next prompt. True when one was sent."""
    if session not in _late:
        return False
    typed, payload = _late[session]
    # As in forward_text: the agent's prompt hook may report the prompt first.
    if not tmux.late_text(session, before_enter=lambda: transport.expect_typed(typed, payload)):
        if session not in tmux._unconfirmed:  # too long ago, it never could be read, or Enter failed
            _late.pop(session, None)
        return False
    _late.pop(session, None)
    try:
        transport.write_event("message", payload, via="daemon", typed=typed)
        transport.write_notification(LATE_NOTICE, level="info")
    except Exception as e:  # noqa: BLE001
        log(f"could not write the late prompt to the feed: {e}", err=True)
    return True


AGENT_LABELS = {"claude": "Claude Code", "codex": "Codex", "gemini": "Gemini CLI", "grok": "Grok",
                "cursor": "Cursor", "scoot": "scoot", "copilot": "GitHub Copilot", "antigravity": "Antigravity"}


GROK_MODELS_EVERY_S = 600.0
_grok_models: tuple[float, list[str]] = (float("-inf"), [])


def grok_models() -> list[str]:
    """Every model Grok Build offers, from `grok models`; [] when it cannot say. Asked
    again after ten minutes: the list changes with the account, not with the session."""
    global _grok_models
    at, ids = _grok_models
    if ids and time.monotonic() - at < GROK_MODELS_EVERY_S:
        return ids
    try:
        r = subprocess.run(["grok", "models"], capture_output=True, text=True, timeout=10, check=False)
        ids = detect.parse_grok_models(r.stdout) if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        ids = []
    _grok_models = (time.monotonic(), ids)
    return ids


def whole_menu(menu: dict | None) -> dict | None:
    """A list that shows part of its rows, with all of them when the agent can name them.
    The rows on screen stay the card when the counts differ: the ids would then not be
    the list the user opened."""
    if not menu or not menu.get("total"):
        return menu
    ids = grok_models()
    return detect.grok_model_menu(menu, ids) if len(ids) == menu["total"] else menu


def press_key(session: str, agent: str, key: str) -> None:
    """One step of a card's answer: a key by its name, text to type ("text:..."), or
    Enter only if the text opened no further list."""
    if key.startswith("text:"):
        tmux.send_literal(session, key[5:])
    elif key == detect.GROK_ENTER_IF_NO_MENU:
        time.sleep(0.6)
        if not detect.detect_agent_menu(tmux.dialog_pane(session), agent):
            tmux.send_keys(session, "Enter")
    else:
        tmux.send_keys(session, key)


def agent_label(agent: str) -> str:
    return AGENT_LABELS.get(agent, agent.capitalize())


def agent_gone_notice(agent: str) -> str:
    return f"{agent.capitalize()} is no longer running. Restart the session to continue."


def report_undelivered(transport: RelayTransport) -> None:
    try:
        transport.write_notification(BUSY_UNDELIVERED_NOTICE if tmux.computer_is_busy() else UNDELIVERED_NOTICE,
                                     level="error")
    except Exception as e:  # noqa: BLE001
        log(f"could not post the undelivered notice: {e}", err=True)


# The project document fields naming who queued a message behind an open dialog.
PENDING_SENDER = ("pending_from", "pending_from_label_enc", "pending_from_platform")


def flush_pending_message(transport: RelayTransport, session: str, agent: str) -> bool:
    """Send a message queued while a dialog was open (opportunistic takeover). Called
    after every answer path; a failed send leaves it queued for the next flush point.
    True when a queued message was typed."""
    try:
        doc = project_doc(transport)
        # Fail-soft: a daemon before 0.1.16 queued it in the clear.
        queued = transport.decrypt_field(doc.get("pending_message", "") or "")
        if not queued:
            return False
        time.sleep(0.3)  # let the prompt clear from the pane
        # With the id of the command that carried it (0.1.18): the echo then names its
        # prompt like any other, for the phone's row and for whose turn this is.
        if not forward_text(transport, session, agent, queued, command_id=doc.get("pending_command_id") or None,
                            sender=transport.sender_of(doc, "pending_from")):
            log(f"pending message not delivered, keeping it queued: {queued[:50]}", err=True)
            return False
        transport.update_project(pending_message="", pending_command_id="", **dict.fromkeys(PENDING_SENDER, ""))
        log(f"flushed the pending message: {queued[:50]}")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"pending message flush failed: {e}", err=True)
        return False


# How long a delivered prompt is watched for a refusal. A refusal renders within a
# second or two; a turn that starts shows "esc to interrupt" and ends the watch.
REFUSAL_WINDOW_S = 25.0


# Commands that start a new conversation. Claude Code's /clear resets the feed through
# its SessionStart hook; these agents run no such hook of ours (a new Codex hook loses
# Codex's trust), so the daemon resets the feed when it delivers one. Commands typed in
# the terminal itself are not seen. Captured 2026-12-06: Codex 0.162.1, Grok Build 2.0.13
# (also `cursor-agent`), Gemini CLI 0.72.0; Copilot CLI 1.0.123 on 2026-12-09; Antigravity
# CLI 1.6.1 on 2026-12-20 (/new is its alias of /clear).
RESET_COMMANDS = {"codex": ("/new", "/clear"), "grok": ("/new", "/clear"), "cursor": ("/new", "/clear"),
                  "gemini": ("/clear",), "copilot": ("/new", "/clear"), "antigravity": ("/clear", "/new")}
# What each agent prints when its context was compacted; no hook reports it, so the
# daemon watches the screen after it delivers the command and posts the line.
COMPACT_RESULTS = {
    "codex": ("/compact", re.compile(r"Context compacted\b[^\n]*")),
    "grok": ("/compact", re.compile(r"Compaction completed in [\d.]+\s*s\.?")),
    "cursor": ("/compact", re.compile(r"Compaction completed in [\d.]+\s*s\.?")),
    "gemini": ("/compress", re.compile(r"Chat history compressed from [\d,]+ to [\d,]+ tokens\.?")),
    # Under a "Conversation compacted" rule: "3 steps summarized · context 13.0k → ~17.1k
    # (412 summary) · took 8s" (Antigravity CLI 1.6.1, 2026-12-20).
    "antigravity": ("/compact", re.compile(r"\d+ steps? summarized · context [^\n]*? took \d+\s*s")),
}
COMPACT_WATCH_S = 300.0


# Gemini runs our AfterAgent hook, which writes each answer. The daemon's screen capture
# is the fallback for a turn the hook did not report; it waits this long after Gemini goes
# idle (the hook wrote 0.4 s after the capture used to, 1.5 s after idle).
GEMINI_HOOK_GRACE_S = 6.0


def answered_since_last_prompt(transport, source: str = "hook") -> bool:
    """The feed has an answer from ``source`` after its newest prompt. Only the agent's
    own answer counts: a /status or /usage reply after the prompt suppressed Gemini's real
    answer when any assistant message counted (review, 2026-12-06)."""
    try:
        events = transport.local_events()[-50:]
    except Exception:  # noqa: BLE001
        return False
    for e in reversed(events):
        if e.get("type") == "message" and e.get("role") == "assistant" and e.get("source") == source:
            return True
        if e.get("type") == "message" and e.get("role") == "user":
            return False
    return False


def watch_scoot(transport: RelayTransport, pane: str, turn_watch: dict, model_seen: str) -> str:
    """scoot's model as its status bar shows it, published when it changes: the one the
    session started with came from an old saved session (2026-12-06: "qwen2.5" while
    scoot ran openai/chat-latest), and /model fires no hook. And idle after a slash
    command that ran no turn (/model), which no hook reports either; scoot's own idle is
    left to its hooks otherwise, which a phone approval depends on. Returns the model seen."""
    model = detect.scoot_status_model(pane)
    if model and model != model_seen:
        try:
            transport.update_project(model=model)
            log(f"scoot model: {model}")
            model_seen = model
        except Exception as e:  # noqa: BLE001
            log(f"scoot model update failed: {e}", err=True)
    since = turn_watch.get("slash_since")
    if since is not None:
        waited = time.monotonic() - since
        if waited > 30:
            turn_watch.pop("slash_since", None)  # it started a turn; its Stop hook reports the end
        elif (waited >= 2.0 and "╭o o╮" in pane and "╭> >╮" not in pane
              and not detect.detect_agent_menu(pane, "scoot")):  # its card waits on the phone
            turn_watch.pop("slash_since", None)
            if project_doc(transport).get("pending_question_id"):
                return model_seen  # a tool approval waits on a card; idle would clear it
            try:
                transport.set_project_status("idle", pending_question_id="")
                log("scoot back at its prompt after a command; wrote idle")
            except Exception as e:  # noqa: BLE001
                log(f"idle status write failed: {e}", err=True)
    return model_seen


def is_reset_command(agent: str, text: str) -> bool:
    return text.strip().split(" ")[0] in RESET_COMMANDS.get(agent, ())


def is_compact_command(agent: str, text: str) -> bool:
    entry = COMPACT_RESULTS.get(agent)
    return bool(entry) and text.strip().split(" ")[0] == entry[0]


def compact_results(agent: str, pane: str) -> tuple[int, str]:
    """How many "compacted" lines the screen shows, and the last one."""
    found = COMPACT_RESULTS[agent][1].findall(pane)
    return len(found), (found[-1] if found else "")


RESET_CONFIRM_S = 5.0


def reset_confirmed(session: str, command: str, before: str, wait: float = RESET_CONFIRM_S) -> bool:
    """Whether the agent took a /new or /clear: the command left the input rows, or the
    screen lost most of the conversation it showed. Typed and Enter pressed is not enough
    to wipe the feed (review, 2026-12-06)."""
    old = {ln.strip() for ln in before.splitlines() if len(ln.strip()) > 8}
    deadline = time.monotonic() + wait
    while True:
        pane = tmux.visible_pane(session)
        rows = [ln for ln in pane.splitlines() if ln.strip()]
        if not any(command in ln for ln in rows[-10:]):
            return True
        if old and len(old & {ln.strip() for ln in rows}) <= len(old) // 3:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def watch_for_compact(transport: RelayTransport, agent: str, pane: str, turn_watch: dict) -> None:
    """Post the agent's "compacted" line to the feed once, after a compact command. A new
    one is one more than the screen had when the command went, or a different last one
    (a cleared screen). The first one on the screen and its text alone missed a second
    compaction under an earlier one, or with the same words (review, 2026-12-06)."""
    since = turn_watch.get("compact_since")
    if since is None:
        return
    if time.monotonic() - since > COMPACT_WATCH_S:
        turn_watch.pop("compact_since", None)
        return
    count, last = compact_results(agent, pane)
    base_count, base_last = turn_watch.get("compact_base") or (0, "")
    if not count or (count <= base_count and last == base_last):
        return
    turn_watch.pop("compact_since", None)
    line = last.strip().rstrip(".") + "."
    try:
        transport.write_event("message", {"role": "assistant", "content": line, "agent": agent})
        log(f"compact result posted: {line!r}")
    except Exception as e:  # noqa: BLE001
        log(f"could not post the compact result: {e}", err=True)


COPILOT_NO_MODEL_NOTICE = ("Copilot has no model selected for this session, so it did not take your message. "
                           "Pick a model, then send the message again.")


COPILOT_MODELS_FAILED_NOTICE = "Copilot could not load its models, so it will not answer in this session. It says: {said}"
COPILOT_SETTLE_S = 4.0  # a turn that does start is under way by then


def watch_for_copilot_without_model(transport: RelayTransport, session: str, agent: str, pane: str,
                                    turn_watch: dict) -> None:
    """Copilot answers a prompt with "No model is selected for this session" and leaves the
    prompt in its input, where the next message would be typed behind it. Say what
    happened, empty the input, and open the model picker, which arrives as a card."""
    if agent != "copilot" or not turn_watch.get("text"):
        return
    if time.monotonic() - turn_watch.get("ts", 0) > REFUSAL_WINDOW_S:
        turn_watch.clear()
        return
    # No models at all (the account's policy, say): the picker would have nothing to offer,
    # so say what Copilot printed and leave its screen alone.
    said = detect.copilot_models_failed(pane)
    if said:
        if time.monotonic() - turn_watch.get("ts", 0) < COPILOT_SETTLE_S or not detect.detect_idle_prompt(pane, agent):
            return
        turn_watch.clear()
        notice = COPILOT_MODELS_FAILED_NOTICE.format(said=said)
        log(f"copilot could not load its models: {said}")
        try:
            transport.write_event("message", {"role": "assistant", "content": notice, "agent": agent})
            transport.write_notification(notice, level="error")
        except Exception as e:  # noqa: BLE001
            log(f"could not post the models notice: {e}", err=True)
        return
    if not detect.copilot_has_no_model(pane):
        return
    turn_watch.clear()
    log("copilot has no model for this session: the prompt was not taken; opening /model")
    try:
        transport.write_event("message", {"role": "assistant", "content": COPILOT_NO_MODEL_NOTICE, "agent": agent})
        transport.write_notification(COPILOT_NO_MODEL_NOTICE, level="error")
    except Exception as e:  # noqa: BLE001
        log(f"could not post the no-model notice: {e}", err=True)
    tmux.send_keys(session, "C-u")
    time.sleep(0.5)
    tmux.send_text("/model", session, agent)


def watch_for_refusal(transport: RelayTransport, settings: Settings, agent: str, pane: str,
                      turn_watch: dict) -> None:
    """Report a prompt the agent refused without starting a turn (out of usage credits,
    login expired): the error block under the prompt's echo goes to the phone as an
    error notification, with the friendly wording for the families we know."""
    if agent != "claude" or not turn_watch.get("text"):
        return
    if turn_watch["text"].lstrip().startswith("/"):
        # A slash command prints its result in the same ⎿ block a refusal uses ("Set model
        # to Fable 5.1 and saved as your default", "17 skills available"): never an error.
        turn_watch.clear()
        return
    if time.monotonic() - turn_watch.get("ts", 0) > REFUSAL_WINDOW_S:
        turn_watch.clear()
        return
    if "esc to interrupt" in pane:
        turn_watch.clear()  # the turn started; the prompt was not refused
        return
    refusal = detect.detect_refused_prompt(pane, turn_watch["text"])
    if not refusal:
        return
    turn_watch.clear()
    kind = on_stop_claude.api_error_kind_from_text(refusal)
    if not kind and "error" not in refusal.lower():
        # Only the error families alert; anything else under a prompt is output, not a
        # refusal (an unknown text is logged so a new family can be added from real panes).
        log(f"text under the prompt is not a known refusal; not alerting: {refusal[:80]!r}")
        return
    message = on_stop_claude.friendly_api_error_message(kind, refusal) if kind else refusal
    log(f"prompt refused without a turn ({kind or 'other'}): {refusal[:80]!r}")
    marker = on_stop_claude.auth_alert_file(settings, transport.project_id) if kind == "auth" else None
    try:
        # Every refused prompt shows its fate in the feed; the push for an expired login
        # goes once per session (the same rule as on_stop_failure).
        transport.write_event("message", {"role": "assistant", "content": message, "agent": agent})
        if marker is not None and marker.exists():
            log("expired login already reported for this session; not pushing again")
            return
        transport.write_notification(message, level="error")
        if marker is not None:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
    except Exception as e:  # noqa: BLE001
        log(f"could not report the refused prompt: {e}", err=True)


# ── trimming the conversation file (see aaw_core.transcript) ────────────────

TRIM_CHECK_S = 2.0     # how often a trim in hand is looked at
_trim: dict = {}       # the one trim this daemon has in hand: said, checked, cut, since


def trim_wanted(transport: RelayTransport) -> None:
    """The user asked for a trim. It runs when the agent is idle, see trim_step."""
    if _trim:
        transport.write_notification("The conversation file is already being trimmed.", level="info")
        return
    _trim.update(said=False, checked=0.0)


def _quiet_for_a_trim(transport: RelayTransport, session: str, agent: str) -> bool:
    """Nothing is running that a restart of the agent would cut off."""
    doc = transport.get_project() or {}
    if doc.get("status") not in ("idle", "stopped"):
        return False
    if doc.get("pending_question_id") or doc.get("background_agents") or doc.get("pending_message"):
        return False
    return not (tmux.has_session(session) and detect.dialog_is_open(tmux.dialog_pane(session), agent))


def trim_step(settings: Settings, transport: RelayTransport, *, session: str, agent: str,
              project_dir: Path, project_id: str) -> None:
    """One look at the trim in hand, from the daemon's loop. Two phases: wait for a quiet
    moment, write the new conversation and restart the agent on it; then wait for the
    agent to say it opened it. Only then is the old file put away; an agent that ended
    instead is started again on the old file."""
    if not _trim or time.monotonic() - _trim["checked"] < TRIM_CHECK_S:
        return
    _trim["checked"] = time.monotonic()
    cut = _trim.get("cut")
    try:
        if cut is None:
            if not _quiet_for_a_trim(transport, session, agent):
                if not _trim["said"]:
                    _trim["said"] = True
                    transport.write_notification(transcript.QUEUED_NOTICE, level="info")
                    log("trim: the agent is busy; waiting for it to be idle")
                return
            cut, problem = transcript.prepare(settings, project_id, agent, agent_label(agent))
            if cut is None:
                _trim.clear()
                transport.write_notification(problem, level="info")
                log(f"trim: not done: {problem}")
                return
            log(f"trim: conversation {cut.old_conversation[:8]} cut to {cut.path.stat().st_size} bytes "
                f"as {cut.conversation[:8]}; restarting the agent on it")
            transcript.started_file(settings, project_id).unlink(missing_ok=True)
            _trim.update(cut=cut, since=time.monotonic())
            tmux.restart_agent(session, project_dir, agent, project_id, conversation=cut.conversation)
            update_subagents(settings, project_id, clear=True)
            transport.set_project_status("running", pending_question_id="")
            return
        if transcript.started_on(settings, project_id, cut):
            _trim.clear()
            transport.set_project_status("idle", pending_question_id="")
            transcript.finish(settings, transport, project_id, cut, log)
        elif not tmux.has_session(session) or tmux.agent_gone(session):
            _trim.clear()
            log("trim: the agent ended on the new conversation; back to the old file", err=True)
            transcript.discard(cut)
            tmux.restart_agent(session, project_dir, agent, project_id, conversation=cut.old_conversation)
            transport.set_project_status("idle", pending_question_id="")
            transport.write_notification(transcript.FAILED_NOTICE, level="error")
        elif time.monotonic() - _trim["since"] > transcript.CONFIRM_S:
            _trim.clear()
            log("trim: the agent did not confirm the new conversation; both files are kept", err=True)
            transport.set_project_status("idle", pending_question_id="")
            transport.write_notification(transcript.UNCONFIRMED_NOTICE, level="warning")
    except Exception as e:  # noqa: BLE001
        _trim.clear()
        log(f"trim failed: {e}", err=True)


def handle_command(cmd: dict, transport: RelayTransport, settings: Settings, *, session: str, agent: str,
                   project_dir: Path, project_id: str, turn_watch: dict | None = None) -> None:
    """Route one command document: plain text is typed into the agent; /restart, /stop,
    /status and /usage act on the session. Legacy command types are still honored."""
    payload = cmd.get("payload") or {}
    command = payload.get("command", "")
    args = (payload.get("args") or "").strip()

    # Any phone interaction renews mobile mode so the pre-tool hook asks the phone.
    # A command written on this computer (an app, `aaw send`, another session) does not.
    if from_phone(payload):
        set_mobile_mode(settings)

    # Opportunistic takeover: a message sent while a dialog owns the keyboard would be
    # eaten by it, so queue it; the answer paths flush it once the dialog is gone.
    if command == "text" and args and not args.startswith("/"):
        try:
            if detect.dialog_is_open(tmux.dialog_pane(session), agent):
                # Encrypted, as the contract says: the relay must not hold a prompt in the
                # clear (it did until 0.1.16). With its sender, as the relay stamped the
                # command, for the echo later.
                transport.update_project(pending_message=transport.encrypt_field(args),
                                         pending_command_id=cmd.get("id") or "", **{
                    field: cmd.get(src) or "" for field, src in zip(
                        PENDING_SENDER, ("from", "from_label_enc", "from_platform"), strict=True)})
                log("a prompt is open; message queued until it is answered")
                return
        except Exception as e:  # noqa: BLE001
            log(f"takeover check failed: {e}", err=True)

    def restart() -> None:
        # Decided before the restart: the new session resumes the conversation when the
        # folder already has history, and then the phone's feed must keep matching it.
        resumed = tmux.resumes_conversation(agent, project_dir)
        tmux.restart_agent(session, project_dir, agent, project_id)
        if resumed:
            log("/restart: the agent resumes its conversation; the feed is kept")
        else:
            # A fresh conversation: reset the feed to match.
            transport.clear_events()
            transport.init_local_log(is_reconnect=False)
        update_subagents(settings, project_id, clear=True)
        transport.set_project_status("running", pending_question_id="")
        if resumed:
            transport.update_project(background_agents=[])
        else:  # a fresh conversation the user asked for: that is activity
            transport.update_project(background_agents=[], last_event_summary="", last_event_ts=int(time.time()))

    def stop() -> None:
        tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
        try:
            update_subagents(settings, project_id, clear=True)
            transport.set_project_status("stopped", pending_question_id="")
            transport.update_project(background_agents=[])
            transport.delete_local_log()
        except Exception as e:  # noqa: BLE001
            log(f"could not write stopped status on /stop: {e}", err=True)

    def status() -> None:
        running = tmux.has_session(session)
        transport.write_event("message", {"role": "assistant",
                                          "content": f"Session '{session}' is {'running' if running else 'not running'}."})

    def deliver() -> None:
        # Typed into a pane whose agent is gone, the text would land in the start script's
        # "Press Enter to close" and be lost. Say why at once, and leave the session stopped.
        if tmux.agent_gone(session):
            log(f"not typing: the agent is no longer running ({args[:60]!r})")
            try:
                transport.write_notification(agent_gone_notice(agent), level="error")
            except Exception as e:  # noqa: BLE001
                log(f"could not post the agent-gone notice: {e}", err=True)
            return
        transport.set_project_status("running")
        reset = is_reset_command(agent, args)
        before_reset = tmux.visible_pane(session) if reset else ""
        compact = is_compact_command(agent, args)
        if compact and turn_watch is not None:
            # What the screen shows now is earlier compactions, not this one's.
            turn_watch["compact_base"] = compact_results(agent, tmux.visible_pane(session))
        if not forward_text(transport, session, agent, args, turn_watch, command_id=cmd.get("id"),
                            sender=transport.sender_of(cmd)):
            report_undelivered(transport)
            return
        if agent == "scoot" and args.startswith("/") and turn_watch is not None:
            turn_watch["slash_since"] = time.monotonic()  # most run no turn; see watch_scoot
        if args.startswith("/") and not reset:
            _command_typed[session] = time.monotonic()
        if reset and not reset_confirmed(session, args, before_reset):
            log(f"{args.split(' ')[0]}: the agent did not show a new conversation; the feed is kept")
        elif reset:
            # A new conversation: the feed starts over with it, as after /restart.
            transport.clear_events()
            transport.init_local_log(is_reconnect=False)
            update_subagents(settings, project_id, clear=True)
            # The echo went with the old feed. A phone that got the echo and the reset
            # within one screen update never saw its prompt taken and offered to send
            # it again (Antigravity clears at once, 2026-12-20), so the new feed
            # starts with it, as after Claude Code's /clear.
            echo = {"role": "user", "content": args, "agent": agent, **(transport.sender_of(cmd) or {})}
            if cmd.get("id"):
                echo["command_id"] = cmd["id"]
            transport.write_event("message", echo)
            log(f"{args.split(' ')[0]}: a new conversation; the feed was reset")
        elif compact and turn_watch is not None:
            turn_watch["compact_since"] = time.monotonic()

    if command == "text":
        if args.startswith("/restart"):
            restart()
        elif args == "/stop":
            stop()
        elif args == "/status":
            status()
        elif args == "/interrupt":
            key = detect.interrupt_key(tmux.visible_pane(session), agent)
            if key:
                tmux.send_keys(session, key)
                log(f"/interrupt: sent {key}")
            else:
                log("/interrupt: no turn is running; nothing sent")
                transport.write_notification("Nothing to stop: the agent is not working.", level="info")
        elif args == "/usage":
            usage.fetch_usage(transport, project_dir, agent)
        elif args == "/trim":
            trim_wanted(transport)
        else:
            deliver()
    elif command in ("btw", "prompt"):  # legacy
        deliver()
    elif command == "restart":
        restart()
    elif command == "stop":
        stop()
    elif command == "status":
        status()


# ── Claude Code diagnostics ─────────────────────────────────────────────────


def answer_mcp_dialog(session: str, answer: str) -> bool:
    """Apply the phone's answer to Claude Code's MCP server dialog as it is on screen now.
    False when the dialog is gone or the answer is not one of its options."""
    dialog = detect.detect_claude_mcp_dialog(tmux.dialog_pane(session))
    if not dialog or answer not in dialog["options"]:
        return False
    if dialog["mode"] == "menu":
        keys = detect.mcp_menu_keys(dialog, answer) or []
        for key in keys:  # each key its own call: bundled keys are not registered
            tmux.send_keys(session, key)
            time.sleep(0.15)
        return True
    if answer == detect.MCP_SKIP_ALL:
        tmux.send_keys(session, "Escape")
        return True
    # Up wraps around the server rows and never lands on "Enable selected", so `count` steps
    # from any row visit every server once, however the list has scrolled.
    def press(key: str) -> dict | None:
        tmux.send_keys(session, key)
        time.sleep(0.2)
        return detect.detect_claude_mcp_dialog(tmux.visible_pane(session))

    if dialog["cursor"] >= len(dialog["rows"]):
        dialog = press("Up")
    for _ in range(dialog["count"] if dialog else 0):
        if not dialog["rows"][dialog["cursor"]][1]:
            dialog = press("Space")
            if not dialog:
                return True
        dialog = press("Up")
        if not dialog:
            return True
    for _ in range((dialog["count"] if dialog else 0) + 1):  # Down stops at "Enable selected"
        if dialog["cursor"] >= len(dialog["rows"]):
            break
        dialog = press("Down")
        if not dialog:
            return True
    tmux.send_keys(session, "Enter")
    return True


def option_index(answer: str, options: list) -> int | None:
    """Which option a phone answer chose: by its text, or by a stable "o<index>" id. None
    when it matches none, an answer that could not be decrypted included: such an answer
    must never fall through to option 0, which is usually "Yes" (review, 2026-12-06)."""
    if answer in options:
        return options.index(answer)
    if answer.startswith("o") and answer[1:].isdigit() and int(answer[1:]) < len(options):
        return int(answer[1:])
    return None


def answer_keys(index: int, cursor: int | None, arrows: bool = False) -> list[str]:
    """The keys that pick option `index` of a Claude Code menu. A digit picks options 1 to 9
    at once. Past that, "10" would be the keys 1 and 0, and the 1 alone picks the first
    option (seen with the /model picker, which lists up to ten models), so the answer walks
    the cursor there with arrow keys from where the capture saw it and presses Enter.
    The other agents' menus (`arrows`) are always walked: a digit is not a pick in all of
    them, and Codex numbers a scrolled list from where its window starts."""
    if arrows:
        step = "Down" if index > (cursor or 0) else "Up"
        return [step] * abs(index - (cursor or 0)) + ["Enter"]
    if index < 9 or cursor is None:
        return [str(index + 1)]
    step = "Down" if index > cursor else "Up"
    return [step] * abs(index - cursor) + ["Enter"]


def check_claude_ui_version(settings: Settings, prompt: dict) -> None:
    """Record the Claude Code version + prompt structure; warn when either changes,
    since that is when the pane detectors need re-verification."""
    try:
        r = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=5, check=False)
        version = r.stdout.strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else "unknown"
    except (OSError, subprocess.SubprocessError):
        version = "unknown"
    fingerprint = f"{version}|{prompt['structure']}"
    path = settings.state_dir / "claude_ui_fingerprint"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            stored = path.read_text(encoding="utf-8").strip()
            if stored and stored != fingerprint:
                log(f"Claude Code version/UI changed: stored {stored!r}, now {fingerprint!r}; "
                    "permission prompt detection may need re-calibration")
        path.write_text(fingerprint, encoding="utf-8")
    except OSError:
        pass


def resolve_claude_pid(session: str) -> int | None:
    """The `claude` process inside the session, for its session-state file. Never raises."""
    try:
        pane_pid = tmux.tmux_run(["list-panes", "-t", session, "-F", "#{pane_pid}"],
                                 capture_output=True, text=True, timeout=5).stdout.strip().split("\n")[0]
        if not pane_pid:
            return None
        out = subprocess.run(["pgrep", "-P", pane_pid, "-f", "claude"], capture_output=True, text=True,
                             timeout=5, check=False).stdout.strip()
        for pid in out.split("\n"):
            if pid.strip():
                return int(pid.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def claude_session_status(pid: int) -> dict | None:
    """Claude Code's own live session-state file (an undocumented internal): a diagnostic
    cross-check only, never the source of truth."""
    try:
        return json.loads((Path.home() / ".claude" / "sessions" / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── the session loop ────────────────────────────────────────────────────────


def start_status(new_agent: bool, stored: str | None) -> str:
    """The status a daemon writes as it starts. An agent that was just started waits for
    its first prompt: idle (before 0.1.33 it read "running", so a new Codex or Scoot
    session showed "Working" until its first answer, 2026-12-05). A daemon that reconnects
    to an agent already running (a service restart) keeps an idle session idle; anything
    else it cannot know, so it reads running until the agent's next hook or answer."""
    if new_agent or stored == "idle":
        return "idle"
    return "running"


def run_session(settings: Settings, project_dir: Path, agent: str = "claude", project_id: str | None = None,
                new_agent: bool = False) -> int:
    if not settings.enabled_flag.exists():
        return 0  # the host is off; skip silently
    project_id = project_id or project_dir.name
    session = tmux_session(project_id)
    transport = build_transport(settings, project_id)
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

    # Init. Only clear the feed for a new session: if the tmux session already exists this
    # daemon is reconnecting (orphan recovery, host restart) and the history must survive.
    # A changed agent on the same folder counts as a new session.
    is_reconnect = tmux.has_session(session)
    agent_changed = False
    stored: dict = {}
    if is_reconnect:
        stored = project_doc(transport)
        stored_agent = stored.get("agent", agent)
        if stored_agent != agent:
            is_reconnect = False
            agent_changed = True
            log(f"agent changed {stored_agent!r} to {agent!r}; treating as a new session")
    log(f"session {project_id} ({agent}), reconnect={is_reconnect}, aaw-core {__version__}")
    try:
        if not is_reconnect:
            transport.clear_events()
            update_subagents(settings, project_id, clear=True)
            # A new session's expired login is news again (one push per session).
            on_stop_claude.auth_alert_file(settings, project_id).unlink(missing_ok=True)
            # The summary too: a folder that ran Claude before would otherwise show
            # "Claude is waiting for your input" on its new Gemini or Scoot session for
            # as long as it lives (those agents never write a summary of their own).
            transport.update_project(background_agents=[], last_event_summary="", last_event_ts=int(time.time()))
            # The model of the agent that ran here before is not this one's. Cursor and
            # Gemini name theirs only after a first answer, so it would show until then
            # (a Cursor session read "codestral:22b", Scoot's, 2026-12-05). The others name
            # theirs as they start, and Scoot's hook may already have: they are left alone.
            if agent_changed and agent in ("cursor", "gemini"):
                transport.update_project(model="")
        transport.init_local_log(is_reconnect)
        status = start_status(new_agent or not is_reconnect, stored.get("status"))
        transport.set_project_status(status, pending_question_id="" if not is_reconnect else None)
        transport.update_computer(status="running", daemon_version=__version__)
        transport.update_project(project_path=transport.encrypt_field(str(project_dir)), agent=agent,
                                 agent_variant=usage.agent_variant(agent))
    except Exception as e:  # noqa: BLE001
        log(f"init failed: {e}", err=True)

    now = time.time()
    last_heartbeat = 0.0
    last_cmd_poll = 0.0
    last_reconcile = 0.0
    backoff_until = 0.0

    # Claude permission prompt state
    perm_question_id: str | None = None
    perm_hash: str | None = None
    perm_options: list = []
    perm_cursor: int | None = None  # the option the ❯ cursor sat on when the prompt was read
    perm_menu = False  # the prompt on screen is a menu the user opened, not a tool approval
    perm_arrows = False  # another agent's menu: answered by walking the cursor
    perm_answer_text = ""  # a list answered by typing a command ("/model {}", scoot)
    perm_option_keys: list = []  # the keys for each option, when the screen names them (scoot)
    perm_local = False  # the card went out with mobile mode off, for a command an app sent
    perm_unread = False  # the card shows a screen no reader knows (detect.unread_screen)
    unread_seen = ""  # that screen as it was a poll ago: a card only once it stands still
    scoot_model_seen = ""  # the model scoot's status bar showed last
    # The agent's "trust this folder" dialog (first open of a folder: Claude, Gemini, Grok)
    trust_question_id: str | None = None
    trust_hash: str | None = None
    # Claude's dialog for the MCP servers a repository's .mcp.json declares
    mcp_question_id: str | None = None
    mcp_hash: str | None = None
    perm_first_seen = 0.0
    # Cursor native prompt state
    cn_question_id: str | None = None
    cn_hash: str | None = None
    cn_session_key = "Tab"
    cn_first_seen = 0.0
    cursor_error_hash: str | None = None
    # AskUserQuestion state (single-select), and multi-select
    aq_question_id: str | None = None
    aq_hash: str | None = None
    aq_dialog: dict | None = None
    aq_options: list = []
    ms_hash: str | None = None
    # idle / capture state
    claude_retry_hash: str | None = None
    claude_pid: int | None = None
    last_mismatch_warn = 0.0
    stopped_written = False
    tmux_gone = 0
    agent_dead, agent_gone_streak, last_gone_check = False, 0, 0.0
    idle_since: float | None = None
    idle_written = False
    idle_written_at = 0.0
    gemini_idle_since: float | None = None
    gemini_idle_written = False
    gemini_last_hash: str | None = None
    cursor_idle_since: float | None = None
    cursor_idle_written = False
    cursor_resp_check_at = 0.0
    cursor_model: str | None = None  # the model last published for this session, None before the first look

    def auto_approve() -> bool:
        # Not while the session answers a message nobody reviewed (host/peers.py): a
        # prompt the agent draws itself must reach the user then, like the hook's cards.
        from aaw_core.host.peers import unreviewed_turn
        return bool(project_doc(transport).get("auto_approve")) and not unreviewed_turn(settings, project_id)

    def send_question(question: str, options: list, kind: str, context: str, **extra) -> str:
        # No timeout_at: a pane question stays answerable for as long as the prompt
        # is on screen (the daemon clears pending_question_id when it leaves), so a
        # 5-minute stamp here was a lie the phone would act on - it renders a card
        # with a timeout_at as expired and refuses taps once it passes. Only hook
        # questions carry one (the hook really does stop waiting at ANSWER_TIMEOUT_S).
        event_id = transport.write_event("question", {"question": question, "options": options, "kind": kind,
                                                      "context": context, "agent": agent, **extra})
        # The row of the session says what is asked: it kept the line of the turn before
        # ("waiting for your next prompt") under a header that read "Needs you".
        transport.set_project_status("waiting", last_event_summary=question.split("\n")[0][:80],
                                     pending_question_id=event_id)
        return event_id

    def perm_card(perm: dict) -> str:
        """Send a pane menu to the phone: a tool approval, or a menu the user opened."""
        if perm.get("screen"):
            # A question the agent asked on its own screen; an approval (a sandbox escalation)
            # shows as one, and is never auto-approved (may_auto_approve skips menus).
            return send_question(perm["question"], perm["options"], perm.get("kind", "choice"),
                                 f"{agent_label(agent)} asks")
        if perm.get("unread"):
            return send_question(f"{agent_label(agent)} shows this on its own screen:\n\n{perm['question']}",
                                 perm["options"], "choice", f"{agent_label(agent)}'s screen")
        if perm.get("menu"):
            return send_question(perm["question"], perm["options"], "choice", f"{agent_label(agent)} menu")
        return send_question(perm["question"], perm["options"], "permission", "Claude Code permission prompt")

    def may_auto_approve(perm: dict) -> bool:
        return not perm.get("menu") and auto_approve() and detect.is_yes_no_shaped(perm["options"])

    turn_watch: dict = {}
    if agent == "scoot":
        # A daemon that starts again (an engine update restarts them all) writes "running",
        # and only scoot's hooks wrote "idle" after that: every scoot session read
        # "working" after the update to 0.1.32.3 (2026-12-06). Its screen says.
        turn_watch["slash_since"] = time.monotonic()
    while running:
        now = time.time()
        deliver_late(transport, session)
        trim_step(settings, transport, session=session, agent=agent, project_dir=project_dir, project_id=project_id)

        if now - last_heartbeat >= HEARTBEAT_S:
            if not settings.enabled_flag.exists():
                log("host disabled; exiting")
                break
            try:
                transport.update_computer()
                last_heartbeat = now
            except Exception as e:  # noqa: BLE001
                log(f"heartbeat failed: {e}", err=True)

        if agent == "claude" and now - last_reconcile >= SUBAGENT_RECONCILE_S:
            last_reconcile = now
            try:
                ids = reconcile_subagents(settings, project_id)
                if ids is not None:
                    transport.update_project(background_agents=ids)
                    log(f"background agents reconciled: {len(ids)} still running")
            except Exception as e:  # noqa: BLE001
                log(f"subagent reconcile failed: {e}", err=True)

        if transport.delete_requested.is_set():
            # The phone removed this session and the relay wiped its rows. Stop the real
            # session and leave quietly: writing any status now would recreate the
            # document the user just deleted.
            log("session deleted from the phone; killing tmux and exiting")
            tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
            update_subagents(settings, project_id, clear=True)
            try:
                transport.delete_local_log()
                transport.delete_local_mirror()
            except Exception as e:  # noqa: BLE001
                log(f"could not delete the local log: {e}", err=True)
            stopped_written = True
            running = False
            continue

        try:
            # Bounded: a tmux server that stopped answering (a Mac out of memory) must not
            # hold the loop, and the commands it reads, for as long as the server is stuck.
            alive = tmux.has_session(session, timeout=5)
            if not alive:
                tmux_gone += 1
                # has-session fails transiently; require a streak, then positive confirmation.
                if tmux_gone >= 6:
                    if tmux.session_confirmed_gone(session):
                        if not stopped_written:
                            try:
                                update_subagents(settings, project_id, clear=True)
                                transport.update_project(background_agents=[])
                                transport.set_project_status("stopped", pending_question_id="")
                                transport.delete_local_log()
                                stopped_written = True
                                log("tmux session gone (confirmed); wrote stopped, exiting")
                            except Exception as e:  # noqa: BLE001
                                log(f"could not write stopped on tmux exit: {e}", err=True)
                        running = False
                    else:
                        log(f"has-session failed {tmux_gone}x but the session is still listed; not exiting")
                        tmux_gone = 0
                else:
                    log(f"tmux check failed ({tmux_gone}/6); will retry")
            else:
                tmux_gone = 0

            # ── the agent exited or was killed, and its pane is still open ──
            # No hook runs for a killed agent and its last frame stays drawn, ❯ included,
            # so nothing below would notice: the session read as idle and swallowed
            # prompts (2026-11-28). The daemon stays, to answer the phone and to see a
            # restart; the pane stays, so a crash stays readable.
            if alive and now - last_gone_check >= AGENT_GONE_CHECK_S:
                last_gone_check = now
                if tmux.agent_gone(session):
                    agent_gone_streak += 1
                    if agent_gone_streak >= AGENT_GONE_STREAK and not agent_dead:
                        agent_dead = True
                        already = project_doc(transport).get("status") == "stopped"
                        update_subagents(settings, project_id, clear=True)
                        transport.update_project(background_agents=[])
                        transport.set_project_status("stopped", pending_question_id="")
                        if already:  # an ordinary exit: the stop hook has said so
                            log("the agent has ended; the session is already stopped")
                        else:
                            transport.write_notification(agent_gone_notice(agent), level="error")
                            log("the agent is gone and its pane is still open; wrote stopped")
                else:
                    if agent_dead:
                        log("the agent is running again")
                    agent_dead, agent_gone_streak = False, 0

            if alive and not agent_dead:
                # With room when a small terminal folds a dialog (tmux.dialog_pane).
                pane = tmux.dialog_pane(session)
                watch_for_refusal(transport, settings, agent, pane, turn_watch)
                watch_for_copilot_without_model(transport, session, agent, pane, turn_watch)
                watch_for_compact(transport, agent, pane, turn_watch)
                if agent == "scoot":
                    scoot_model_seen = watch_scoot(transport, pane, turn_watch, scoot_model_seen)

                # ── the agent's "trust this folder" dialog ─────────────────
                trust = detect.detect_trust_dialog(pane, agent)
                if trust and trust["hash"] != trust_hash:
                    trust_hash = trust["hash"]
                    if is_mobile_mode(settings):
                        trust_question_id = send_question(trust["question"], trust["options"], "permission",
                                                          f"{agent} trust dialog")
                        log(f"trust dialog sent to the phone ({trust_question_id[:8]})")
                    else:
                        trust_question_id = None
                        log("trust dialog detected (desktop mode; not forwarding)")
                elif not trust and trust_hash and (agent != "gemini" or detect.gemini_input_ready(pane)):
                    # Gone, and for Gemini (which restarts after a folder is trusted) back at
                    # its input box: a held prompt typed during the restart would be lost.
                    if trust_question_id:
                        log("trust dialog gone (answered on the desktop)")
                    own_card = trust_question_id
                    trust_question_id, trust_hash = None, None
                    flushed = flush_pending_message(transport, session, agent)
                    # Its own card only, and only while it is the one waiting: with none
                    # sent, or a newer one posted meanwhile, a hook's card may be waiting
                    # (review, 2026-12-06).
                    waiting = project_doc(transport).get("pending_question_id") if own_card else None
                    clear = bool(own_card) and (not waiting or waiting == own_card)
                    transport.set_project_status("running" if flushed else "idle",
                                                 pending_question_id="" if clear else None)

                # ── Claude Code dialog for a repository's MCP servers ──────
                mcp = detect.detect_claude_mcp_dialog(pane) if agent == "claude" else None
                if mcp and mcp["hash"] != mcp_hash:
                    mcp_hash = mcp["hash"]
                    if is_mobile_mode(settings):
                        mcp_question_id = send_question(mcp["question"], mcp["options"], "choice",
                                                        "Claude Code MCP servers")
                        log(f"MCP server dialog sent to the phone ({mcp_question_id[:8]})")
                    else:
                        mcp_question_id = None
                        log("MCP server dialog detected (desktop mode; not forwarding)")
                elif not mcp and mcp_hash:
                    if mcp_question_id:
                        retire_card(transport, mcp_question_id)
                        log("MCP server dialog gone (answered on the desktop)")
                    mcp_question_id, mcp_hash = None, None
                    flush_pending_message(transport, session, agent)

                # ── Claude Code permission prompt ──────────────────────────
                perm = detect.detect_permission_prompt(pane) or whole_menu(detect.detect_agent_menu(pane, agent))
                typed_ago = time.monotonic() - _command_typed.get(session, float("-inf"))
                if (not perm and (perm_unread or UNREAD_SCREEN_AFTER_S <= typed_ago <= UNREAD_SCREEN_WINDOW_S)
                        and not (trust_hash or mcp_hash or aq_hash or ms_hash or cn_hash)):
                    # After a command, a screen that is neither the input prompt, a running
                    # turn nor anything a reader knows: the agent changed its look. Show it
                    # as it is, so the user is not left with a session that only says "working".
                    unread = detect.unread_screen(pane, agent)
                    if unread and (perm_unread or unread["hash"] == unread_seen):
                        perm = unread
                    unread_seen = unread["hash"] if unread else ""
                from_command = bool(perm) and (bool(perm.get("unread")) or (
                    bool(perm.get("menu")) and typed_ago <= COMMAND_MENU_WINDOW_S))
                if perm and perm.get("screen") and perm["hash"] != perm_hash and hook_card_waiting(transport):
                    perm = None  # a hook's card is up; the screen's question comes after it
                if perm and perm["hash"] != perm_hash:
                    if not perm.get("arrows") and not perm.get("unread"):
                        check_claude_ui_version(settings, perm)
                    perm_hash, perm_first_seen, perm_options = perm["hash"], time.monotonic(), perm["options"]
                    perm_cursor = perm.get("cursor")
                    perm_menu = bool(perm.get("menu"))
                    perm_arrows = bool(perm.get("arrows"))
                    perm_answer_text = perm.get("answer_text") or ""
                    perm_option_keys = perm.get("option_keys") or []
                    perm_unread = bool(perm.get("unread"))
                    replaced = perm_question_id  # a card for the menu this one replaced
                    if may_auto_approve(perm):
                        tmux.send_keys(session, "1")  # first option: Yes
                        perm_question_id = None
                        log("permission prompt auto-approved (key 1)")
                        flush_pending_message(transport, session, agent)
                    elif is_mobile_mode(settings):
                        perm_local = False
                        perm_question_id = perm_card(perm)  # takes over pending_question_id
                        log(f"{'menu' if perm_menu else 'permission prompt'} sent to the phone ({perm_question_id[:8]})")
                    elif from_command:
                        perm_local = True
                        perm_question_id = perm_card(perm)
                        what = "a screen no reader knows" if perm_unread else "menu"
                        log(f"{what} after a command: sent as a card with mobile mode off ({perm_question_id[:8]})")
                    else:
                        perm_question_id = None
                        if perm.get("screen"):
                            # No card, but the session must not read idle while the agent
                            # waits on its question (2026-12-06).
                            transport.set_project_status("waiting",
                                                         last_event_summary=perm["question"].split("\n")[0][:80])
                        log("permission prompt detected (desktop mode; not forwarding)")
                    if replaced and perm_question_id is None:
                        # One menu replaced another between two polls, so the "gone" branch
                        # never ran: the old card would stay on the phone until the turn ended.
                        retire_card(transport, replaced)
                        log(f"earlier card {replaced[:8]} cleared (its menu was replaced)")
                elif perm and perm["hash"] == perm_hash:
                    # A menu's hash ignores its cursor, so follow the cursor here: an answer
                    # past option 9 walks there with arrow keys from where it was last seen.
                    perm_cursor = perm.get("cursor")
                    if time.monotonic() - perm_first_seen >= 5.0 and not perm_menu and auto_approve() \
                            and detect.is_yes_no_shaped(perm_options):
                        tmux.send_keys(session, "1")  # the earlier key may have been dropped
                        perm_first_seen = time.monotonic()
                        log("auto_approve stuck retry: resent key 1")
                elif not perm and perm_hash:
                    if perm_question_id:
                        retire_card(transport, perm_question_id)
                        log("permission prompt gone (answered on the desktop)")
                    perm_question_id, perm_hash, perm_first_seen, perm_options = None, None, 0.0, []
                    perm_menu, perm_arrows, perm_unread, unread_seen = False, False, False, ""
                    flush_pending_message(transport, session, agent)  # a message queued behind the prompt
                elif not perm and not aq_hash and agent == "claude" and now - last_mismatch_warn >= 5.0:
                    if claude_pid is None:
                        claude_pid = resolve_claude_pid(session)
                    status = claude_session_status(claude_pid) if claude_pid else None
                    if status is None and claude_pid is not None:
                        claude_pid = None  # stale pid (e.g. after /restart)
                    elif status and status.get("status") == "waiting" and status.get("waitingFor") == "permission prompt":
                        log("Claude's session state says it waits on a permission prompt that the pane detector "
                            "did not see; possible detection bug", err=True)
                        last_mismatch_warn = now

                # ── Cursor's native confirmation widget ────────────────────
                if agent == "cursor":
                    cn = detect.detect_cursor_native_prompt(pane)
                    if cn and cn["hash"] != cn_hash:
                        cn_hash, cn_session_key, cn_first_seen = cn["hash"], cn["session_key"], time.monotonic()
                        if auto_approve():
                            tmux.send_keys(session, "y")
                            cn_question_id = None
                            log("Cursor native prompt auto-approved (y)")
                        elif is_mobile_mode(settings):
                            # The pre-tool hook may already have its own question for this same
                            # prompt; never clobber the single pending_question_id.
                            if not project_doc(transport).get("pending_question_id"):
                                cn_question_id = send_question(cn["question"], cn["options"], "permission",
                                                               "Cursor native confirmation prompt")
                                log(f"Cursor native prompt sent to the phone ({cn_question_id[:8]})")
                            else:
                                cn_question_id = None
                                log("Cursor native prompt: another question is pending; deferring to the stuck retry")
                        else:
                            cn_question_id = None
                            log("Cursor native prompt detected (desktop mode; not forwarding)")
                    elif cn and cn["hash"] == cn_hash:
                        if time.monotonic() - cn_first_seen >= 5.0 and auto_approve():
                            tmux.send_keys(session, "y")
                            cn_question_id, cn_first_seen = None, time.monotonic()
                            log("Cursor native prompt stuck retry: auto_approve is now true, sent y")
                    elif not cn and cn_hash and pane.strip():  # an empty capture is not "gone"
                        if cn_question_id:
                            retire_card(transport, cn_question_id)
                            log("Cursor native prompt gone (answered on the desktop)")
                        cn_question_id, cn_hash, cn_first_seen = None, None, 0.0

                # ── AskUserQuestion, single-select ─────────────────────────
                if not perm:
                    aq = detect.detect_ask_user_question(pane)
                    if aq:
                        aq_dialog = aq if "rows" in aq else None  # its cursor is where the keys start
                    if aq and aq["hash"] != aq_hash:
                        aq_hash, aq_options = aq["hash"], aq["options"]
                        if is_mobile_mode(settings):
                            aq_question_id = send_question(aq["question"], aq["options"], "choice", "Claude Code question",
                                                           option_ids=[f"o{i}" for i in range(len(aq["options"]))])
                            log(f"AskUserQuestion sent to the phone ({aq_question_id[:8]})")
                        else:
                            aq_question_id = None
                            log("AskUserQuestion detected (desktop mode; not forwarding)")
                    elif not aq and aq_hash:
                        if aq_question_id:
                            retire_card(transport, aq_question_id)
                            log("AskUserQuestion gone (answered on the desktop)")
                        aq_question_id, aq_hash, aq_options = None, None, []

                # ── AskUserQuestion, multi-select: pick "Chat about this" for the phone ──
                if not perm:
                    ms = detect.detect_multiselect_prompt(pane)
                    if ms and ms["hash"] != ms_hash:
                        ms_hash = ms["hash"]
                        if is_mobile_mode(settings):
                            for _ in range(ms["down_presses"]):
                                tmux.send_keys(session, "Down")
                                time.sleep(0.15)
                            tmux.send_keys(session, "Enter")
                            log(f"multi-select question ({ms['label']}): auto-selected 'Chat about this' for the phone")
                        else:
                            log("multi-select question detected (desktop mode; not forwarding)")
                    elif not ms and ms_hash:
                        ms_hash = None

                # ── idle (Claude and Codex; not scoot, whose REPL is hook-managed) ──
                if (agent != "scoot" and not perm and not perm_hash and not aq_hash and not ms_hash and not cn_hash
                        and not trust_hash and not mcp_hash):
                    if detect.detect_idle_prompt(pane, agent):
                        if idle_since is None:
                            idle_since = now
                        elif idle_written and turn_never_started(prompted_at(settings, project_id), idle_written_at, now):
                            try:
                                transport.set_project_status("idle", pending_question_id="")
                                idle_written_at = now
                                log("a prompt started no turn; wrote idle again")
                            except Exception as e:  # noqa: BLE001
                                log(f"idle status write failed: {e}", err=True)
                        elif now - idle_since >= 1.5 and not idle_written:
                            try:
                                transport.set_project_status("idle", pending_question_id="")
                                idle_written = True
                                idle_written_at = now
                                log("agent at the idle prompt; wrote idle")
                            except Exception as e:  # noqa: BLE001
                                log(f"idle status write failed: {e}", err=True)
                            if agent == "claude":
                                _answer_watch.turn_ended(answer_backstop.HOOK_GRACE_S,
                                                         answer_backstop.claude_answer_reader(settings, project_id),
                                                         settings)
                    else:
                        idle_since, idle_written = None, False
                if agent == "claude":
                    _answer_watch.check(transport, agent, log)

                # ── Claude API retry loop: no Stop hook fires while retrying ─
                if agent == "claude":
                    retry = detect.detect_claude_retry(pane)
                    if retry and retry["attempt"] >= detect.CLAUDE_RETRY_ALERT_ATTEMPT:
                        h = hashlib.md5(retry["message"].encode()).hexdigest()[:8]  # the text, never the attempt number
                        if h != claude_retry_hash:
                            claude_retry_hash = h
                            msg = (f"{retry['message']}: Claude is retrying automatically "
                                   f"(attempt {retry['attempt']} of {retry['total']}). No action needed unless it keeps failing.")
                            try:
                                transport.write_event("message", {"role": "assistant", "content": msg, "agent": "claude"})
                                transport.write_notification(msg, "warning", set_running=True)
                                log(f"Claude retry state sent to the phone: {retry['message'][:60]!r}")
                            except Exception as e:  # noqa: BLE001
                                log(f"Claude retry capture failed: {e}", err=True)
                    elif not retry and pane.strip():
                        claude_retry_hash = None

                # ── Gemini: the ✦ block from the screen when its AfterAgent hook wrote none ──
                if agent == "gemini":
                    if detect.detect_gemini_idle(pane):
                        if gemini_idle_since is None:
                            gemini_idle_since = now
                        elif now - gemini_idle_since >= GEMINI_HOOK_GRACE_S and not gemini_idle_written:
                            response = detect.extract_gemini_response(pane)
                            if response and answered_since_last_prompt(transport):
                                # The hook wrote this turn's answer; the screen's copy was the
                                # second answer in the feed (2026-12-06).
                                gemini_last_hash = hashlib.md5(response.encode()).hexdigest()[:8]
                                response = ""
                                gemini_idle_written = True  # this turn is settled; no reread every tick
                            if response:
                                h = hashlib.md5(response.encode()).hexdigest()[:8]
                                if h != gemini_last_hash:
                                    try:
                                        transport.write_event("message", {"role": "assistant", "content": response,
                                                                          "agent": "gemini"}, source="screen")
                                        gemini_last_hash = h
                                        log(f"gemini response captured ({len(response)} chars)")
                                        return_owed_answer(settings, project_id, "gemini", response)
                                    except Exception as e:  # noqa: BLE001
                                        log(f"gemini response write failed: {e}", err=True)
                                gemini_idle_written = True  # an empty block is retried next tick
                    else:
                        gemini_idle_since, gemini_idle_written = None, False

                # ── Cursor: idle fallback (its stop hook can go silent) + its error block ──
                if agent == "cursor":
                    if detect.detect_cursor_idle(pane):
                        if cursor_idle_since is None:
                            cursor_idle_since = now
                        elif now - cursor_idle_since >= 1.5:
                            if not cursor_idle_written:
                                try:
                                    transport.set_project_status("idle", pending_question_id="")
                                    log("Cursor at the idle prompt; wrote idle")
                                except Exception as e:  # noqa: BLE001
                                    log(f"Cursor idle status write failed: {e}", err=True)
                                cursor_idle_written = True
                            if now - cursor_resp_check_at >= 3.0:  # response capture is never gated by the flag
                                cursor_resp_check_at = now
                                try:
                                    t_path = detect.cursor_latest_transcript(str(project_dir))
                                    response = cursor_response_from_transcript(t_path) if t_path else ""
                                    log_path = settings.sessions_dir / f"{project_id}.jsonl"
                                    if response and response != detect.last_logged_assistant_message(log_path):
                                        transport.write_event("message", {"role": "assistant", "content": response,
                                                                          "agent": "cursor"})
                                        log(f"Cursor response captured via the idle fallback ({len(response)} chars)")
                                        # A new answer is the end of a turn. "idle" is written
                                        # once per stay at the prompt, and a quick turn can
                                        # start and end with the prompt still on screen: the
                                        # session then read "running" after its answer
                                        # (2026-12-05, the second answer of a Cursor session).
                                        transport.set_project_status("idle", pending_question_id="")
                                        return_owed_answer(settings, project_id, "cursor", response)
                                    # The model sits in the session's own store; no hook is
                                    # needed, and a /model switch shows at the next idle prompt.
                                    model = cursor_session_model(cursor_session_id_of(t_path or ""))
                                    # "" is published only at the first look (it clears a label
                                    # left by an earlier session), never over a known model: a
                                    # store Cursor is writing can fail to open for one tick.
                                    if model != cursor_model and (model or cursor_model is None):
                                        transport.update_project(model=model)
                                        cursor_model = model
                                        log(f"Cursor model: {model or 'unknown'}")
                                except Exception as e:  # noqa: BLE001
                                    log(f"Cursor fallback capture failed: {e}", err=True)
                    elif pane.strip():
                        cursor_idle_since, cursor_idle_written = None, False
                    cursor_err = detect.detect_cursor_error(pane)
                    if cursor_err:
                        h = hashlib.md5(cursor_err.encode()).hexdigest()[:8]
                        if h != cursor_error_hash:
                            cursor_error_hash = h
                            try:
                                transport.write_event("message", {"role": "assistant", "content": cursor_err, "agent": "cursor"})
                                transport.write_notification(cursor_err, "warning")
                                transport.set_project_status("stopped", pending_question_id="")
                                log(f"Cursor error sent to the phone: {cursor_err[:80]!r}")
                            except Exception as e:  # noqa: BLE001
                                log(f"Cursor error capture failed: {e}", err=True)
                    elif pane.strip():
                        cursor_error_hash = None

            # ── answers from the phone ─────────────────────────────────────
            if perm_question_id:
                answer = transport.poll_perm_answer_once(perm_question_id)
                index = None if answer is None else option_index(answer, perm_options)
                if answer is not None and index is None:
                    # Nothing is sent; the same menu gets a new card on the next poll.
                    log(f"phone answer {answer[:40]!r} matched no option {perm_options}; ignored, asking again")
                    perm_question_id, perm_hash = None, None
                elif answer is not None and index is not None:
                    if perm_answer_text:
                        choice = re.sub(r"\s*\(current\)$", "", perm_options[index] if index < len(perm_options) else answer)
                        typed = perm_answer_text.format(choice)
                        transport.set_project_status("running", pending_question_id="")
                        if not forward_text(transport, session, agent, typed, turn_watch):
                            report_undelivered(transport)
                        turn_watch["slash_since"] = time.monotonic()
                        key = [typed]
                    else:
                        if perm_option_keys and index < len(perm_option_keys):
                            key = list(perm_option_keys[index])
                        else:
                            key = answer_keys(index, perm_cursor, arrows=perm_arrows)
                        for k in key:  # one call per key: a TUI can drop keys bundled in one call
                            press_key(session, agent, k)
                            if len(key) > 1:
                                time.sleep(0.12)
                        transport.set_project_status("running", pending_question_id="")
                    if perm_local:
                        # The answer to a command's own menu, sent with mobile mode off: it
                        # is not a phone taking over, and the menu it leads to (a model,
                        # then its effort) is still that command's.
                        _command_typed[session] = time.monotonic()
                    else:
                        set_mobile_mode(settings)
                    log(f"phone answered {answer!r}: sent {' '.join(key)!r}")
                    perm_question_id, perm_options = None, []  # perm_hash stays until the pane is clean
                    # "running" was just written. A view that leaves the input box in sight
                    # (Grok Build's /hooks) never broke the idle stretch, so idle would not
                    # be written again and the session stayed "Working" (2026-12-24).
                    idle_since, idle_written = None, False
                    flush_pending_message(transport, session, agent)

            if trust_question_id:
                answer = transport.poll_perm_answer_once(trust_question_id)
                if answer is not None:
                    keys = trust_answer_keys(tmux.visible_pane(session), agent, trust_hash, answer)
                    for key in keys:
                        tmux.send_keys(session, key)
                        time.sleep(0.2)
                    transport.set_project_status("running", pending_question_id="")
                    set_mobile_mode(settings)
                    log(f"phone answered the trust dialog {answer!r}: sent {' '.join(keys)!r}")
                    # trust_hash stays until the dialog is gone; the held prompt is typed then.
                    trust_question_id = None

            if mcp_question_id:
                answer = transport.poll_perm_answer_once(mcp_question_id)
                if answer is not None:
                    if not answer_mcp_dialog(session, answer):
                        log(f"MCP dialog answer {answer!r} does not apply; ignored, re-prompting")
                        mcp_question_id, mcp_hash = None, None
                    else:
                        transport.set_project_status("running", pending_question_id="")
                        set_mobile_mode(settings)
                        log(f"phone answered the MCP server dialog {answer!r}")
                        mcp_question_id = None  # mcp_hash stays until the dialog is gone
                        flush_pending_message(transport, session, agent)

            if cn_question_id:
                answer = transport.poll_perm_answer_once(cn_question_id)
                if answer is not None:
                    key = cn_session_key if answer == "Yes for this session" else detect.CURSOR_NATIVE_ANSWER_KEYS.get(answer, "n")
                    tmux.send_keys(session, key)
                    transport.set_project_status("running", pending_question_id="")
                    set_mobile_mode(settings)
                    log(f"phone answered {answer!r}: sent key {key!r} (Cursor native prompt)")
                    cn_question_id = None
                    flush_pending_message(transport, session, agent)

            if aq_question_id:
                answer = transport.poll_perm_answer_once(aq_question_id)
                if answer is not None:
                    idx = option_index(answer, aq_options)
                    if idx is None:
                        log(f"AskUserQuestion answer {answer!r} matched no option {aq_options}; ignored, re-prompting")
                        aq_question_id, aq_hash = None, None
                    else:
                        # Each key its own call: bundled keys are not registered.
                        keys = detect.ask_dialog_keys(aq_dialog, idx) if aq_dialog else ["Down"] * idx + ["Enter"]
                        for key in keys:
                            tmux.send_keys(session, key)
                            time.sleep(0.15)
                        transport.set_project_status("running", pending_question_id="")
                        set_mobile_mode(settings)
                        log(f"phone answered AskUserQuestion {answer!r}: {' '.join(keys)}")
                        aq_question_id, aq_options = None, []
                        if keys[-1] == "Space":
                            # One answer of several is ticked and the dialog stays: the next look
                            # sends it again with its ticks, also when the key was lost.
                            time.sleep(0.3)
                            aq_hash = None
                        else:
                            flush_pending_message(transport, session, agent)
        except Exception as e:  # noqa: BLE001 - the loop must survive any single tick
            log(f"detect error: {e}", err=True)

        # ── commands from the phone (every 2 s) ────────────────────────────
        if now - last_cmd_poll >= COMMAND_POLL_S and now >= backoff_until:
            last_cmd_poll = now
            try:
                collect_peer_requests(settings, project_id)
                commands = transport.poll_commands()
                for cmd in commands:  # execute, then mark done, per command (at-least-once)
                    try:
                        notice = stale_notice(cmd)
                        if notice:
                            log(f"stale command {str(cmd.get('id'))[:8]} dropped with a feed notice")
                            transport.write_notification(notice, level="error")
                            transport.mark_command_done(cmd.get("id"), ok=False)
                            continue
                        handle_command(cmd, transport, settings, session=session, agent=agent,
                                       project_dir=project_dir, project_id=project_id, turn_watch=turn_watch)
                        transport.mark_command_done(cmd.get("id"), ok=True)
                    except Exception as e:  # noqa: BLE001
                        log(f"command handler error for {str(cmd.get('id'))[:8]}: {e}", err=True)
                        transport.mark_command_done(cmd.get("id"), ok=False)
                if commands:
                    idle_since, idle_written = None, False  # a command just went in; not idle yet
                    # Any phone interaction re-checks a stuck permission prompt, bypassing the
                    # hash dedup, so the user can answer even after the first card expired.
                    stuck_pane = tmux.dialog_pane(session)
                    stuck = detect.detect_permission_prompt(stuck_pane) or whole_menu(detect.detect_agent_menu(stuck_pane, agent))
                    if stuck:
                        if perm_question_id and stuck["hash"] == perm_hash:
                            if may_auto_approve(stuck):
                                tmux.send_keys(session, "1")
                                transport.set_project_status("running", pending_question_id="")
                                perm_question_id, perm_hash = None, stuck["hash"]
                                log("auto_approve set while a question was pending: auto-approved")
                                flush_pending_message(transport, session, agent)
                            else:
                                log(f"stuck prompt already pending on the phone ({perm_question_id[:8]}); not resending")
                        elif may_auto_approve(stuck):
                            tmux.send_keys(session, "1")
                            if perm_question_id:  # a card for an earlier menu, now replaced
                                transport.set_project_status("running", pending_question_id="")
                            perm_hash, perm_question_id, perm_options = stuck["hash"], None, stuck["options"]
                            perm_menu, perm_arrows = False, False
                            log("stuck prompt auto-approved (key 1)")
                            flush_pending_message(transport, session, agent)
                        else:
                            perm_question_id = perm_card(stuck)
                            perm_hash, perm_options, perm_cursor = stuck["hash"], stuck["options"], stuck.get("cursor")
                            perm_menu, perm_arrows = bool(stuck.get("menu")), bool(stuck.get("arrows"))
                            perm_answer_text = stuck.get("answer_text") or ""
                            perm_option_keys = stuck.get("option_keys") or []
                            log(f"phone active: forwarded the stuck prompt ({perm_question_id[:8]})")
                backoff_until = 0.0
            except Exception as e:  # noqa: BLE001
                log(f"command poll error: {e}; retrying in 30 s", err=True)
                backoff_until = now + 30

        time.sleep(LOOP_SLEEP_S)

    # Do not write "stopped" here: if tmux vanished it was written in the loop, and a
    # daemon replaced by a newer one must not overwrite the newer one's status.
    log("session ending; updating computer status")
    try:
        transport.update_computer(status="offline")
    except Exception as e:  # noqa: BLE001
        log(f"could not update the stop status: {e}", err=True)
    transport.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    compat.print_anything()  # the log
    sys.stdout, sys.stderr = TimedLog(sys.stdout), TimedLog(sys.stderr)
    p = argparse.ArgumentParser(prog="aaw-daemon", description="Agents At Work Core session daemon")
    p.add_argument("--project-dir", metavar="PATH", required=True, help="the project folder the agent runs in")
    p.add_argument("--project-id", metavar="ID", default=None,
                   help="session identity (feed id, tmux name minus 'aaw-'); defaults to the folder basename")
    p.add_argument("--agent", metavar="NAME", default="claude", help="claude, codex, gemini, grok, cursor, scoot, copilot, or antigravity")
    p.add_argument("--app", action="store_true",
                   help="an app session: run the agent as a child process, with no terminal (appdaemon.py)")
    p.add_argument("--new-agent", action="store_true",
                   help="the agent was started just now (aaw start), so it waits for its first prompt")
    a = p.parse_args(argv)
    project_dir = Path(a.project_dir).resolve()
    if a.app:
        from aaw_core.appdaemon import run_app_session
        return run_app_session(load_settings(), project_dir, a.agent, a.project_id or project_dir.name)
    return run_session(load_settings(), project_dir, agent=a.agent, project_id=a.project_id, new_agent=a.new_agent)


if __name__ == "__main__":
    sys.exit(main())
