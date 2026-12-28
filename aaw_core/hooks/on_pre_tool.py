"""PreToolUse hook: intercepts Write / Edit / Bash and asks the phone for approval.

Behaviour depends on mobile mode:
  mobile mode ON:  ask for approval on the phone and block until answered.
  mobile mode OFF: say nothing, so the agent shows its own desktop dialog.

Mobile mode is enabled when the user sends anything from the phone (the daemon
sets the mobile_mode file) and expires after phone inactivity, or is "manual".
Whatever happens, a failure here exits silently so the agent falls back to its
own dialog; it never leaves the phone with a stale question card.
"""

from __future__ import annotations

import json
import os
import sys
import time

from aaw_core import compat
from aaw_core.config import Settings
from aaw_core.hooks.common import (
    hook_log,
    is_mobile_mode,
    open_transport,
    preamble,
    read_payload,
    refresh_mobile_mode,
)

OPTIONS = ["Yes", "Yes for this session", "No"]
ONE_CALL_OPTIONS = ["Yes", "No"]
ANSWER_TIMEOUT_S = 300
PENDING_WAIT_S = 300

# Read-only tools that would otherwise flood the phone with permission cards.
READONLY = {
    "gemini": {"read_file", "list_directory", "search_files", "glob", "get_file_info", "list_files"},
    "grok": {"read_file", "list_dir", "grep", "web_search", "web_fetch", "glob"},
    # A bridged scoot runs with --approval auto-read, so it would not ask for these itself.
    "scoot": {"read_file", "list_dir", "search", "update_plan"},
}

# Tools the agent itself never auto-approves, in any mode. Each call is asked on its own:
# "Yes for this session" does not cover it, and no answer means no. scoot's web_search
# (0.15.0) sends the query to a search instance and brings untrusted web text back; scoot
# takes a global hook's "allow" as the user's answer, so an "allow" nobody gave (the
# session's auto-approve, the 5 minute default, no relay) would run it unasked.
ALWAYS_ASK = {
    "scoot": {"web_search"},
}

# Antigravity CLI fires PreToolUse before every tool, in each of its modes, its own
# housekeeping included (update_steps, manage_task, ask_question). Only what acts on the
# computer or leaves it gets a card; for the rest the hook says nothing and the CLI's
# own rules decide. Its question tool then draws its own menu, which the daemon reads
# from the screen. The names are the card's (see on_stop_antigravity.TOOLS).
ANTIGRAVITY_ASKS = {"Bash", "Write", "Edit", "search_web", "call_mcp_tool"}


# What Claude Code can do to the computer or the network. Its hook fires for every tool,
# most of them harmless (Read, Grep, its own task list), so the acting ones are named.
CLAUDE_ACTS = {"Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch"}

UNREVIEWED_CONTEXT = ("This session is answering a message from another agent that you did not review, "
                      "so it asks before each action, also with auto-approve on.")


def acts(agent: str, tool_name: str) -> bool:
    """A tool that changes something or leaves the computer. For every agent but Claude
    the hook's own lists already let the read-only ones through before this is asked."""
    if agent == "claude":
        return tool_name in CLAUDE_ACTS or tool_name.startswith("mcp__") or is_powershell(tool_name)
    return True


def antigravity_asks(tool_name: str) -> bool:
    return tool_name in ANTIGRAVITY_ASKS or tool_name.startswith(("mcp_", "browser_"))


# ── per-agent hook output (each agent has its own JSON dialect) ─────────────


def approve_output(agent: str) -> tuple[str, int]:
    """(stdout, exit code) that approves the tool call for this agent."""
    if agent == "codex":
        # Codex acts on one PreToolUse decision only: deny. "allow" and "ask" make it print
        # "Hook failed: PreToolUse hook returned unsupported permissionDecision:allow" (seen
        # with the app-server daemon 0.172 on 2026-11-26) and carry on as if the hook had
        # said nothing. Saying nothing is the approval: the call goes on to Codex's own rules.
        return "", 0
    if agent == "gemini":
        return json.dumps({"decision": "allow"}), 0
    if agent == "cursor":
        return json.dumps({"permission": "allow"}), 0
    if agent == "scoot":
        return json.dumps({"permissionDecision": "allow"}), 0
    if agent == "copilot":  # its PermissionRequest hook: the answer to Copilot's own question
        return json.dumps({"behavior": "allow"}), 0
    if agent == "antigravity":
        # "allow" leaves the CLI's own prompt on the computer in its default mode, after
        # the phone has said yes; "auto_approve" is the user's answer (1.6.1, 2026-12-19).
        return json.dumps({"decision": "auto_approve"}), 0
    return json.dumps({"decision": "approve"}), 0  # Claude Code: "approve", not "allow"


def block_output(agent: str, reason: str = "Denied from mobile app.") -> tuple[str, int]:
    """(stdout, exit code) that blocks the tool call for this agent."""
    if agent == "codex":
        # Without the event's name Codex 0.162 called this reply invalid and ran the denied
        # command anyway (reproduced 2026-11-21: "No" on the phone, the file was written).
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                  "permissionDecisionReason": reason}}), 0
    if agent == "grok":
        return json.dumps({"decision": "block", "reason": reason}), 2  # Grok needs exit 2 to deny
    if agent == "gemini":
        return json.dumps({"decision": "deny", "reason": reason}), 0
    if agent == "cursor":
        return json.dumps({"permission": "deny", "user_message": reason}), 0
    if agent == "scoot":
        return json.dumps({"permissionDecision": "deny", "reason": reason}), 0
    if agent == "copilot":
        return json.dumps({"behavior": "deny", "message": reason}), 0
    if agent == "antigravity":
        return json.dumps({"decision": "deny", "reason": reason}), 0
    return json.dumps({"decision": "block", "reason": reason}), 0  # Claude Code: "block"


# Copilot's tool names in a permission request (seen with 1.0.123: a shell command is
# "bash", a file it writes or changes "edit"), as the names the card's wording knows.
COPILOT_TOOLS = {"bash": "Bash", "powershell": "Bash", "edit": "Edit", "str_replace_editor": "Edit",
                 "apply_patch": "Edit", "create": "Write", "web_fetch": "WebFetch"}


# ── payload normalization + the question text ───────────────────────────────


def normalize_payload(agent: str, payload: dict) -> dict:
    """Bring every agent's payload to the tool_name / tool_input shape."""
    if agent == "grok":
        if "toolName" in payload and "tool_name" not in payload:
            payload["tool_name"] = payload["toolName"]
        if "toolInput" in payload and "tool_input" not in payload:
            payload["tool_input"] = payload["toolInput"]
    elif agent == "copilot":
        # PermissionRequest fires only when Copilot itself would ask, with its own tool
        # names and camelCase fields whatever the event is called in the hooks file.
        name = str(payload.get("tool_name") or payload.get("toolName") or "")
        payload["tool_name"] = COPILOT_TOOLS.get(name, name)
        if "tool_input" not in payload:
            raw = payload.get("toolInput")
            payload["tool_input"] = raw if isinstance(raw, dict) else {}
    elif agent == "antigravity":
        from aaw_core.hooks.on_stop_antigravity import tool_call
        payload["tool_name"], payload["tool_input"] = tool_call(payload)
    elif agent == "cursor" and payload.get("hook_event_name") == "beforeShellExecution":
        # A separate hook event with a bare top-level "command"; without it Cursor's own
        # "Not in allowlist" prompt still appears for shell commands.
        payload["tool_name"] = "Shell"
        payload["tool_input"] = {"command": payload.get("command", "")}
    elif agent == "cursor" and payload.get("hook_event_name") == "beforeMCPExecution":
        # A third event for MCP-backed tools (e.g. web search); tool_input is a JSON string.
        payload["tool_name"] = f"MCP:{payload.get('tool_name', 'MCP tool')}"
        raw = payload.get("tool_input", "")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = {"raw": raw}
        payload["tool_input"] = raw if isinstance(raw, dict) else {}
    return payload


# Each agent's name for its shell tool. Grok called it run_terminal_cmd and now (seen
# 2026-11-21) run_terminal_command; its card said "Allow run_terminal_command?" with no command.
SHELL_TOOLS = ("Bash", "run_shell_command", "Shell", "run_terminal_cmd", "run_terminal_command", "run_shell")


def is_powershell(tool_name: str) -> bool:
    """Claude Code's shell tool on Windows, by its own name (seen with 2.1.346, 2026-12-27).
    Kept out of SHELL_TOOLS: what reads as one plain command to a Unix shell may run more in
    PowerShell, so the two rules that skip a card must know which shell they read for."""
    return compat.WINDOWS and tool_name == "PowerShell"


def build_question(tool_name: str, tool_input: dict) -> str:
    """The human-readable question on the permission card."""
    file_path = tool_input.get("file_path") or tool_input.get("path") or ""  # scoot says "path"
    cmd = (tool_input.get("command") or "").strip()
    if tool_name in ("Write", "write_file"):
        return f"Create / overwrite: {file_path or 'a file'}"
    if tool_name in ("Edit", "MultiEdit", "replace_in_file", "edit_file"):
        return f"Edit: {file_path or 'a file'}"
    if (tool_name in SHELL_TOOLS or is_powershell(tool_name)) and cmd:
        return f"Run: {cmd[:140]}"
    if tool_name == "open_editor":  # scoot: opens the file in the user's editor
        return f"Open in the editor: {file_path or 'a file'}"
    if tool_name == "WebFetch" and tool_input.get("url"):
        return f"Fetch: {str(tool_input['url'])[:140]}"
    if tool_name in ("web_search", "search_web"):  # search_web: Antigravity
        query = " ".join(str(tool_input.get("query") or "").split())
        return f"Search the web: {query[:140]}" if query else "Search the web?"
    if tool_name == "search_replace":  # Grok's Edit
        return f"Edit: {tool_input.get('file_path', tool_input.get('path', '')) or 'a file'}"
    if tool_name.startswith("MCP:"):
        detail = tool_input.get("query") or tool_input.get("url") or tool_input.get("command") or ""
        return f"Allow {tool_name[4:]}?" + (f" ({detail[:100]})" if detail else "")
    return f"Allow {tool_name}?"


# ── the decision ────────────────────────────────────────────────────────────


OWN_COMMANDS = ("tell", "peers", "know")  # each reads only, or asks the user on its own card


def asks_for_itself(command: str, powershell: bool = False) -> bool:
    """A plain `aaw tell`, `aaw peers` or `aaw know` call: one command and nothing else
    on the line. Its own card follows (see host/peers.py), so a tool card in front of it
    would ask the user twice about one thing. ``powershell``: it runs what stands in
    parentheses or braces too, and quotes by other rules than shlex, so a command that holds
    one anywhere gets the tool's card."""
    import shlex
    if any(c in command for c in ";|&$`<>\n\r" + ("(){}@" if powershell else "")):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if len(words) < 2 or os.path.basename(words[0]) != "aaw" or words[1] not in OWN_COMMANDS:
        return False
    # `aaw peers` lists and `aaw peers log` reads. Its switches are the user's: an agent
    # that turned the cards off, or emptied the record, would undo what they are for.
    return words[1] != "peers" or all(w in ("--json", "log") for w in words[2:])


def reads_quietly(settings: Settings, payload: dict) -> bool:
    """A shell call whose every command is on the user's list of reading commands
    (aaw_core/quiet.py). Only asked in a turn that answers an unreviewed message. Never for
    PowerShell: the reader knows a Unix shell's grammar."""
    if payload.get("tool_name", "") not in SHELL_TOOLS or not settings.peers_quiet_commands:
        return False
    from aaw_core import quiet
    return quiet.reads_only(str((payload.get("tool_input") or {}).get("command") or ""), settings.peers_quiet_commands)


def decide(settings: Settings, project: str, agent: str, payload: dict, unreviewed: bool = False) -> tuple[str, int]:
    """Ask the phone and return (stdout, exit code). ("", 0) means "say nothing".
    ``unreviewed``: the turn answers a message from another agent that went out with no
    card (host/peers.py). Each tool that acts is then asked on its own, as an always-ask
    tool is: auto-approve and "Yes for this session" do not cover it, and no answer means no."""
    tool_name = payload.get("tool_name", "")
    if tool_name == "AskUserQuestion":
        # Claude's question to the user: its dialog is the asking, and the daemon sends it as
        # a card. A card about whether Claude may ask came first (seen 2026-12-27).
        return "", 0
    tool_input = payload.get("tool_input") or {}
    if tool_name in READONLY.get(agent, ()):
        return approve_output(agent)
    if agent == "antigravity" and not antigravity_asks(tool_name):
        return "", 0
    if ((tool_name in SHELL_TOOLS or is_powershell(tool_name))
            and asks_for_itself(str(tool_input.get("command") or ""), is_powershell(tool_name))):
        return approve_output(agent)
    if unreviewed and not acts(agent, tool_name):
        return "", 0
    always_ask = unreviewed or tool_name in ALWAYS_ASK.get(agent, ())
    question = build_question(tool_name, tool_input)

    transport = open_transport(settings, project)
    if transport is None:
        # Not linked to a relay. Saying nothing leaves an always-ask tool to the agent's own prompt.
        return ("", 0) if always_ask else approve_output(agent)
    try:
        try:
            doc = transport.get_project()
        except Exception as e:  # noqa: BLE001 - a failed read must not block the agent
            hook_log(settings, "on_pre_tool", f"project read failed: {e}")
            doc = {}
        hook_log(settings, "on_pre_tool", f"mobile_mode=ON tool={tool_name!r} auto_approve={doc.get('auto_approve')!r}")
        if doc.get("auto_approve") and not always_ask:
            return approve_output(agent)
        if agent == "claude" and not acts(agent, tool_name):
            # Claude's hook fires for every tool. A card for each Read, Grep or task list
            # floods the phone (14 "Allow Read?" in one user's log), so only what acts is
            # asked about; for the rest Claude's own rules decide, as with mobile mode off.
            return "", 0

        # Some agents fire more than one tool hook at once (Cursor: a Shell + Grep pair
        # within 1ms). pending_question_id is a single field, so a second question would
        # overwrite the first and one hook would poll forever. Wait for any in-flight
        # question to clear so the phone shows one at a time and every hook gets an answer.
        if doc.get("pending_question_id"):
            hook_log(settings, "on_pre_tool", "another question is pending; waiting for it to clear")
            deadline = time.time() + PENDING_WAIT_S
            while time.time() < deadline:
                time.sleep(1)
                try:
                    if not transport.get_project().get("pending_question_id"):
                        break
                except Exception:  # noqa: BLE001
                    break
            else:
                hook_log(settings, "on_pre_tool", "pending question never cleared; sending anyway")

        hook_log(settings, "on_pre_tool", f"sending question to mobile: {question!r}")
        # An always-ask question goes out as a "choice": the relay and the phones stay quiet
        # about a "permission" question while the session auto-approves, and this one needs a person.
        transport.send_question(project=project, agent=agent, question=question,
                                context=UNREVIEWED_CONTEXT if unreviewed else "",
                                options=ONE_CALL_OPTIONS if always_ask else OPTIONS,
                                kind="choice" if always_ask else "permission", timeout_s=ANSWER_TIMEOUT_S)
        answer = transport.poll_answer(time.time() + ANSWER_TIMEOUT_S)
        if answer is not None:
            refresh_mobile_mode(settings)  # answering counts as phone activity
        hook_log(settings, "on_pre_tool", f"got answer: {answer!r}")

        if answer is None:
            # Nobody answered within the window. An arriving answer clears
            # pending_question_id (_take_answer); on a timeout only this hook can, and
            # leaving it set keeps a zombie card on the phone and makes the next
            # question wait out PENDING_WAIT_S behind the stale id.
            transport.set_project_status("running", pending_question_id="")
            outcome = "not run" if always_ask else "approved and continued"
            transport.write_notification(
                f"No answer in {ANSWER_TIMEOUT_S // 60} minutes; {outcome}: {question}", level="info")
            if always_ask:
                return block_output(agent, "No answer from the mobile app.")
        if answer == "No":
            return block_output(agent)
        if answer is not None and answer not in ("Yes", "Yes for this session"):
            # Only a "Yes" approves: an answer that could not be decrypted, or one from a
            # client that sends something else, refuses (review, 2026-12-06).
            hook_log(settings, "on_pre_tool", f"answer {answer[:40]!r} is not one of the options; refused")
            return block_output(agent, "The answer from the phone could not be read, so nothing was approved.")
        if answer == "Yes for this session" and not always_ask:
            transport.update_project(auto_approve=True)
            transport.set_project_status("running", pending_question_id="")
        return approve_output(agent)
    except Exception as e:  # noqa: BLE001 - never block the agent; clear our question and fall back
        hook_log(settings, "on_pre_tool", f"EXCEPTION: {e}; exiting silently (desktop shows its dialog)")
        try:
            transport.set_project_status("running", pending_question_id="")
        except Exception as e2:  # noqa: BLE001
            hook_log(settings, "on_pre_tool", f"could not clear the pending question: {e2}")
        return "", 0
    finally:
        transport.stop()


def main() -> int:
    settings, project, agent = preamble()
    if os.environ.get("AAW_APP_SESSION"):
        # An app session has no desktop dialog to fall back to: the agent hands every
        # request to its daemon, which asks once, in the agent's own terms (appdaemon.py).
        # A card from here as well would ask twice about one tool.
        return 0
    # The file is there only while this session owes another one an answer; looking for
    # it first keeps the peers module (30 ms to load) out of every other tool call.
    unreviewed = False
    if (settings.state_dir / "peer" / "awaiting" / f"{project}.json").exists():
        from aaw_core.host.peers import unreviewed_turn
        unreviewed = unreviewed_turn(settings, project)
    payload = None
    if unreviewed:
        payload = normalize_payload(agent, read_payload())
        if reads_quietly(settings, payload):
            # A command that only reads is no reason for an extra card: from here on the
            # call is treated as in any other turn (auto-approve and mobile mode decide).
            hook_log(settings, "on_pre_tool", "unreviewed turn, a read-only command: no extra card")
            unreviewed = False
    if not is_mobile_mode(settings) and not unreviewed:
        hook_log(settings, "on_pre_tool", "mobile_mode=OFF; exit (desktop shows its dialog)")
        if agent == "antigravity":
            print("{}")
        return 0
    if payload is None:
        payload = normalize_payload(agent, read_payload())
    out, code = decide(settings, project, agent, payload, unreviewed=unreviewed)
    if out:
        print(out)
    elif agent == "antigravity":
        print("{}")  # it counts an empty answer as a failed hook; this one decides nothing
    return code


if __name__ == "__main__":
    sys.exit(main())
