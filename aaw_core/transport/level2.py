"""Protocol 2 documents (docs/protocol.2.md, section 5): what the engine seals before it
leaves this computer and what it accepts from the relay at level 2.

Everything here is pure: a `Level2` holds the keys and turns documents one way or the
other. The transport calls it at its edge, so the daemon, the hooks and the supervisor
keep working with plain documents. What a phone sent is accepted only when it opens;
what does not open is dropped, never passed on as text.
"""

from __future__ import annotations

import base64
import hmac
import json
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
REVOKED_REMEMBERED = 256
GUEST_LABEL_MAX = 64
OWNER = "owner"                        # `_by` of a command an owner's phone or this computer signed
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
    def __init__(self, root_key_b64: str, computer_id: str, sessions_dir: Path | None = None):
        self.computer_id = computer_id
        self._root = root_key_b64
        self._kc = sealed.computer_key(root_key_b64)
        self._ko: dict[str, bytes] = {}
        self._ks: dict[tuple[str, int], bytes] = {}
        self._rids: OrderedDict[str, float] = OrderedDict()
        # Where each session's guests and key epoch are kept (`Guests`). Without it every
        # session is at epoch 0, which is right for a computer that never removed a guest.
        self._sessions_dir = sessions_dir
        self._epochs: dict[str, tuple[int, int]] = {}  # project -> (the record's mtime, its epoch)

    def epoch(self, project_id: str) -> int:
        """The epoch of the session's key now. Another process (the supervisor) moves it,
        so it is read from the record whenever that changed."""
        if self._sessions_dir is None or not project_id:
            return 0
        guests = Guests(self._sessions_dir, project_id)
        try:
            stamp = guests.file.stat().st_mtime_ns
        except (OSError, ValueError):
            return 0
        held = self._epochs.get(project_id)
        if held is None or held[0] != stamp:
            held = self._epochs[project_id] = (stamp, guests.epoch())
        return held[1]

    def ks(self, project_id: str, epoch: int | None = None) -> bytes:
        epoch = self.epoch(project_id) if epoch is None else epoch
        key = self._ks.get((project_id, epoch))
        if key is None:
            key = self._ks[(project_id, epoch)] = sealed.session_key(self._root, project_id, epoch)
        return key

    def ko(self, project_id: str) -> bytes:
        key = self._ko.get(project_id)
        if key is None:
            key = self._ko[project_id] = sealed.owner_key(self._root, project_id)
        return key

    def _proof(self, key: bytes, project_id: str, kind: str, command_id: str, inner: dict) -> str:
        """The proof of section 9 for what `inner` (with its `ts`) says."""
        first, second = ((inner.get("question_id"), inner.get("answer")) if kind == "answer"
                         else (inner.get("args"), ""))
        return sealed.proof(key, self.computer_id, project_id, kind, command_id, inner.get("ts") or 0,
                            inner.get("deliver_at") or 0, str(first or ""), str(second or ""))

    def _writer(self, project_id: str, kind: str, command_id: str, inner: dict, by) -> str | None:
        """Who a command's proof names: "owner" (an owner's phone, or this computer), a
        guest's id, "" without a proof (a phone before 2.21), None for a proof that does
        not hold or names somebody who is not a guest of the session now."""
        if by is None:
            return ""
        if not isinstance(by, dict) or not isinstance(by.get("m"), str):
            return None
        guest = by.get("g")
        if guest is None:
            key, who = self.ko(project_id), OWNER
        elif (isinstance(guest, str) and self._sessions_dir is not None
              and guest in Guests(self._sessions_dir, project_id).guests()):
            key, who = sealed.guest_key(self._root, project_id, guest), guest
        else:
            return None
        return who if hmac.compare_digest(by["m"], self._proof(key, project_id, kind, command_id, inner)) else None

    def _seal_s(self, value, project_id: str, kind: str, id_: str = "", field: str = "",
                dir_: str = FROM_COMPUTER) -> str:
        """Seal with the session's key of now."""
        epoch = self.epoch(project_id)
        return sealed.seal(value, self.ks(project_id, epoch), self._place(dir_, project_id, kind, id_, field),
                           epoch=epoch)

    def _open_s(self, text, project_id: str, kind: str, id_: str = "", field: str = "",
                dir_: str = FROM_COMPUTER, current_only: bool = False):
        """Open with the session key the string names. What this computer wrote opens at
        any epoch it has been through; what a phone wrote only at the one of now, since an
        older key is one a removed guest still holds."""
        epoch = sealed.epoch_of(text)
        current = self.epoch(project_id)
        if epoch > current or (current_only and epoch != current):
            raise NotSealed("not a key of this session now")
        return sealed.open_sealed(text, self.ks(project_id, epoch), self._place(dir_, project_id, kind, id_, field))

    def guest_slips(self, project_id: str, guests: list[str]) -> dict:
        """`guest_keys` of a project document: for every guest, the session's keys sealed
        with that guest's own key. A removed guest has no slip for the epochs after it."""
        current = self.epoch(project_id)
        keys = {str(e): base64.urlsafe_b64encode(self.ks(project_id, e)).rstrip(b"=").decode()
                for e in range(current + 1)}
        slip = {"e": current, "keys": keys, "ts": int(time.time() * 1000)}
        return {g: sealed.seal(slip, sealed.guest_key(self._root, project_id, g),
                               self._place(FROM_COMPUTER, project_id, "key", g)) for g in guests}

    def _place(self, dir_: str, project_id: str, kind: str, id_: str = "", field: str = "") -> Place:
        return Place(dir_, self.computer_id, project_id, kind, id_, field)

    # ── events ────────────────────────────────────────────────────────────────

    def seal_event(self, project_id: str, event_id: str, event_type: str, ts: int, payload: dict) -> dict:
        """The stored payload of an event: the whole event sealed, and next to it only what
        the relay pushes by."""
        out = {"sealed": self._seal_s({"type": event_type, "ts": ts, **payload}, project_id, "event", event_id)}
        for field in EVENT_PUSH_FIELDS:
            if payload.get(field):
                out[field] = payload[field]
        body = payload.get("question") if event_type == "question" else payload.get("message")
        if body and event_type in ("question", "notification"):
            out["push_s"] = self._seal_s({"body": str(body)[:PUSH_BODY_MAX]}, project_id, "push", event_id)
        return out

    def open_event(self, project_id: str, doc: dict) -> dict | None:
        """The flattened entry ({id, type, ts, ...payload}) of a stored event, or None."""
        try:
            inner = self._open_s((doc.get("payload") or {}).get("sealed"), project_id, "event",
                                 str(doc.get("id") or ""))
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
        if "_proof" in doc:  # somebody else's, sealed again when the key moved: its proof stays as it was
            if doc["_proof"] is not None:
                inner["by"] = doc["_proof"]
        else:  # this computer's own: it signs as the owner does
            inner["by"] = {"m": self._proof(self.ko(project_id), project_id, kind, doc["id"], inner)}
        out = {k: v for k, v in doc.items() if not k.startswith("_")}
        out["payload"] = {"sealed": self._seal_s(inner, project_id, kind, doc["id"])}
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
                inner = self._open_s(text, project_id, kind, command_id, dir_=dir_, current_only=True)
                break
            except (NotSealed, ValueError):
                continue
        if not isinstance(inner, dict) or not isinstance(inner.get("ts"), int):
            return None
        if inner.get("deliver_at") is not None and not isinstance(inner["deliver_at"], int):
            return None
        by = inner.pop("by", None)
        writer = self._writer(project_id, kind, command_id, inner, by)
        if writer is None:
            return None
        ts = inner.pop("ts")
        deliver_at = inner.pop("deliver_at", None)
        at_ms = int(time.time() * 1000) if at_ms is None else at_ms
        if max(ts, deliver_at or 0) < at_ms - COMMAND_MAX_AGE_MS:
            return None
        if kind == "command" and inner.get("command") != "text":
            return None
        out = {k: v for k, v in doc.items() if k not in ("payload", "deliver_at", "ts") and not k.startswith("_")}
        out["ts"] = ts
        out["payload"] = inner
        out["_by"], out["_proof"] = writer, by
        if deliver_at:
            out["deliver_at"] = deliver_at
            out.setdefault("status", "scheduled")
        return out

    # ── project and computer documents ────────────────────────────────────────

    def _seal_fields(self, fields: dict, plain: frozenset, key: bytes, project_id: str, kind: str,
                     hints: tuple = (), epoch: int = 0) -> dict:
        ts = int(time.time() * 1000)
        out = {}
        for name, value in fields.items():
            if name in plain:
                out[name] = value
                continue
            base = name.removesuffix("_enc")
            out[base + "_s"] = sealed.seal({"v": value, "ts": ts}, key,
                                           self._place(FROM_COMPUTER, project_id, kind, "", base), epoch=epoch)
            if name in hints:
                out[name] = value
        return out

    def seal_project_fields(self, project_id: str, fields: dict) -> dict:
        """`auto_approve` also goes in the clear, as a hint: the relay does not push a
        permission question the computer answers itself. Nobody acts on the hint."""
        epoch = self.epoch(project_id)
        return self._seal_fields(fields, PLAIN_PROJECT_FIELDS, self.ks(project_id, epoch), project_id, "project",
                                 hints=("auto_approve",), epoch=epoch)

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
                inner = self._open_s(value, project_id, "project", "", base)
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
        text = (frame.get("payload") or {}).get("sealed")
        try:
            if guest:
                inner = self._open_s(text, scope, "request", "", field, dir_=FROM_PHONE, current_only=True)
            else:
                inner = sealed.open_sealed(text, self._kc, self._place(FROM_PHONE, "", "request", "", field))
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
        if rid in self._rids or not self._claim_request(rid, now):
            return None
        self._rids[rid] = now
        while len(self._rids) > REQUESTS_REMEMBERED:
            self._rids.popitem(last=False)
        return {**frame, "payload": inner, "_seal": {"rid": rid, "project_id": scope, "field": field}}

    def seal_response(self, request: dict, payload: dict) -> dict:
        seal = request["_seal"]
        inner = {**payload, "rid": seal["rid"]}
        if seal["project_id"]:
            return {"sealed": self._seal_s(inner, seal["project_id"], "response", "", seal["field"])}
        return {"sealed": sealed.seal(inner, self._kc, self._place(FROM_COMPUTER, "", "response", "", seal["field"]))}

    def _claim_request(self, rid: str, now: float) -> bool:
        """A request is served once, also across a restart of the supervisor inside the
        window in which its clock still passes: the ids are kept on disk for that long."""
        if self._sessions_dir is None:
            return True
        seen = self._sessions_dir / "_requests.seen"
        try:
            seen.mkdir(parents=True, exist_ok=True, mode=0o700)
            for entry in os.scandir(seen):
                if entry.stat().st_mtime < now - 2 * REQUEST_WINDOW_S:
                    os.unlink(entry.path)
            os.close(os.open(seen / rid, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            return False
        except OSError:
            return True  # a disk that cannot record must not stop the requests
        return True


# ── what this computer remembers on its own ──────────────────────────────────


class Trust:
    """The engine's own record for one session at level 2, under `<state dir>/sessions`:
    the fields it acts on (auto-approve, a queued message), which it never takes back from
    the relay, and the ids of the commands it has acted on, so one is never run twice."""

    def __init__(self, sessions_dir: Path, project_id: str):
        self._file = sessions_dir / f"{project_id}.trust.json"
        self._seen = sessions_dir / f"{project_id}.seen"

    def fields(self) -> dict:
        try:
            doc = json.loads(self._file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def remember(self, fields: dict) -> None:
        kept = {k: v for k, v in fields.items() if k in TRUSTED_PROJECT_FIELDS}
        if not kept:
            return
        doc = {**self.fields(), **kept}
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._file.with_suffix(f".tmp{os.getpid()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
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


class Guests:
    """Who a session is shared with and which of its keys is in use (docs/protocol.2.md,
    section 8), in `<state dir>/sessions/<project>.guests.json`. Only the supervisor
    writes it, on the owner's sealed request; every process of the session reads the epoch."""

    def __init__(self, sessions_dir: Path, project_id: str):
        bad = not project_id or project_id.startswith(".") or any(c in project_id for c in "/\\\0\n")
        self.file = sessions_dir / (f"{project_id}.guests.json" if not bad else ".none.guests.json")

    def _doc(self) -> dict:
        try:
            doc = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def epoch(self) -> int:
        epoch = self._doc().get("epoch")
        return epoch if isinstance(epoch, int) and 0 <= epoch <= sealed.MAX_EPOCH else 0

    def guests(self) -> list[str]:
        return [g for g in self._doc().get("guests") or [] if isinstance(g, str) and _ID.match(g)]

    def revoked(self) -> list[str]:
        return [g for g in self._doc().get("revoked") or [] if isinstance(g, str)]

    def label(self, guest_id: str) -> str:
        """The name the owner gave the guest, as the owner's phone told this computer."""
        label = (self._doc().get("labels") or {}).get(guest_id)
        return label if isinstance(label, str) else ""

    def _write(self, epoch: int, guests: list[str], revoked: list[str], labels: dict | None = None) -> None:
        labels = {g: n for g, n in ((self._doc().get("labels") or {}) if labels is None else labels).items()
                  if g in guests and isinstance(n, str)}
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(f".tmp{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"epoch": epoch, "guests": guests, "revoked": revoked[-REVOKED_REMEMBERED:], "labels": labels}, f)
        tmp.replace(self.file)

    def add(self, guest_id: str, label: str = "") -> bool:
        """False for an id that is not one, or one that was removed: a removed guest is
        invited again under a new id."""
        if not _ID.match(guest_id or "") or guest_id in self.revoked():
            return False
        guests = self.guests()
        label = " ".join(str(label or "").replace("[", " ").replace("]", " ").split())[:GUEST_LABEL_MAX].strip()
        if guest_id not in guests or (label and label != self.label(guest_id)):
            labels = {**(self._doc().get("labels") or {})}
            if label:
                labels[guest_id] = label
            self._write(self.epoch(), guests if guest_id in guests else [*guests, guest_id], self.revoked(), labels)
        return True

    def remove(self, guest_id: str) -> int | None:
        """Take the guest off and move to the next epoch. None when it was removed before:
        asking twice does not move the key twice. An id that was never added moves it too,
        which is how a guest of the first protocol 2 phones (one that holds the key of
        epoch 0 itself) is removed."""
        if not _ID.match(guest_id or "") or guest_id in self.revoked():
            return None
        epoch = self.epoch() + 1
        self._write(epoch, [g for g in self.guests() if g != guest_id], [*self.revoked(), guest_id])
        return epoch
