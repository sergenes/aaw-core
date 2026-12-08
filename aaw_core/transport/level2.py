"""Protocol 2 documents (docs/protocol.2.md, section 5): what the engine seals before it
leaves this computer and what it accepts from the relay at level 2.

Everything here is pure: a `Level2` holds the keys and turns documents one way or the
other. The transport calls it at its edge, so the daemon, the hooks and the supervisor
keep working with plain documents. What a phone sent is accepted only when it opens;
what does not open is dropped, never passed on as text.
"""

from __future__ import annotations

import os
import re
import time
from collections import OrderedDict
from pathlib import Path

from aaw_core import sealed
from aaw_core.sealed import FROM_COMPUTER, FROM_PHONE, NotSealed, Place

LEVEL = 2
PUSH_BODY_MAX = 300                    # characters of a question or a notice inside a push
COMMAND_MAX_AGE_MS = 30 * 86_400_000   # COMMAND_TTL_DAYS: an older prompt is not new
REQUEST_WINDOW_S = 600                 # how far a request's clock may be from ours
REQUESTS_REMEMBERED = 4096
GUEST_PREFIX = "guest_"

# The fields of a project or computer document the relay may read: it routes, pushes and
# orders by them. Every other field is sealed, so a new field is private by default.
PLAIN_PROJECT_FIELDS = frozenset({
    "project_id", "status", "agent", "model", "app", "background_agents", "last_event_ts",
    "pending_question_id", "pending_command_id", "pending_from", "pending_from_label_enc",
    "pending_from_platform", "scheduled_count", "next_scheduled_at"})
PLAIN_COMPUTER_FIELDS = frozenset({
    "computer_id", "status", "last_seen", "platform", "detected_agents", "scoot_models", "daemon_version",
    "session_pct", "weekly_pct", "extra_pct"})
# What the engine acts on and so never takes from the relay at level 2: it keeps its own copy.
TRUSTED_PROJECT_FIELDS = ("auto_approve", "pending_message", "pending_command_id", "pending_from",
                          "pending_from_label_enc", "pending_from_platform")
# Event fields the relay decides a push by.
EVENT_PUSH_FIELDS = ("kind", "level", "agent")
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def sealed_name(field: str) -> str:
    """`last_event_summary` -> `last_event_summary_s`, `scoot_errors_enc` -> `scoot_errors_s`."""
    return (field.removesuffix("_enc")) + "_s"


class Level2:
    def __init__(self, root_key_b64: str, computer_id: str):
        self.computer_id = computer_id
        self._root = root_key_b64
        self._kc = sealed.computer_key(root_key_b64)
        self._ks: dict[str, bytes] = {}
        self._rids: OrderedDict[str, float] = OrderedDict()

    def ks(self, project_id: str) -> bytes:
        key = self._ks.get(project_id)
        if key is None:
            key = self._ks[project_id] = sealed.session_key(self._root, project_id)
        return key

    def _place(self, dir_: str, project_id: str, kind: str, id_: str = "", field: str = "") -> Place:
        return Place(dir_, self.computer_id, project_id, kind, id_, field)

    # ── events ────────────────────────────────────────────────────────────────

    def seal_event(self, project_id: str, event_id: str, event_type: str, ts: int, payload: dict) -> dict:
        """The stored payload of an event: the whole event sealed, and next to it only what
        the relay pushes by."""
        key = self.ks(project_id)
        out = {"sealed": sealed.seal({"type": event_type, "ts": ts, **payload}, key,
                                     self._place(FROM_COMPUTER, project_id, "event", event_id))}
        for field in EVENT_PUSH_FIELDS:
            if payload.get(field):
                out[field] = payload[field]
        body = payload.get("question") if event_type == "question" else payload.get("message")
        if body and event_type in ("question", "notification"):
            out["push_s"] = sealed.seal({"body": str(body)[:PUSH_BODY_MAX]}, key,
                                        self._place(FROM_COMPUTER, project_id, "push", event_id))
        return out

    def open_event(self, project_id: str, doc: dict) -> dict | None:
        """The flattened entry ({id, type, ts, ...payload}) of a stored event, or None."""
        try:
            inner = sealed.open_sealed((doc.get("payload") or {}).get("sealed"), self.ks(project_id),
                                       self._place(FROM_COMPUTER, project_id, "event", str(doc.get("id") or "")))
        except (NotSealed, ValueError):
            return None
        if not isinstance(inner, dict) or inner.get("type") != doc.get("type") or inner.get("ts") != doc.get("ts"):
            return None
        return {"id": doc.get("id"), **inner}

    # ── commands and answers ──────────────────────────────────────────────────

    def seal_command(self, project_id: str, doc: dict) -> dict:
        """A plain command or answer document of this computer's own tools, sealed for the
        relay. `ts` and `deliver_at` go inside; the copies outside are for the relay."""
        kind = "answer" if doc.get("type") == "answer" else "command"
        inner = {**(doc.get("payload") or {}), "ts": doc.get("ts", 0)}
        inner.pop("args_enc", None)
        inner.pop("answer_enc", None)
        if doc.get("deliver_at"):
            inner["deliver_at"] = int(doc["deliver_at"])
        out = dict(doc)
        out["payload"] = {"sealed": sealed.seal(inner, self.ks(project_id),
                                                self._place(FROM_COMPUTER, project_id, kind, doc["id"]))}
        return out

    def open_command(self, project_id: str, doc: dict, at_ms: int | None = None) -> dict | None:
        """The plain document the daemon works with, or None when it is not a sealed
        command for this session, or too old to be new. Who sent it (`from`, `via`) stays
        as the relay stamped it; everything acted on comes from inside."""
        command_id = doc.get("id")
        if not isinstance(command_id, str) or not _ID.match(command_id):
            return None
        kind = "answer" if doc.get("type") == "answer" else "command"
        text = (doc.get("payload") or {}).get("sealed")
        inner = None
        for dir_ in (FROM_PHONE, FROM_COMPUTER):
            try:
                inner = sealed.open_sealed(text, self.ks(project_id), self._place(dir_, project_id, kind, command_id))
                break
            except (NotSealed, ValueError):
                continue
        if not isinstance(inner, dict) or not isinstance(inner.get("ts"), int):
            return None
        ts = inner.pop("ts")
        deliver_at = inner.pop("deliver_at", None)
        if deliver_at is not None and not isinstance(deliver_at, int):
            return None
        at_ms = int(time.time() * 1000) if at_ms is None else at_ms
        if max(ts, deliver_at or 0) < at_ms - COMMAND_MAX_AGE_MS:
            return None
        if kind == "command" and inner.get("command") != "text":
            return None
        out = {k: v for k, v in doc.items() if k not in ("payload", "deliver_at", "ts")}
        out["ts"] = ts
        out["payload"] = inner
        if deliver_at:
            out["deliver_at"] = deliver_at
            out.setdefault("status", "scheduled")
        return out

    # ── project and computer documents ────────────────────────────────────────

    def _seal_fields(self, fields: dict, plain: frozenset, key: bytes, project_id: str, kind: str,
                     hints: tuple = ()) -> dict:
        ts = int(time.time() * 1000)
        out = {}
        for name, value in fields.items():
            if name in plain:
                out[name] = value
                continue
            base = name.removesuffix("_enc")
            out[base + "_s"] = sealed.seal({"v": value, "ts": ts}, key,
                                           self._place(FROM_COMPUTER, project_id, kind, "", base))
            if name in hints:
                out[name] = value
        return out

    def seal_project_fields(self, project_id: str, fields: dict) -> dict:
        """`auto_approve` also goes in the clear, as a hint: the relay does not push a
        permission question the computer answers itself. Nobody acts on the hint."""
        return self._seal_fields(fields, PLAIN_PROJECT_FIELDS, self.ks(project_id), project_id, "project",
                                 hints=("auto_approve",))

    def seal_computer_fields(self, fields: dict) -> dict:
        return self._seal_fields(fields, PLAIN_COMPUTER_FIELDS, self._kc, "", "computer")

    def level_field(self) -> dict:
        return {"sec": LEVEL}

    def open_project(self, project_id: str, doc: dict) -> dict:
        """A project document as the relay holds it, with every sealed field opened under
        its own name. A field that must be sealed and came any other way is left out."""
        out = {k: v for k, v in doc.items() if k in PLAIN_PROJECT_FIELDS}
        for name, value in doc.items():
            if not name.endswith("_s") or not sealed.is_sealed(value):
                continue
            base = name[:-2]
            try:
                inner = sealed.open_sealed(value, self.ks(project_id),
                                           self._place(FROM_COMPUTER, project_id, "project", "", base))
            except (NotSealed, ValueError):
                continue
            if isinstance(inner, dict) and "v" in inner:
                out[base] = inner["v"]
        return out

    # ── requests and responses ────────────────────────────────────────────────

    def open_request(self, frame: dict, now: float | None = None) -> dict | None:
        """The request with its payload in the clear and `_seal`, what the answer is
        sealed with; None when it is not a sealed request of now, or one seen before."""
        kind = frame.get("kind")
        if not isinstance(kind, str):
            return None
        guest = kind.startswith(GUEST_PREFIX)
        scope = frame.get("scope") if guest else ""
        if guest and (not isinstance(scope, str) or not scope):
            return None
        field = kind[len(GUEST_PREFIX):] if guest else kind
        key = self.ks(scope) if guest else self._kc
        try:
            inner = sealed.open_sealed((frame.get("payload") or {}).get("sealed"), key,
                                       self._place(FROM_PHONE, scope, "request", "", field))
        except (NotSealed, ValueError):
            return None
        if not isinstance(inner, dict):
            return None
        rid, ts = inner.pop("rid", None), inner.pop("ts", None)
        now = time.time() if now is None else now
        if not isinstance(rid, str) or not _ID.match(rid) or not isinstance(ts, int):
            return None
        if abs(now - ts / 1000) > REQUEST_WINDOW_S:
            return None
        while self._rids and next(iter(self._rids.values())) < now - 2 * REQUEST_WINDOW_S:
            self._rids.popitem(last=False)
        if rid in self._rids:
            return None
        self._rids[rid] = now
        while len(self._rids) > REQUESTS_REMEMBERED:
            self._rids.popitem(last=False)
        return {**frame, "payload": inner, "_seal": {"rid": rid, "project_id": scope, "field": field}}

    def seal_response(self, request: dict, payload: dict) -> dict:
        seal = request["_seal"]
        key = self.ks(seal["project_id"]) if seal["project_id"] else self._kc
        return {"sealed": sealed.seal({**payload, "rid": seal["rid"]}, key,
                                      self._place(FROM_COMPUTER, seal["project_id"], "response", "", seal["field"]))}


# ── what this computer remembers on its own ──────────────────────────────────


class Trust:
    """The engine's own record for one session at level 2, under `<state dir>/sessions`:
    the fields it acts on (auto-approve, a queued message), which it never takes back from
    the relay, and the ids of the commands it has acted on, so one is never run twice."""

    def __init__(self, sessions_dir: Path, project_id: str):
        self._file = sessions_dir / f"{project_id}.trust.json"
        self._seen = sessions_dir / f"{project_id}.seen"

    def fields(self) -> dict:
        import json
        try:
            doc = json.loads(self._file.read_text())
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def remember(self, fields: dict) -> None:
        import json
        kept = {k: v for k, v in fields.items() if k in TRUSTED_PROJECT_FIELDS}
        if not kept:
            return
        doc = {**self.fields(), **kept}
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._file.with_suffix(f".tmp{os.getpid()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(doc, f, sort_keys=True)
            tmp.replace(self._file)
        except OSError:
            pass

    def was_done(self, command_id: str) -> bool:
        return bool(_ID.match(command_id or "")) and (self._seen / command_id).exists()

    def claim(self, command_id: str) -> bool:
        """Mark a command as acted on. False when another process, or an earlier run, has
        it already: creating the file is the one atomic step."""
        if not _ID.match(command_id or ""):
            return False
        try:
            self._seen.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self._seen / command_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            return False
        except OSError:
            return True  # a disk that cannot record must not stop the session
        return True

    def sweep(self, now: float | None = None) -> None:
        """Forget ids older than a command may be: such a command is refused by its age."""
        cutoff = (time.time() if now is None else now) - COMMAND_MAX_AGE_MS / 1000 - 86_400
        try:
            for entry in os.scandir(self._seen):
                if entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
        except OSError:
            pass
