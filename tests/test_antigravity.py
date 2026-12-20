"""Google's Antigravity CLI (`agy`): its hooks file, its hook inputs, its conversation
record, and its screens (captured from 1.6.1 on 2026-12-19 and 2026-12-20)."""

from __future__ import annotations

import json
import sys

from aaw_core.hooks import on_post_tool, on_pre_tool, on_stop_antigravity, on_stop_claude, on_user_prompt
from aaw_core.host import detect, sessions, tmux, usage
from aaw_core.host import hooks_installer as hi

RULE = "─" * 110
BANNER = """      ▄▀▀▄        Antigravity CLI 1.6.1
     ▀▀▀▀▀▀       user@example.com (Antigravity Starter Quota)
    ▀▀▀▀▀▀▀▀      Gemini Helium (High)
   ▄▀▀    ▀▀▄     /home/me/project
  ▄▀▀      ▀▀▄
"""
IDLE = f"""{BANNER}
────────────────────────────────────────────────────────────
> Run the shell command: echo two > out2.txt   then say done.
● Ran (echo two > out2.txt) (ctrl+o to expand)
  Done.
{RULE}
>
{RULE}
? for shortcuts                                                                    auto · Gemini Helium · high
"""
# With a draft in the input field the footer names only the mode and the model.
DRAFT = IDLE.replace("\n>\n", "\n> y\n").replace("? for shortcuts", "               ")
WORKING = f"""{BANNER}
> Run the shell command: echo two > out2.txt   then say done.
○ Running (echo two > out2.txt) (ctrl+o to expand)
⣾  Running command... 17s
└ Tip: In request-review mode, file edits are shown for approval before being applied.
{RULE}
>
{RULE}
esc to cancel                                                                      auto · Gemini Helium · high
"""
INTERRUPTED = f"""{BANNER}
● Ran (echo eight > out8.txt) (ctrl+o to expand)
  ⎿  Interrupted · What should Antigravity CLI do instead?
{RULE}
>
{RULE}
? for shortcuts                                                                           Gemini Helium · high
"""
COMMAND_MENU = f"""{BANNER}
────────────────────────────────────────────────────────────
> Run the shell command: echo six > out6.txt   and after that create a file named poem.txt containing a two
  line poem. Then say done.
● Ran (echo six > out6.txt) (ctrl+o to expand)
Command
{RULE}
Requesting permission for:
   echo six > out6.txt
Run this command?
> 1. Yes, run command
  2. Yes, and always allow in this conversation for commands that start with 'echo six > out6.txt'
  3. Yes, and always allow for commands that start with 'echo six > out6.txt' (Persist to settings.json)
  4. No, cancel
  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command
esc to cancel                                              Gemini Helium · high · ⚑ 1 needs you · alt+[ agents
"""
QUESTION = f"""{BANNER}
────────────────────────────────────────────────────────────
> If you have a tool for asking the user a multiple choice question, use it now.
? Which of these three colors do you prefer?
Question
{RULE}
Question 1/1: Which of these three colors do you prefer?
> 1. red
  2. green
  3. blue
  4. Write-in...
  ↑/↓ Navigate · enter Select · esc Skip
esc to cancel                                       auto · Gemini Helium · high · ⚑ 1 needs you · alt+[ agents
"""
TRUST = """Accessing workspace:

/home/me/project

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

> Yes, I trust this folder
  No, exit

  ↑/↓ Navigate · enter Confirm
                                                                                   auto · Gemini Helium · high
"""
# An answer that lists numbered steps, at rest: the input field's own hint is not a menu's.
NUMBERED_ANSWER = f"""{BANNER}
  Done:
> 1. Ran echo eleven > out11.txt, creating out11.txt (exit code 0).
  2. Updated poem.txt:1, replacing moon with sun.
{RULE}
>
{RULE}
? for shortcuts                                                                           Gemini Helium · high
"""

COMMON = {"conversationId": "0e7c3f96-1111-2222-3333-444444444444",
          "rootConversationId": "0e7c3f96-1111-2222-3333-444444444444",
          "cwd": "/home/me/project", "workspacePaths": ["/home/me/project"], "modelName": "gemini-helium-high",
          "lastUserInput": "Run the shell command: echo two > out2.txt   then say done.",
          "artifactDirectoryPath": "/home/me/.gemini/antigravity-cli/brain/0e7c3f96-1111-2222-3333-444444444444"}


def pre_tool(name: str, args: dict) -> dict:
    return {**COMMON, "hookEventName": "PreToolUse", "stepIdx": 2,
            "toolCall": {"id": "call_1", "name": name, "args": args}}


# ── the agent and its start ──────────────────────────────────────────────────


def test_it_is_an_agent_started_by_its_binary_with_the_users_own_mode():
    assert "antigravity" in sessions.AGENTS
    assert sessions.AGENT_BINARIES["antigravity"] == "agy"
    assert tmux.agent_command("antigravity", "/home/me/project") == "command agy"
    assert tmux.resumes_conversation("antigravity", "/home/me/project") is False


# ── the hooks file ───────────────────────────────────────────────────────────


def test_our_hooks_are_one_named_group_next_to_the_users(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "home", lambda: tmp_path)
    path = tmp_path / ".gemini" / "config" / "hooks.json"
    path.parent.mkdir(parents=True)
    mine = {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "./guard.sh"}]}]}
    path.write_text(json.dumps({"my-guard": mine}), encoding="utf-8")

    assert hi.update_antigravity_hooks() == path
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["my-guard"] == mine
    ours = data["aaw-core"]
    assert set(ours) == {"PreToolUse", "PostToolUse", "PreInvocation", "Stop"}
    pre = ours["PreToolUse"][0]
    assert pre["matcher"] == "*"
    # Seconds, not Gemini CLI's milliseconds, and longer than the wait for the phone.
    assert pre["hooks"][0] == {"type": "command", "timeout": 360,
                               "command": f'"{sys.executable}" -m aaw_core.hooks.on_pre_tool'}
    # The events without a matcher list their handlers directly.
    assert ours["Stop"] == [{"type": "command", "timeout": 30, "command": f'"{sys.executable}" -m aaw_core.hooks.on_stop'}]
    assert ours["PreInvocation"][0]["command"].endswith("aaw_core.hooks.on_user_prompt")

    hi.update_antigravity_hooks()  # again: still one group
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"my-guard", "aaw-core"}

    assert hi.remove_antigravity_hooks() is True
    assert json.loads(path.read_text(encoding="utf-8")) == {"my-guard": mine}
    assert hi.remove_antigravity_hooks() is False


def test_a_file_that_held_only_our_group_goes_with_it(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "home", lambda: tmp_path)
    path = hi.update_antigravity_hooks()
    assert path.exists()
    assert hi.remove_antigravity_hooks() is True
    assert not path.exists()


def test_a_group_of_that_name_that_is_not_ours_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "home", lambda: tmp_path)
    path = tmp_path / ".gemini" / "config" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"aaw-core": {"Stop": [{"type": "command", "command": "./other.sh"}]}}), encoding="utf-8")
    assert hi.remove_antigravity_hooks() is False
    assert path.exists()


# ── the approval ─────────────────────────────────────────────────────────────


def test_a_tool_call_is_read_in_the_other_agents_shape():
    shell = on_pre_tool.normalize_payload("antigravity", pre_tool(
        "run_command", {"CommandLine": "echo two > out2.txt", "WaitMsBeforeAsync": 5000, "toolSummary": "Write two"}))
    assert shell["tool_name"] == "Bash"
    assert on_pre_tool.build_question(shell["tool_name"], shell["tool_input"]) == "Run: echo two > out2.txt"
    write = on_pre_tool.normalize_payload("antigravity", pre_tool(
        "write_file", {"Path": "/home/me/project/poem.txt", "Content": "a\n", "Overwrite": True}))
    assert on_pre_tool.build_question(write["tool_name"], write["tool_input"]) == \
        "Create / overwrite: /home/me/project/poem.txt"
    edit = on_pre_tool.normalize_payload("antigravity", pre_tool(
        "edit_file", {"Path": "/home/me/project/poem.txt", "Target": "moon", "Replacement": "sun"}))
    assert on_pre_tool.build_question(edit["tool_name"], edit["tool_input"]) == "Edit: /home/me/project/poem.txt"
    search = on_pre_tool.normalize_payload("antigravity", pre_tool("search_web", {"query": "rivers of  europe"}))
    assert on_pre_tool.build_question(search["tool_name"], search["tool_input"]) == "Search the web: rivers of europe"
    assert on_pre_tool.normalize_payload("antigravity", {"hookEventName": "PreToolUse"})["tool_name"] == ""


def test_only_what_acts_on_the_computer_gets_a_card():
    for name in ("Bash", "Write", "Edit", "search_web", "call_mcp_tool", "mcp_github_create_issue", "browser_click"):
        assert on_pre_tool.antigravity_asks(name) is True
    # Its own housekeeping, and its question tool, whose menu the daemon reads from the screen.
    for name in ("Read", "update_steps", "manage_task", "ask_question", "invoke_subagent", "schedule", ""):
        assert on_pre_tool.antigravity_asks(name) is False
        payload = {"tool_name": name, "tool_input": {}}
        assert on_pre_tool.decide(None, "project", "antigravity", payload) == ("", 0)


def test_the_answers_are_in_its_words():
    # "allow" would leave its own prompt on the computer after the phone said yes.
    assert on_pre_tool.approve_output("antigravity") == ('{"decision": "auto_approve"}', 0)
    out, code = on_pre_tool.block_output("antigravity")
    assert (json.loads(out), code) == ({"decision": "deny", "reason": "Denied from mobile app."}, 0)


def test_the_status_line_names_what_the_tool_did():
    done = on_post_tool.normalize("antigravity", {**pre_tool("run_command", {"CommandLine": "npm test"}),
                                                  "hookEventName": "PostToolUse", "result": "ok", "error": ""})
    assert on_post_tool.summarize(done["tool_name"], done["tool_input"]) == "Ran: npm test"
    wrote = on_post_tool.normalize("antigravity", pre_tool("write_file", {"Path": "a.txt", "Content": "x"}))
    assert on_post_tool.summarize(wrote["tool_name"], wrote["tool_input"]) == "Wrote a.txt"


# ── the prompt ───────────────────────────────────────────────────────────────


def test_the_first_call_to_the_model_in_a_turn_is_the_prompt():
    first = {**COMMON, "hookEventName": "PreInvocation", "invocationNum": 0, "initialNumSteps": 7}
    assert on_user_prompt.user_prompt_from(first, "antigravity") == COMMON["lastUserInput"]
    # The calls after a tool in the same turn carry the same prompt: not a new one.
    later = {**first, "invocationNum": 1}
    assert on_user_prompt.user_prompt_from(later, "antigravity") == ""
    assert on_user_prompt.user_prompt_from({**first, "lastUserInput": "/clear"}, "antigravity") == ""
    sub = {**first, "conversationId": "another-conversation"}
    assert on_user_prompt.user_prompt_from(sub, "antigravity") == ""


# ── the conversation's record ────────────────────────────────────────────────


def record(tmp_path, steps) -> str:
    path = tmp_path / "brain" / "abc" / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"step_index": i, "status": "DONE", **s}) + "\n" for i, s in enumerate(steps)),
                    encoding="utf-8")
    return str(path)


def user(text: str) -> dict:
    return {"source": "USER_EXPLICIT", "type": "USER_INPUT",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n...\n</ADDITIONAL_METADATA>"}


def model(content: str | None = None, **more) -> dict:
    step = {"source": "MODEL", "type": "PLANNER_RESPONSE", "model": "gemini-helium-high", **more}
    if content is not None:
        step["content"] = content
    return step


TURN = [
    user("first"),
    model("the first answer"),
    user("run a command, append a line, then say done"),
    model(tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo seven > out7.txt"}}]),
    {"source": "MODEL", "type": "GENERIC", "content": "Command exited with code 0."},
    model("I will add the line.", tool_calls=[{"name": "write_file", "args": {"Append": "true"}}]),
    {"source": "MODEL", "type": "GENERIC", "content": "Created file."},
    model("Done. Created out7.txt."),
]


def stop(path: str, **more) -> dict:
    return {**COMMON, "hookEventName": "Stop", "transcriptPath": path, "executionNum": 0, "error": "",
            "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, **more}


def test_the_answer_is_the_newest_turns_last_text(tmp_path):
    path = record(tmp_path, TURN)
    assert on_stop_antigravity.run(stop(path)) == ("Done. Created out7.txt.", "", False, "")


def test_a_turn_that_said_nothing_does_not_repeat_the_one_before(tmp_path, monkeypatch):
    monkeypatch.setattr(on_stop_antigravity, "ANSWER_WAIT_S", 0)
    path = record(tmp_path, TURN[:2] + [user("again"), model(tool_calls=[{"name": "run_command"}]),
                                        {"source": "MODEL", "type": "GENERIC", "content": "Command exited with code 0."}])
    assert on_stop_antigravity.run(stop(path)) == ("", "", False, "")
    assert on_stop_antigravity.response_from_transcript(str(tmp_path / "none.jsonl")) == ""


def test_a_line_still_being_written_is_skipped(tmp_path):
    path = record(tmp_path, TURN)
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"step_index": 8, "type": "PLANNER_RESPONSE", "content": "half')
    assert on_stop_antigravity.response_from_transcript(path) == "Done. Created out7.txt."


def test_a_turn_that_ended_on_an_error_says_so(tmp_path):
    path = record(tmp_path, TURN)
    assert on_stop_antigravity.run(stop(path, terminationReason="ERROR", error="quota exhausted")) == \
        ("", "", False, "quota exhausted")


def test_a_subagents_stop_is_not_the_sessions(tmp_path):
    path = record(tmp_path, TURN)
    assert on_stop_antigravity.is_subagent(stop(path)) is False
    assert on_stop_antigravity.is_subagent(stop(path, conversationId="a-subagent")) is True
    assert on_stop_antigravity.run(stop(path, conversationId="a-subagent")) == ("", "", False, "")


def test_the_record_is_found_by_the_conversation_when_the_hook_names_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(on_stop_antigravity.Path, "home", lambda: tmp_path)
    found = on_stop_antigravity.transcript_path({"conversationId": "abc"})
    assert found == str(tmp_path / ".gemini" / "antigravity-cli" / "brain" / "abc" / ".system_generated" / "logs"
                        / "transcript.jsonl")
    assert on_stop_antigravity.transcript_path({"conversationId": "../abc"}) == ""
    assert on_stop_antigravity.transcript_path({}) == ""


def test_the_model_is_the_one_the_hook_names():
    assert on_stop_claude.active_model(COMMON, "antigravity") == "gemini-helium-high"
    assert on_stop_claude.active_model({}, "antigravity") == ""
    assert "antigravity" in on_stop_claude.MODEL_AGENTS


# ── its screens ──────────────────────────────────────────────────────────────


def test_idle_and_working_are_told_apart_by_the_footer():
    assert detect.detect_idle_prompt(IDLE, "antigravity") is True
    assert detect.detect_idle_prompt(DRAFT, "antigravity") is True
    # No Stop hook fires for an interrupted turn: the screen is how its end is seen.
    assert detect.detect_idle_prompt(INTERRUPTED, "antigravity") is True
    assert detect.detect_idle_prompt(WORKING, "antigravity") is False
    assert detect.detect_idle_prompt(COMMAND_MENU, "antigravity") is False
    assert detect.detect_idle_prompt(QUESTION, "antigravity") is False
    assert detect.detect_idle_prompt(TRUST, "antigravity") is False


def test_a_turn_is_stopped_with_escape():
    assert detect.interrupt_key(WORKING, "antigravity") == "Escape"


def test_its_own_permission_menu_becomes_a_card_with_the_command():
    card = detect.detect_agent_menu(COMMAND_MENU, "antigravity")
    assert card is not None
    assert card["question"].split("\n") == ["Run this command?", "Requesting permission for:", "echo six > out6.txt"]
    assert card["options"][0] == "Yes, run command"
    assert card["options"][-1] == "No, cancel"
    assert (len(card["options"]), card["cursor"], card["arrows"], card["kind"]) == (4, 0, True, "permission")


def test_its_question_becomes_a_card_without_the_write_in_row():
    card = detect.detect_agent_menu(QUESTION, "antigravity")
    assert card is not None
    assert card["question"] == "Which of these three colors do you prefer?"
    assert card["options"] == ["red", "green", "blue"]
    assert (card["cursor"], card["arrows"], card["kind"]) == (0, True, "choice")
    moved = QUESTION.replace("> 1. red", "  1. red").replace("  2. green", "> 2. green")
    again = detect.detect_agent_menu(moved, "antigravity")
    assert (again["cursor"], again["hash"]) == (1, card["hash"])


def test_a_numbered_answer_at_rest_is_not_a_menu():
    assert detect.detect_agent_menu(NUMBERED_ANSWER, "antigravity") is None
    assert detect.detect_agent_menu(IDLE, "antigravity") is None
    assert detect.detect_agent_menu(WORKING, "antigravity") is None
    assert detect.detect_idle_prompt(NUMBERED_ANSWER, "antigravity") is True


def test_the_trust_dialog_has_its_own_reader():
    trust = detect.detect_trust_dialog(TRUST, "antigravity")
    assert trust is not None
    assert trust["folder"] == "/home/me/project"
    assert trust["options"] == ["Yes, I trust this folder", "No, exit"]
    # "Yes" is preselected, unlike Claude Code's dialog with the same words.
    assert trust["keys"] == {"Yes, I trust this folder": ["Enter"], "No, exit": ["Down", "Enter"]}
    moved = TRUST.replace("> Yes, I trust this folder", "  Yes, I trust this folder").replace("  No, exit", "> No, exit")
    assert detect.detect_trust_dialog(moved, "antigravity")["keys"]["Yes, I trust this folder"] == ["Up", "Enter"]
    assert detect.detect_agent_menu(TRUST, "antigravity") is None
    assert detect.detect_trust_dialog(COMMAND_MENU, "antigravity") is None
    assert detect.dialog_is_open(TRUST, "antigravity") is True


# ── its quota ────────────────────────────────────────────────────────────────


def test_the_quota_is_read_from_its_own_report():
    report = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [{"id": "gemini-weekly", "name": "Weekly Limit Remaining",
                                               "window": "weekly", "remaining_fraction": 0.9160224199295044,
                                               "reset_time": "2026-12-27T04:11:28Z"}]}]}}}
    lines, used = usage.antigravity_usage_lines(report)
    assert lines == ["📊 Antigravity Usage", "Gemini Models: 92% left (weekly limit), full again 2026-12-27 04:11 UTC"]
    assert used == 8
    assert usage.antigravity_usage_lines({"status": "ERROR"}) == (["📊 Antigravity Usage"], 0)
    assert "antigravity" in usage.FETCHERS


MODEL_PICKER = f"""{BANNER}
────────────────────────────────────────────────────────────
> Say only: hi
  hi
{RULE}
>
{RULE}
Switch Model
  Search:
          ────────────────────
> Gemini Helium     (current)
  Gemini Hydrogen
  Gemini Carbon
  Effort  ◂      ●━━━━━━━━━━●━━━━━━━━━━◉──────────○      ▸
                low      medium      high       xhigh
            Deeper reasoning for complex problems — slower but stronger
Keyboard: ↑/↓ Navigate  ←/→ Effort  enter Select  esc Go Back
                                                                                   auto · Gemini Helium · high
"""
COMPACTED = f"""> /compact
────────────────────────────────────────── Conversation compacted ───────────────────────────────────────────
                     3 steps summarized · context 13.0k → ~17.1k (412 summary) · took 8s
{RULE}
>
{RULE}
? for shortcuts                                                                    auto · Gemini Helium · high
"""


def test_the_model_picker_becomes_a_card_of_its_models():
    card = detect.detect_agent_menu(MODEL_PICKER, "antigravity")
    assert card is not None
    assert card["question"] == "Switch Model"
    assert card["options"] == ["Gemini Helium · (current)", "Gemini Hydrogen", "Gemini Carbon"]
    assert (card["cursor"], card["arrows"], card["menu"]) == (0, True, True)
    moved = MODEL_PICKER.replace("> Gemini Helium ", "  Gemini Helium ").replace("  Gemini Carbon", "> Gemini Carbon")
    again = detect.detect_agent_menu(moved, "antigravity")
    assert (again["cursor"], again["hash"]) == (2, card["hash"])
    # A pane taller than the screen's text ends in blank lines.
    assert detect.detect_agent_menu(MODEL_PICKER + "\n\n\n\n\n\n\n\n", "antigravity")["options"] == card["options"]
    # The input field is still drawn above the picker: not the idle prompt.
    assert detect.detect_idle_prompt(MODEL_PICKER, "antigravity") is False


def test_a_compacted_conversation_says_what_it_saved():
    from aaw_core import daemon
    command, said = daemon.COMPACT_RESULTS["antigravity"]
    assert command == "/compact"
    assert said.search(COMPACTED).group(0) == "3 steps summarized · context 13.0k → ~17.1k (412 summary) · took 8s"
    assert said.search(IDLE) is None
    assert daemon.RESET_COMMANDS["antigravity"] == ("/clear", "/new")
