"""Agent sessions on one computer that know about each other.

An agent proposes two things with the `aaw` command: a note for the shared knowledge
base (`aaw know add`), and a message to another session (`aaw tell`). Neither happens
until the user approves it on a card, and only the owner's answer counts, never a
guest's. The command itself returns at once: a tool call has a time limit and the user
may take longer, so a small worker process (this module's `main`) outlives the call,
asks, and acts on the answer.

A message is delivered as a prompt behind a mark that names its sender. When the
receiving agent's turn ends, its answer goes back to the sender behind an answer mark,
with no second card. That is the whole exchange one approval covers: an answer never
earns another free answer, so two agents cannot talk in a loop without the user.

With `aaw peers --cards off` a message goes out with no card. The user then sees a line
in the sender's conversation, and the safety moves to the receiver: while it answers a
message nobody reviewed, every tool of its that acts (a command, a file change, a fetch)
asks the user on a card, also with auto-approve on or with mobile mode off. Only a session
whose every tool call our hook can hold is reached this way, and only a few times between
two prompts of the user's own: past that the card is back.

The card is the agreed road for well-behaved agents and the user's view of what crosses
between sessions. It is not a security wall: an agent with a shell could type into
another session's terminal. The agent's own permission system is that wall."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from aaw_core import compat
from aaw_core.config import Settings, load_settings
from aaw_core.host import knowledge, sessions, state

MAX_MESSAGE = 4000  # characters; a longer hand-off belongs in a file the message names
ASK_TIMEOUT_S = 600  # no answer on the card means no
TURN_WAIT_S = 600  # how long the worker waits for the sender's turn to end before asking
SETTLE_S = 3.0  # after the turn ends the daemon writes "idle" once; ask after that write
CARD_CHECK_S = 3.0  # how often the worker looks whether its card is still the session's pending one
ANSWER_WAIT_S = 2 * 3600  # an answer that takes longer is dropped
GUEST_RETRIES = 3
MAX_QUEUE = 10  # proposals one session may have waiting; the user answers them one card at a time
QUEUE_CHECK_S = 2.0  # how often a queued worker looks whether its turn has come
SEND, DONT_SEND = "Send", "Don't send"
SAVE, DONT_SAVE = "Save", "Don't save"
REMOVE, KEEP = "Remove", "Keep"

# Agents whose hook fires before every tool that acts, in each of their modes, and can
# refuse it. Copilot's fires only when Copilot itself would ask, Cursor's not for every
# file change, and a session without a terminal has no hook at all: those keep the card.
HELD_AGENTS = ("claude", "codex", "gemini", "grok", "scoot", "antigravity")
MAX_UNREVIEWED = 3  # messages one session may send with no card since the user's own last prompt

OFF_HINT = ("Messages between agents and note proposals are off on this computer. "
            "The user turns them on with `aaw peers on` or in the Mac app's menu.")


def label(agent: str, project: str) -> str:
    """ "Claude in agent-bridge": how one session is named to the user and to another agent."""
    return f"{(agent or 'agent').capitalize()} in {project}"


def message_mark(agent: str, project: str) -> str:
    return f"[from {label(agent, project)}, approved by the user]"


def unreviewed_mark(agent: str, project: str) -> str:
    """The mark of a message that went out with no card. Until 0.1.45 it ended with
    ", not reviewed by the user": words on every message, in the receiver's context and on
    the user's screen. The instructions say what a mark without "approved" means."""
    return f"[from {label(agent, project)}]"


ENGINE_PROMPTS = ("[from ", "[answer from ", "[aaw] ")  # prompts no person typed


def answer_mark(agent: str, project: str) -> str:
    return f"[answer from {label(agent, project)}]"


def notice(text: str) -> str:
    """A prompt the engine itself types into a session about a proposal's fate."""
    return f"[aaw] {text}"


# ── the other sessions ───────────────────────────────────────────────────────


def others(settings: Settings, me: str = "") -> list[dict]:
    """Every running session, most recently used first: id, agent, folder, status and
    whether it is the caller's own.

    An agent that runs its commands in a sandbox (Codex) cannot reach tmux from there, so
    tmux lists nothing. The host's own record of the sessions is readable from a sandbox,
    and stands in: every session it does not call stopped. Delivery checks again, from
    outside the sandbox."""
    docs = state.read_projects(state.mirror_dir(settings.state_dir))
    live = sessions.list_sessions()
    rows = []
    if live:
        for s in live:
            doc = docs.get(s.project) or {}
            rows.append({
                "id": s.project, "agent": sessions.session_agent(s.project) or doc.get("agent") or "",
                "path": s.path, "status": doc.get("status") or "running",
                "last_event_ts": int(doc.get("last_event_ts") or 0), "me": s.project == me,
            })
    else:
        for project, doc in docs.items():
            if (doc.get("status") or "stopped") == "stopped":
                continue
            rows.append({
                "id": project, "agent": doc.get("agent") or "", "path": doc.get("project_path") or "",
                "status": doc.get("status"), "last_event_ts": int(doc.get("last_event_ts") or 0),
                "me": project == me,
            })
    for r in rows:
        # Two agents on one folder are two sessions (session_id.py): a question about the
        # project reaches the one that is named, so each row says who else is there.
        r["shares_folder_with"] = sorted(o["id"] for o in rows if o is not r and r["path"] and o["path"] == r["path"])
    return sorted(rows, key=lambda r: (-r["last_event_ts"], r["id"]))


def is_running(settings: Settings, project: str, me: str = "") -> bool:
    return any(r["id"] == project for r in others(settings, me))


# ── requests and the worker that carries them out ────────────────────────────


def _dir(settings: Settings, kind: str) -> Path:
    return settings.state_dir / "peer" / kind


def _outbox_parent() -> Path:
    """/tmp on macOS and Linux (a sandboxed Codex may write there); Windows has no /tmp."""
    if compat.WINDOWS:
        import tempfile
        return Path(tempfile.gettempdir())
    return Path("/tmp")


def outbox(settings: Settings) -> Path:
    """Where a command that cannot write the state dir leaves its request: a sandboxed
    agent (Codex) may write under /tmp and nowhere in the home folder. The session's
    daemon, outside the sandbox, picks the request up. One folder per user and state dir."""
    tag = hashlib.sha256(str(settings.state_dir).encode()).hexdigest()[:8]
    return Path(os.environ.get("AAW_OUTBOX_DIR") or str(_outbox_parent() / f"aaw-outbox-{compat.uid() or 0}-{tag}"))


def _own_dir(path: Path) -> bool:
    """A real folder of this user's that nobody else can write: /tmp is shared, and a
    folder or link someone else put there is not a place to read requests from."""
    try:
        st = path.lstat()
    except OSError:
        return False
    import stat
    return stat.S_ISDIR(st.st_mode) and compat.owned_by_me(st) and not compat.others_can_write(st)


def _stale_before() -> float:
    """A request file not touched since then belongs to a worker that died: one card lives
    at most this long, and a worker that waits its turn keeps touching its file."""
    return time.time() - (TURN_WAIT_S + ASK_TIMEOUT_S * (GUEST_RETRIES + 1) + 60)


def _waiting(settings: Settings, project: str, folders: list[Path]) -> list[tuple[float, str, Path]]:
    """This session's requests in the given folders, oldest first. A dead worker's
    leftover is removed on the way, so it cannot block the session for good."""
    limit, found = _stale_before(), []
    for f in (f for folder in folders for f in folder.glob("*.json")):
        try:
            if f.stat().st_mtime < limit:
                f.unlink(missing_ok=True)
                continue
            request = json.loads(f.read_text(encoding="utf-8"))
            if request.get("from") == project:
                found.append((float(request.get("ts") or 0), f.name, f))
        except (OSError, ValueError, TypeError):
            continue
    return sorted(found)


def pending_count(settings: Settings, project: str) -> int:
    """How many proposals of this session wait for the user, asked or queued."""
    box = outbox(settings)
    return len(_waiting(settings, project, [_dir(settings, "requests"), *([box] if _own_dir(box) else [])]))


def pending_request(settings: Settings, project: str) -> bool:
    """Whether this session already has a proposal waiting for the user."""
    return pending_count(settings, project) > 0


def queued(settings: Settings, project: str) -> list[dict]:
    """This session's requests that still wait, oldest first."""
    box, found = outbox(settings), []
    for _, _, path in _waiting(settings, project, [_dir(settings, "requests"), *([box] if _own_dir(box) else [])]):
        try:
            found.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue  # its worker finished between the two reads
    return found


def may_follow(settings: Settings, request: dict, waiting: list[dict]) -> bool:
    """Whether this message may queue behind the session's waiting requests. A message with
    a card ends the turn and waits for the user, so those stay one at a time. One with no
    card is in the queue only until its worker has typed it into the receiver: an agent
    that asks three sessions in one turn was refused the second message for those few
    seconds, and then asked them one after another (seen 2026-12-23)."""
    if any(r.get("kind") != "tell" or card_needed(settings, r) for r in waiting):
        return False
    return not card_needed(settings, request, ahead=len(waiting))


# A session has one pending question, so its proposals are asked one card at a time: each
# has its own worker, and a worker asks only while it holds the session's lock.


def _lock_path(settings: Settings, project: str) -> Path:
    folder = _dir(settings, "requests")
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{hashlib.sha256(project.encode()).hexdigest()[:16]}.lock"


def _lock_holder_alive(lock: Path) -> bool:
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if compat.WINDOWS:  # kill -0 is Ctrl+C there; see compat.pid_alive
        return compat.pid_alive(pid)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def my_turn(settings: Settings, path: Path, project: str) -> bool:
    """Take the session's lock if this request is the oldest one waiting. True means the
    caller asks now and calls release_turn() afterwards."""
    lock = _lock_path(settings, project)
    if lock.exists() and not _lock_holder_alive(lock):
        lock.unlink(missing_ok=True)
    waiting = _waiting(settings, project, [_dir(settings, "requests")])
    if waiting and waiting[0][2] != path:
        return False
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    return True


def release_turn(settings: Settings, project: str) -> None:
    _lock_path(settings, project).unlink(missing_ok=True)


def wait_my_turn(settings: Settings, path: Path, project: str) -> None:
    """Block until this request may be asked. The file is touched on every look, which is
    what tells a queued request from a dead worker's leftover."""
    while not my_turn(settings, path, project):
        try:
            os.utime(path)
        except OSError:
            pass
        time.sleep(QUEUE_CHECK_S)


def submit(settings: Settings, request: dict) -> Path:
    """Leave a request and start the worker that asks the user about it. From inside a
    sandbox the state dir cannot be written and a worker started here could not reach the
    relay: the request then goes to the outbox, and the session's daemon starts the worker."""
    body = json.dumps({**request, "ts": time.time()})
    name = f"{uuid.uuid4().hex}.json"
    try:
        folder = _dir(settings, "requests")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(body, encoding="utf-8")
    except OSError:
        box = outbox(settings)
        box.mkdir(mode=0o700, exist_ok=True)
        if not _own_dir(box):
            raise
        path = box / name
        path.write_text(body, encoding="utf-8")
        return path
    start_worker(settings, path)
    return path


REQUEST_KINDS = ("tell", "know_add", "know_remove")


def collect_outbox(settings: Settings, project: str) -> int:
    """The daemon's part: take this session's requests out of the outbox and start a
    worker for each. A request names its sender, and a daemon takes only its own
    session's, so a session speaks for itself alone. Returns how many were taken."""
    box = outbox(settings)
    if not _own_dir(box):
        return 0
    taken = 0
    for f in sorted(box.glob("*.json")):
        try:
            if f.is_symlink() or f.stat().st_size > 64 * 1024:
                f.unlink(missing_ok=True)
                continue
            request = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(request, dict) or request.get("from") != project:
                continue
            f.unlink(missing_ok=True)
            if request.get("kind") not in REQUEST_KINDS or len(str(request.get("text") or "")) > MAX_MESSAGE:
                continue
            folder = _dir(settings, "requests")
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f.name
            path.write_text(json.dumps(request), encoding="utf-8")
            start_worker(settings, path)
            taken += 1
        except (OSError, ValueError):
            continue
    return taken


def start_worker(settings: Settings, path: Path) -> None:
    """The worker is its own process group: it must outlive the tool call, or the daemon
    tick, that started it."""
    log = settings.logs_dir / "peers.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        compat.popen_detached([sys.executable, "-m", "aaw_core.host.peers", str(path)],
                              stdin=subprocess.DEVNULL, stdout=out, stderr=out)


def _log(settings: Settings, msg: str) -> None:
    from aaw_core.hooks.common import hook_log
    hook_log(settings, "peers", msg)


def _wait_for_turn_end(transport, wait_s: float = TURN_WAIT_S) -> str:
    """The sender's status once its turn is over (or after the wait). The card goes out
    after the turn because the end of a turn clears the session's pending question, and
    a card sent before it would vanish from the phone."""
    end = time.time() + wait_s
    status = "running"
    while time.time() < end:
        try:
            status = transport.get_project().get("status") or "running"
        except Exception:  # noqa: BLE001 - a failed read is not a reason to give up the request
            status = "running"
        if status != "running":
            time.sleep(SETTLE_S)
            break
        time.sleep(2)
    return status


def _await_answer(transport, timeout_s: float) -> str | None:
    """Wait for the answer, keeping the card on the phone meanwhile. The session is idle
    while it waits, and the daemon's idle write (or a late Stop) clears the session's
    pending question; a card that is no longer pending disappears from the phone, so it is
    put back as the pending one."""
    deadline = time.time() + timeout_s
    question_id = getattr(transport, "_question_id", None)
    while time.time() < deadline:
        answer = transport.poll_answer(min(deadline, time.time() + CARD_CHECK_S))
        if answer is not None:
            return answer
        try:
            if question_id and transport.get_project().get("pending_question_id") != question_id:
                transport.set_project_status("waiting", pending_question_id=question_id)
        except Exception:  # noqa: BLE001, S110 - the next look tries again
            pass
    return None


def ask(transport, project: str, agent: str, question: str, context: str, options: list[str],
        timeout_s: float | None = None) -> str | None:
    """Put a card to the user and return the owner's answer, or None when nobody
    answered. A guest of a shared session sees the card too; their answer is not the
    owner's, so the card is put again."""
    timeout_s = ASK_TIMEOUT_S if timeout_s is None else timeout_s
    for _ in range(GUEST_RETRIES + 1):
        transport.send_question(project=project, agent=agent, question=question, context=context,
                                options=options, kind="choice", timeout_s=int(timeout_s))
        answer = _await_answer(transport, timeout_s)
        if answer is None:
            return None
        if not getattr(transport, "last_answer_from", None):
            return answer
        transport.write_notification("Only the owner of this computer can approve this. Asking again.", "info")
    return None


# ── what the sessions said to each other ─────────────────────────────────────
# One file on this computer, never sent anywhere: every message an agent proposed (sent
# after a card, sent with no card, or not sent) and every answer, whole. With the card
# gone it is where the user reads what crossed between sessions (`aaw peers log`, the Mac
# app's window), and they empty it when they like.

MAX_LOG_BYTES = 2_000_000  # past it the older half goes


def conversations_path(settings: Settings) -> Path:
    return settings.state_dir / "peer" / "conversations.jsonl"


def record(settings: Settings, kind: str, sender: tuple[str, str], receiver: tuple[str, str], text: str,
           **more) -> None:
    """Append one line: kind is "message", "answer" or "not_sent"; sender and receiver are
    (session, agent). Never raises: the exchange matters more than its record."""
    try:
        path = conversations_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts_ms": int(time.time() * 1000), "kind": kind, "from": sender[0],
                           "from_agent": sender[1], "to": receiver[0], "to_agent": receiver[1],
                           "text": text, **more}, ensure_ascii=False) + "\n"
        if path.exists() and path.stat().st_size + len(line) > MAX_LOG_BYTES:
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            path.write_text("".join(lines[len(lines) // 2:]), encoding="utf-8")
        new = not path.exists()
        with path.open("a", encoding="utf-8") as f:
            f.write(line)
        if new and not compat.WINDOWS:
            os.chmod(path, 0o600)
    except OSError:
        pass


def conversations(settings: Settings) -> list[dict]:
    """Every recorded line, oldest first; a line that cannot be read is left out."""
    try:
        lines = conversations_path(settings).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def clear_conversations(settings: Settings) -> int:
    """Empty the record. Returns how many lines it held."""
    count = len(conversations(settings))
    conversations_path(settings).unlink(missing_ok=True)
    return count


def _ends(request: dict) -> tuple[tuple[str, str], tuple[str, str]]:
    return (request["from"], request.get("agent") or ""), (request["to"], request.get("to_agent") or "")


# ── a message with no card ───────────────────────────────────────────────────


SESSION_TAIL_BYTES = 512_000  # how much of a session's own log is read for its last prompts


def _recent_prompts(settings: Settings, project: str) -> list[dict]:
    """The prompts in the end of a session's log, oldest first. A session's log grows
    for as long as the session lives, and this runs before a tool call, so only its end
    is read. A prompt further back counts as unknown, which every caller takes as the
    careful case: the card comes back, the turn stays held."""
    path = settings.sessions_dir / f"{project}.jsonl"
    try:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - SESSION_TAIL_BYTES))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if size > SESSION_TAIL_BYTES:
        lines = lines[1:]  # the first line began before the part that was read
    out = []
    for line in lines:
        if '"user"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") == "message" and e.get("role") == "user" and not e.get("question_id"):
            out.append(e)
    return out


def _sent_path(settings: Settings, project: str) -> Path:
    return _dir(settings, "unreviewed") / f"{project}.json"


def _sent_since_the_user_spoke(settings: Settings, project: str) -> list[int]:
    """When this session sent messages with no card, after the last prompt a person gave it."""
    try:
        sent = [int(t) for t in json.loads(_sent_path(settings, project).read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return []
    spoke = max((int(e.get("ts") or 0) for e in _recent_prompts(settings, project)
                 if not str(e.get("content") or "").startswith(ENGINE_PROMPTS)), default=0)
    return [t for t in sent if t > spoke]


def card_needed(settings: Settings, request: dict, ahead: int = 0) -> str:
    """Why this message still needs its card, or "" when it may go out without one.
    `ahead` is how many messages of the sender are queued before it and will go out first."""
    if not settings.peers_unattended:
        return "messages wait for a card"
    target, target_agent = request["to"], request.get("to_agent") or ""
    if target_agent not in HELD_AGENTS:
        return f"{target_agent or 'that agent'} cannot be held to asking before it acts"
    if sessions.was_app_session(settings, target, target_agent):
        return "a session without a terminal cannot be held to asking before it acts"
    if len(_sent_since_the_user_spoke(settings, request["from"])) + ahead >= MAX_UNREVIEWED:
        return f"{MAX_UNREVIEWED} messages went out since the user last spoke here"
    return ""


def _note_sent(settings: Settings, project: str) -> None:
    sent = _sent_since_the_user_spoke(settings, project) + [int(time.time() * 1000)]
    path = _sent_path(settings, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sent), encoding="utf-8")


def unreviewed_turn(settings: Settings, project: str, now: float | None = None) -> bool:
    """True while this session owes an answer to a message the user did not review: until
    that turn ends, auto-approve does not count and every tool that acts is asked."""
    now = time.time() if now is None else now
    held = [o for o in _owed(settings, project)
            if o.get("unreviewed") and now * 1000 - o.get("ts_ms", 0) <= ANSWER_WAIT_S * 1000]
    if not held:
        return False
    # The user's own prompt after the message starts a turn of the user's: theirs to rule.
    prompts = _recent_prompts(settings, project)
    if not prompts:
        return True  # typed in and not logged yet
    last_ts, last = prompts[-1].get("ts", 0), str(prompts[-1].get("content") or "")
    # Not read yet (it waits behind a turn that still runs), or the turn that reads it.
    return any(last_ts < o.get("ts_ms", 0) or last.startswith(o.get("mark", "\0")) for o in held)


def send_unreviewed(settings: Settings, request: dict, transport, open_transport) -> str:
    """Deliver with no card and show the user what went out, in the sender's conversation."""
    target, target_agent = request["to"], request.get("to_agent") or ""
    outcome = deliver(settings, request, open_transport, reviewed=False)
    if outcome:
        transport.write_command(notice(f"Your message to {target} was not delivered: {outcome}."))
        record(settings, "not_sent", *_ends(request), request["text"], reviewed=False, why=outcome)
        return f"not delivered: {outcome}"
    _note_sent(settings, request["from"])
    record(settings, "message", *_ends(request), request["text"], reviewed=False)
    text = " ".join(request["text"].split())
    transport.write_notification(
        f"{label(request.get('agent') or '', request['from'])} asked {label(target_agent, target)} "
        f"with no card: {text[:400]}{'…' if len(text) > 400 else ''}", "info")
    return "sent with no card"


def run_request(settings: Settings, request: dict, open_transport) -> str:
    """Ask about one request and act on the answer. Returns what happened, for the log.
    `open_transport(settings, project)` gives a connected relay transport or None."""
    sender, agent, kind = request["from"], request.get("agent") or "", request["kind"]
    who = label(agent, sender)
    transport = open_transport(settings, sender)
    if transport is None:
        return "not linked to a relay: nobody can be asked"
    try:
        if kind == "tell" and not card_needed(settings, request):
            return send_unreviewed(settings, request, transport, open_transport)
        before = _wait_for_turn_end(transport)
        if kind == "tell":
            target, target_agent, text = request["to"], request.get("to_agent") or "", request["text"]
            answer = ask(transport, sender, agent, f"{who} wants to message {label(target_agent, target)}",
                         text, [SEND, DONT_SEND])
            if answer == SEND:
                outcome = deliver(settings, request, open_transport)
                if outcome:
                    transport.write_command(notice(f"Your message to {target} was not delivered: {outcome}."))
                    record(settings, "not_sent", *_ends(request), text, reviewed=True, why=outcome)
                    result = f"not delivered: {outcome}"
                else:
                    transport.write_notification(f"Message sent to {label(target_agent, target)}", "info")
                    record(settings, "message", *_ends(request), text, reviewed=True)
                    result = "sent"
            else:
                why = "the user did not approve it" if answer else "the user did not answer"
                transport.write_command(notice(f"Your message to {target} was not sent: {why}."))
                record(settings, "not_sent", *_ends(request), text, reviewed=True, why=why)
                result = f"not sent: {why}"
        elif kind == "know_add":
            note = knowledge.Note(**request["note"])
            answer = ask(transport, sender, agent, f"{who} wants to save a note: {note.title}",
                         f"{note.description}\n\n{note.body}".strip()
                         + "\n\nEvery agent on this computer can read a saved note.", [SAVE, DONT_SAVE])
            if answer == SAVE:
                knowledge.write(settings, note)
                transport.write_notification(f"Note saved: {note.name}", "info")
                result = "saved"
            else:
                result = "not saved"
        elif kind == "know_remove":
            name = request["name"]
            note = knowledge.read(settings, name)
            answer = ask(transport, sender, agent, f"{who} wants to remove the note: {name}",
                         (note.body if note else ""), [REMOVE, KEEP])
            if answer == REMOVE and knowledge.remove(settings, name):
                transport.write_notification(f"Note removed: {name}", "info")
                result = "removed"
            else:
                result = "kept"
        else:
            result = f"unknown request kind {kind!r}"
        # An answer marks the session "running"; it was idle when we asked, and still is.
        transport.set_project_status(before if before in ("idle", "waiting", "stopped") else "idle",
                                     pending_question_id="")
        return result
    finally:
        transport.stop()


def deliver(settings: Settings, request: dict, open_transport, reviewed: bool = True) -> str:
    """Type the message into the receiving session and note that its answer is owed to the
    sender, and whether the user saw the message. Returns "" when delivered, else why not."""
    target = request["to"]
    if not sessions.session_alive(target):
        return f"{target} is not running any more"
    receiver = open_transport(settings, target)
    if receiver is None:
        return "the relay could not be reached"
    try:
        mark = (message_mark if reviewed else unreviewed_mark)(request.get("agent") or "", request["from"])
        with _owed_file(settings, target) as owed:
            owed.append({"to": request["from"], "to_agent": request.get("agent") or "", "mark": mark,
                         "ts_ms": int(time.time() * 1000), **({} if reviewed else {"unreviewed": True})})
        receiver.write_command(f"{mark} {request['text']}{_neighbours_line(settings, target)}")
        receiver.flush()
    finally:
        receiver.stop()
    return ""


# ── the answer on its way back ───────────────────────────────────────────────


def _owed(settings: Settings, project: str) -> list[dict]:
    """The answers this session owes, oldest first. Until 0.1.39 the file held one."""
    try:
        data = json.loads((_dir(settings, "awaiting") / f"{project}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data if isinstance(data, list) else [data]
    return [r for r in rows if isinstance(r, dict)]


@contextmanager
def _owed_file(settings: Settings, project: str):
    """The list of answers a session owes, to change in place: read and written back under
    one lock, since two senders' workers and the receiver's Stop hook all change it. The
    file is there only while something is owed (the tool hook looks for it)."""
    folder = _dir(settings, "awaiting")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{project}.json"
    with (folder / ".lock").open("a+", encoding="utf-8") as lock, compat.locked(lock):
        owed = _owed(settings, project)
        yield owed
        if owed:
            path.write_text(json.dumps(owed), encoding="utf-8")
        else:
            path.unlink(missing_ok=True)


def forget_owed(settings: Settings, project: str) -> int:
    """Drop the answers a session owes: its agent ended or starts anew, and no turn of the
    next one answers a message the last one read. Left in place (until 0.1.44), the first
    turn of a session started again went to a sender as the answer to an old message.
    Returns how many were dropped."""
    if not (_dir(settings, "awaiting") / f"{project}.json").exists():
        return 0
    with _owed_file(settings, project) as owed:
        dropped = len(owed)
        owed.clear()
    if dropped:
        _log(settings, f"{project}: {dropped} owed answer{'s' if dropped != 1 else ''} dropped, its agent ended or started anew")
    return dropped


def owed_answers(settings: Settings, project: str, log_entries: list[dict], now: float | None = None) -> list[dict]:
    """What the turn that just ended settles: every answer that waited too long (marked
    ``expired``), and the one answer this turn gave, when the newest prompt in the
    session's log is a sender's message. A turn that was already running when a message
    arrived ends first, and owes nothing yet. Each is taken off the list.

    Several sessions may have written to this one before it answered. Each message is a
    prompt of its own, so each gets the answer of its own turn: the oldest one owed to the
    sender whose mark the prompt carries."""
    now = time.time() if now is None else now
    # An answer to a card is logged as the user's words too ("Yes" to a tool approval in
    # the middle of the turn): it carries the question's id, and it is not a prompt.
    prompts = [e for e in log_entries if e.get("type") == "message" and e.get("role") == "user"
               and not e.get("question_id")]
    last = prompts[-1] if prompts else None
    settled: list[dict] = []
    if not (_dir(settings, "awaiting") / f"{project}.json").exists():
        return settled
    with _owed_file(settings, project) as owed:
        for o in list(owed):
            if now * 1000 - o.get("ts_ms", 0) > ANSWER_WAIT_S * 1000:
                owed.remove(o)
                settled.append({**o, "expired": True})
        if last is not None:
            content = str(last.get("content") or "")
            for o in owed:
                if o.get("ts_ms", 0) <= last.get("ts", 0) and content.startswith(o.get("mark", "\0")):
                    owed.remove(o)
                    settled.append(o)
                    break
    return settled


def owed_answer(settings: Settings, project: str, log_entries: list[dict], now: float | None = None) -> dict | None:
    """The first of `owed_answers`, or None."""
    settled = owed_answers(settings, project, log_entries, now)
    return settled[0] if settled else None


def _neighbours_line(settings: Settings, project: str) -> str:
    """One more line for a message to a session that shares its folder: the answer comes
    from one agent, and the other's work is in the same files."""
    try:
        shared = next((r.get("shares_folder_with") or [] for r in others(settings) if r["id"] == project), [])
    except Exception:  # noqa: BLE001 - a line of context must not stop a delivery
        shared = []
    if not shared:
        return ""
    names = ", ".join(shared)
    return (f"\n[aaw] {'Another agent session works' if len(shared) == 1 else 'Other agent sessions work'} "
            f"in this folder too: {names}. Say so if your answer covers work that may be theirs.")


def return_answer(settings: Settings, project: str, agent: str, response_text: str, open_transport) -> str:
    """Called when a session's turn ends (the Stop hook): if that turn answered another
    agent's message, type the answer into the sender's session. Returns what was done,
    "" when nothing was owed. Never raises: a hook must not fail on this."""
    try:
        from aaw_core.transport.base import LocalLog
        if not (_dir(settings, "awaiting") / f"{project}.json").exists():
            return ""
        done = [_return_one(settings, project, agent, response_text, owed, open_transport)
                for owed in owed_answers(settings, project, LocalLog(settings.sessions_dir, project).read())]
        return "; ".join(done)
    except Exception as e:  # noqa: BLE001
        return f"answer not returned: {e}"


def _return_one(settings: Settings, project: str, agent: str, response_text: str, owed: dict, open_transport) -> str:
    sender = owed["to"]
    if owed.get("expired"):
        text = notice(f"No answer came from {project} within {ANSWER_WAIT_S // 3600} hours.")
    elif not response_text.strip():
        text = notice(f"{project} read your message and finished its turn without an answer.")
    else:
        body = response_text.strip()
        if len(body) > MAX_MESSAGE:
            body = body[:MAX_MESSAGE] + "\n[the answer was cut here; ask for the rest or for a file]"
        text = f"{answer_mark(agent, project)} {body}"
        record(settings, "answer", (project, agent), (sender, owed.get("to_agent") or ""), body,
               reviewed=not owed.get("unreviewed"))
    if not sessions.session_alive(sender):
        return f"answer for {sender} dropped: it is not running"
    transport = open_transport(settings, sender)
    if transport is None:
        return f"answer for {sender} dropped: no relay"
    try:
        transport.write_command(text)
        transport.flush()
    finally:
        transport.stop()
    return f"answer returned to {sender}"


def main(argv: list[str] | None = None) -> int:
    """The worker: `python -m aaw_core.host.peers <request file>`."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        return 2
    path = Path(argv[0])
    settings = load_settings()
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _log(settings, f"unreadable request {path.name}: {e}")
        return 1
    from aaw_core.hooks.common import open_transport
    sender = str(request.get("from") or "")
    try:
        wait_my_turn(settings, path, sender)
        result = run_request(settings, request, open_transport)
    except Exception as e:  # noqa: BLE001 - the log is the only place a worker can say what went wrong
        result = f"failed: {e}"
    finally:
        path.unlink(missing_ok=True)
        release_turn(settings, sender)
    _log(settings, f"{request.get('kind')} from {request.get('from')}: {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
