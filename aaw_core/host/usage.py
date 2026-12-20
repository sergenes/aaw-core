"""Per-agent usage summaries for the /usage command, read from each agent's own local
files, written to the feed as a message and to the computer doc as card proxies."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path


def _fmt(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n // 1_000}K"
    return str(n)


def _n(count: int, word: str) -> str:
    """ "1 session", "2 sessions", "1,204 messages"."""
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def _publish(transport, lines: list[str], session_pct: int, weekly_pct: int, extra: str) -> None:
    transport.update_computer(session_pct=session_pct, weekly_pct=weekly_pct, extra_pct=0,
                              extra_spent=extra, usage_updated_at=int(time.time()))
    transport.write_event("message", {"role": "assistant", "content": "\n".join(lines)})


def fetch_usage_claude(transport, project_dir: Path) -> bool:
    """Claude Code: live per-project message counts from ~/.claude/history.jsonl plus
    lifetime token totals from ~/.claude/stats-cache.json (may be days old)."""
    home = Path.home()
    history_path, stats_path = home / ".claude" / "history.jsonl", home / ".claude" / "stats-cache.json"
    project_str = str(project_dir)
    today_str = datetime.now(UTC).astimezone().date().isoformat()  # local date, tz-aware
    week_start_ts = (datetime.now(UTC) - timedelta(days=7)).timestamp() * 1000
    today_msgs = week_msgs = 0
    if history_path.exists():
        try:
            for raw in history_path.read_text(errors="replace", encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if entry.get("project") != project_str:
                    continue
                ts = entry.get("timestamp", 0)
                if ts >= week_start_ts:
                    week_msgs += 1
                    if datetime.fromtimestamp(ts / 1000, tz=UTC).astimezone().date().isoformat() == today_str:
                        today_msgs += 1
        except OSError as e:
            print(f"[daemon] history.jsonl read error: {e}", file=sys.stderr, flush=True)

    model_usage: dict = {}
    total_messages = total_sessions = 0
    first_session_date = stats_as_of = ""
    if stats_path.exists():
        try:
            cache = json.loads(stats_path.read_text(encoding="utf-8"))
            model_usage = cache.get("modelUsage", {})
            total_messages = cache.get("totalMessages", 0)
            total_sessions = cache.get("totalSessions", 0)
            first_session_date = cache.get("firstSessionDate", "")
            stats_as_of = cache.get("lastComputedDate", "")
        except (OSError, ValueError) as e:
            print(f"[daemon] stats-cache.json read error: {e}", file=sys.stderr, flush=True)
    lifetime_in = sum(v.get("inputTokens", 0) for v in model_usage.values())
    lifetime_out = sum(v.get("outputTokens", 0) for v in model_usage.values())
    lifetime_cached = sum(v.get("cacheReadInputTokens", 0) for v in model_usage.values())
    primary = max(model_usage, key=lambda m: model_usage[m].get("outputTokens", 0)) if model_usage else ""

    lines = ["📊 Claude Usage"]
    if today_msgs or week_msgs:
        lines.append(f"Project ({project_dir.name}):")
        if today_msgs:
            lines.append(f"  Today: {_n(today_msgs, 'message')}")
        if week_msgs > today_msgs:
            lines.append(f"  7 days: {_n(week_msgs, 'message')}")
    if lifetime_in or lifetime_out:
        lines.append("Lifetime tokens:")
        lines.append(f"  Input {_fmt(lifetime_in)}  ·  Output {_fmt(lifetime_out)}  ·  Cached {_fmt(lifetime_cached)}")
    if total_messages:
        lines.append(f"  {_n(total_messages, 'message')} · {_n(total_sessions, 'session')}"
                     + (f" · since {first_session_date}" if first_session_date else ""))
    if primary:
        lines.append(f"  Primary model: {primary}")
    if stats_as_of and stats_as_of < today_str:
        lines.append(f"  (token data as of {stats_as_of})")
    _publish(transport, lines, min(today_msgs * 100 // 50, 100), min(week_msgs * 100 // 300, 100),
             f"Today: {today_msgs} msgs · 7d: {week_msgs} msgs")
    return True


def fetch_usage_codex(transport, project_dir: Path) -> bool:
    """Codex: thread and token totals from ~/.codex/state_5.sqlite, per project and global."""
    db_path = Path.home() / ".codex" / "state_5.sqlite"
    if not db_path.exists():
        print("[daemon] codex state_5.sqlite not found", file=sys.stderr, flush=True)
        return False
    project_str = str(project_dir)
    now_ts = datetime.now(UTC).timestamp()
    day_ago, week_ago = now_ts - 86_400, now_ts - 7 * 86_400
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row

        def query(where: str, params: tuple) -> tuple[int, int]:
            row = conn.execute(f"SELECT COUNT(*) AS threads, COALESCE(SUM(tokens_used),0) AS tokens"
                               f" FROM threads WHERE {where}", params).fetchone()
            return int(row["threads"]), int(row["tokens"])

        p_today = query("cwd = ? AND created_at >= ?", (project_str, day_ago))
        p_week = query("cwd = ? AND created_at >= ?", (project_str, week_ago))
        p_all = query("cwd = ?", (project_str,))
        g_today = query("created_at >= ?", (day_ago,))
        g_week = query("created_at >= ?", (week_ago,))
        g_all = query("1=1", ())
        row = conn.execute("SELECT model, SUM(tokens_used) AS t FROM threads WHERE model IS NOT NULL"
                           " GROUP BY model ORDER BY t DESC LIMIT 1").fetchone()
        primary = row["model"] if row else ""
        conn.close()
    except sqlite3.Error as e:
        print(f"[daemon] codex sqlite read error: {e}", file=sys.stderr, flush=True)
        return False

    lines = ["📊 Codex Usage"]
    if p_today[1] or p_today[0]:
        lines.append(f"Project ({project_dir.name}):")
        if p_today[0]:
            lines.append(f"  Today: {p_today[0]} threads · {_fmt(p_today[1])} tokens")
        if p_week[0] > p_today[0]:
            lines.append(f"  7 days: {p_week[0]} threads · {_fmt(p_week[1])} tokens")
        if p_all[0] > p_week[0]:
            lines.append(f"  All: {p_all[0]} threads · {_fmt(p_all[1])} tokens")
    lines.append("All projects:")
    if g_today[0]:
        lines.append(f"  Today: {g_today[0]} threads · {_fmt(g_today[1])} tokens")
    if g_week[0] > g_today[0]:
        lines.append(f"  7 days: {g_week[0]} threads · {_fmt(g_week[1])} tokens")
    lines.append(f"  Total: {g_all[0]} threads · {_fmt(g_all[1])} tokens")
    if primary:
        lines.append(f"  Model: {primary}")
    _publish(transport, lines, min(g_today[0] * 100 // 5, 100), min(g_week[0] * 100 // 25, 100),
             f"Today: {g_today[0]} threads · {_fmt(g_today[1])} tok")
    return True


def fetch_usage_grok(transport, project_dir: Path) -> bool:
    """Grok: message counts from ~/.grok/sessions/*/*/summary.json, per project and global."""
    root = Path.home() / ".grok" / "sessions"
    if not root.exists():
        print("[daemon] ~/.grok/sessions not found", file=sys.stderr, flush=True)
        return False
    project_str = str(project_dir)
    now_utc = datetime.now(UTC)
    today_str, week_ago = now_utc.date().isoformat(), now_utc - timedelta(days=7)
    p = {"today": 0, "week": 0, "all": 0, "sessions": 0}
    g = {"today": 0, "week": 0, "all": 0, "sessions": 0}
    models: dict[str, int] = {}
    for summary in root.glob("*/*/summary.json"):
        try:
            d = json.loads(summary.read_text(encoding="utf-8"))
            created = datetime.fromisoformat(d.get("created_at", ""))
        except (OSError, ValueError):
            continue
        msgs = d.get("num_chat_messages", 0) or 0
        model = d.get("current_model_id", "")
        buckets = [g] + ([p] if d.get("info", {}).get("cwd", "") == project_str else [])
        for b in buckets:
            b["sessions"] += 1
            b["all"] += msgs
            if created >= week_ago:
                b["week"] += msgs
            if created.date().isoformat() == today_str:
                b["today"] += msgs
        if model:
            models[model] = models.get(model, 0) + msgs
    primary = max(models, key=models.get) if models else ""

    lines = ["📊 Grok Usage"]
    if p["sessions"]:
        lines.append(f"Project ({project_dir.name}):")
        if p["today"]:
            lines.append(f"  Today: {_n(p['today'], 'message')}")
        if p["week"] > p["today"]:
            lines.append(f"  7 days: {_n(p['week'], 'message')}")
        lines.append(f"  All: {_n(p['all'], 'message')} · {_n(p['sessions'], 'session')}")
    lines.append("All projects:")
    if g["today"]:
        lines.append(f"  Today: {_n(g['today'], 'message')}")
    if g["week"] > g["today"]:
        lines.append(f"  7 days: {_n(g['week'], 'message')}")
    lines.append(f"  Total: {_n(g['all'], 'message')} · {_n(g['sessions'], 'session')}")
    if primary:
        lines.append(f"  Model: {primary}")
    _publish(transport, lines, min(g["today"] * 100 // 50, 100), min(g["week"] * 100 // 300, 100),
             f"Today: {g['today']} msgs · 7d: {g['week']} msgs")
    return True


def _is_gemini_user_row(line: str) -> bool:
    """A message the user wrote. Gemini CLI 0.72 writes compact JSON ("type":"user"), and
    the first user row of each session is its own <session_context> preamble."""
    try:
        row = json.loads(line)
    except ValueError:
        return False
    if not isinstance(row, dict) or row.get("type") != "user":
        return False
    content = row.get("content")
    first = content[0].get("text", "") if isinstance(content, list) and content and isinstance(content[0], dict) \
        else (content if isinstance(content, str) else "")
    return not str(first).lstrip().startswith("<session_context>")


def _messages_report(title: str, project_dir: Path, p: dict, g: dict, model_lines: list[str],
                     by_session: bool = False) -> list[str]:
    """by_session: the records date a session, not its messages (scoot, Grok Build, the
    Cursor CLI), so a month-old session used today counts whole; the lines say so instead
    of calling it today's use (review, 2026-12-06)."""
    today, week = ("In sessions used today", "In sessions used in 7 days") if by_session else ("Today", "7 days")
    lines = [title]
    if p["sessions"]:
        lines.append(f"Project ({project_dir.name}):")
        if p["today"]:
            lines.append(f"  {today}: {_n(p['today'], 'message')}")
        if p["week"] > p["today"]:
            lines.append(f"  {week}: {_n(p['week'], 'message')}")
        lines.append(f"  All: {_n(p['all'], 'message')} · {_n(p['sessions'], 'session')}")
    lines.append("All projects:")
    if g["today"]:
        lines.append(f"  {today}: {_n(g['today'], 'message')}")
    if g["week"] > g["today"]:
        lines.append(f"  {week}: {_n(g['week'], 'message')}")
    lines.append(f"  Total: {_n(g['all'], 'message')} · {_n(g['sessions'], 'session')}")
    return lines + model_lines


def _tally(buckets: list[dict], msgs: int, when: datetime, today_str: str, week_ago: datetime) -> None:
    for b in buckets:
        b["sessions"] += 1
        b["all"] += msgs
        if when >= week_ago:
            b["week"] += msgs
        if when.date().isoformat() == today_str:
            b["today"] += msgs


def fetch_usage_scoot(transport, project_dir: Path) -> bool:
    """scoot: one JSON per session under ~/.local/state/scoot/sessions (SCOOT_STATE_DIR
    overrides), with the folder ("root"), the user's messages and tokens per model."""
    state = Path(os.environ.get("SCOOT_STATE_DIR") or Path.home() / ".local/state/scoot") / "sessions"
    files = list(state.glob("*.json")) if state.exists() else []
    if not files:
        print(f"[daemon] no scoot sessions in {state}", file=sys.stderr, flush=True)
        return False
    now_utc = datetime.now(UTC)
    today_str, week_ago = now_utc.date().isoformat(), now_utc - timedelta(days=7)
    p = {"today": 0, "week": 0, "all": 0, "sessions": 0}
    g = {"today": 0, "week": 0, "all": 0, "sessions": 0}
    tokens: dict[str, int] = {}
    week_tokens: dict[str, int] = {}
    for path in files:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            when = datetime.fromtimestamp(float(d.get("updated") or d.get("created")), UTC)
        except (OSError, ValueError, TypeError):
            continue
        msgs = sum(1 for m in d.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user")
        if not msgs:
            continue
        _tally([g] + ([p] if d.get("root") == str(project_dir) else []), msgs, when, today_str, week_ago)
        for model, u in (d.get("usage_by_model") or {}).items():
            n = int((u or {}).get("prompt", 0) or 0) + int((u or {}).get("completion", 0) or 0)
            tokens[model] = tokens.get(model, 0) + n
            if when >= week_ago:
                week_tokens[model] = week_tokens.get(model, 0) + n
    model_lines = []
    if tokens:
        model_lines.append("Tokens by model:")
        for model, n in sorted(tokens.items(), key=lambda kv: -kv[1])[:5]:
            week = week_tokens.get(model, 0)
            model_lines.append(f"  {model}: {_fmt(n)}" + (f" ({_fmt(week)} in 7 days)" if week and week != n else ""))
    lines = _messages_report("📊 scoot Usage", project_dir, p, g, model_lines, by_session=True)
    _publish(transport, lines, min(g["today"] * 100 // 50, 100), min(g["week"] * 100 // 300, 100),
             f"Today: {g['today']} msgs · 7d: {g['week']} msgs")
    return True


def _transcript_folder_name(project_dir: Path) -> str:
    """How Grok Build and the Cursor CLI name a folder's transcripts directory:
    /Users/me/ai_projects/x becomes Users-me-ai-projects-x."""
    return re.sub(r"[^A-Za-z0-9]+", "-", str(project_dir)).strip("-")


def fetch_usage_transcripts(transport, project_dir: Path, agent: str) -> bool:
    """Grok Build and the Cursor CLI: one JSONL transcript per session under
    <root>/projects/<folder>/agent-transcripts/<id>/; user messages counted, dated by the
    file's last change. Grok Build's root is ~/.grok/agent-host, the Cursor CLI's ~/.cursor."""
    grok_build = Path.home() / ".grok" / "agent-host" / "projects"
    root = grok_build if agent == "grok" or _is_grok_build("cursor-agent") else Path.home() / ".cursor" / "projects"
    files = list(root.glob("*/agent-transcripts/*/*.jsonl")) if root.exists() else []
    if not files:
        print("[daemon] no Grok Build or Cursor transcripts found", file=sys.stderr, flush=True)
        return False
    folder = _transcript_folder_name(project_dir)
    now_utc = datetime.now(UTC)
    today_str, week_ago = now_utc.date().isoformat(), now_utc - timedelta(days=7)
    p = {"today": 0, "week": 0, "all": 0, "sessions": 0}
    g = {"today": 0, "week": 0, "all": 0, "sessions": 0}
    for path in files:
        try:
            when = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            msgs = sum(1 for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
                       if ln.startswith('{"role":"user"') or '"role": "user"' in ln[:40])
        except OSError:
            continue
        if not msgs:
            continue
        _tally([g] + ([p] if path.parents[2].name == folder else []), msgs, when, today_str, week_ago)
    title = "📊 Grok Build Usage" if agent == "grok" else "📊 Cursor Usage"
    lines = _messages_report(title, project_dir, p, g, [], by_session=True)
    _publish(transport, lines, min(g["today"] * 100 // 50, 100), min(g["week"] * 100 // 300, 100),
             f"Today: {g['today']} msgs · 7d: {g['week']} msgs")
    return True


def fetch_usage_gemini(transport, project_dir: Path) -> bool:
    """Gemini CLI: user messages per session from ~/.gemini/tmp/<project>/chats/,
    the project name resolved through ~/.gemini/projects.json."""
    home = Path.home()
    tmp_root, proj_file = home / ".gemini" / "tmp", home / ".gemini" / "projects.json"
    if not tmp_root.exists():
        print("[daemon] ~/.gemini/tmp not found", file=sys.stderr, flush=True)
        return False
    proj_name = project_dir.name
    if proj_file.exists():
        try:
            proj_name = json.loads(proj_file.read_text(encoding="utf-8")).get("projects", {}).get(str(project_dir), proj_name)
        except (OSError, ValueError):
            pass
    now_utc = datetime.now(UTC)
    today_str, week_ago = now_utc.date().isoformat(), now_utc - timedelta(days=7)

    def parse_session(path: Path) -> tuple[int, datetime | None]:
        try:
            if path.suffix == ".json":
                d = json.loads(path.read_text(encoding="utf-8"))
                msgs, st = d.get("userMessageCount", 0) or 0, d.get("startTime") or d.get("lastUpdated")
            else:
                rows = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if not rows:
                    return 0, None
                header = json.loads(rows[0])
                st = header.get("startTime") or header.get("lastUpdated")
                msgs = sum(1 for ln in rows[1:] if _is_gemini_user_row(ln))
            if st:
                return msgs, datetime.fromisoformat(st)
        except (OSError, ValueError):
            pass
        return 0, None

    def tally(chat_dir: Path) -> tuple[int, int, int, int]:
        td = wk = al = ss = 0
        if chat_dir.exists():
            for path in chat_dir.glob("session-*"):
                msgs, dt = parse_session(path)
                if msgs == 0 or dt is None:
                    continue
                ss += 1
                al += msgs
                if dt >= week_ago:
                    wk += msgs
                if dt.date().isoformat() == today_str:
                    td += msgs
        return td, wk, al, ss

    p_today, p_week, p_all, p_sessions = tally(tmp_root / proj_name / "chats")
    g_today = g_week = g_all = g_sessions = 0
    for chat_dir in tmp_root.glob("*/chats"):
        td, wk, al, ss = tally(chat_dir)
        g_today, g_week, g_all, g_sessions = g_today + td, g_week + wk, g_all + al, g_sessions + ss

    lines = ["📊 Gemini Usage"]
    if p_sessions:
        lines.append(f"Project ({project_dir.name}):")
        if p_today:
            lines.append(f"  Today: {_n(p_today, 'message')}")
        if p_week > p_today:
            lines.append(f"  7 days: {_n(p_week, 'message')}")
        lines.append(f"  All: {_n(p_all, 'message')} · {_n(p_sessions, 'session')}")
    lines.append("All projects:")
    if g_today:
        lines.append(f"  Today: {_n(g_today, 'message')}")
    if g_week > g_today:
        lines.append(f"  7 days: {_n(g_week, 'message')}")
    lines.append(f"  Total: {_n(g_all, 'message')} · {_n(g_sessions, 'session')}")
    _publish(transport, lines, min(g_today * 100 // 50, 100), min(g_week * 100 // 300, 100),
             f"Today: {g_today} msgs · 7d: {g_week} msgs")
    return True


def fetch_usage_grok_any(transport, project_dir: Path) -> bool:
    """The Grok CLI's session summaries, else Grok Build's transcripts (Grok Build, which
    replaces the Grok CLI, runs as `grok` too and writes no summaries)."""
    if _is_grok_build("grok"):
        return fetch_usage_transcripts(transport, project_dir, "grok") or fetch_usage_grok(transport, project_dir)
    return fetch_usage_grok(transport, project_dir) or fetch_usage_transcripts(transport, project_dir, "grok")


def antigravity_usage_lines(report: dict) -> tuple[list[str], int]:
    """The lines for the feed and the share of the weekly limit used (0 to 100), from the
    answer of `agy usage --json`: groups of models, each with limits ("buckets") that name
    the fraction left and when it is full again."""
    data = (report.get("command") or {}).get("data") or {}
    lines, used = ["📊 Antigravity Usage"], 0
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("remaining_fraction"), (int, float)):
                continue
            left = max(0, min(100, round(float(bucket["remaining_fraction"]) * 100)))
            line = f"{group.get('name') or 'Models'}: {left}% left"
            if bucket.get("window"):
                line += f" ({bucket['window']} limit)"
            reset = str(bucket.get("reset_time") or "")
            if reset:
                line += f", full again {reset[:16].replace('T', ' ')} UTC"
            lines.append(line)
            if bucket.get("window") == "weekly" or not used:
                used = 100 - left
    return lines, used


def fetch_usage_antigravity(transport, project_dir: Path) -> bool:
    """Antigravity CLI keeps its quota on Google's side: `agy usage --json` asks for it
    (1.6.1, 2026-12-20). False when the CLI is missing, signed out or offline."""
    binary = shutil.which("agy")
    if not binary:
        return False
    try:
        out = subprocess.run([binary, "usage", "--json"], capture_output=True, text=True, timeout=30,
                             check=False, stdin=subprocess.DEVNULL).stdout
        report = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not isinstance(report, dict):
        return False
    lines, used = antigravity_usage_lines(report)
    if len(lines) < 2:
        return False
    _publish(transport, lines, 0, used, lines[1])
    return True


GROK_BUILD = "grok-build"


def agent_variant(agent: str) -> str:
    """What a session's agent really is when its name says less: "grok-build" when `grok`
    or `cursor-agent` is Grok Build (xAI's CLI that replaces both), else "". Published
    as the session's ``agent_variant`` so the phones and the Mac app show Grok Build's
    own badge (2026-12-07)."""
    binary = {"grok": "grok", "cursor": "cursor-agent"}.get(agent)
    return GROK_BUILD if binary and _is_grok_build(binary) else ""


def _is_grok_build(command: str) -> bool:
    """`grok` or `cursor-agent` on the PATH is Grok Build's agent-host, which its installer
    links there (the file is agent-host-<version>-<platform>)."""
    found = shutil.which(command)
    return bool(found) and Path(found).resolve().name.startswith("agent-host")


FETCHERS = {"claude": fetch_usage_claude, "codex": fetch_usage_codex, "grok": fetch_usage_grok_any,
            "gemini": fetch_usage_gemini, "scoot": fetch_usage_scoot, "antigravity": fetch_usage_antigravity,
            "cursor": lambda transport, project_dir: fetch_usage_transcripts(transport, project_dir, "cursor")}


def fetch_usage(transport, project_dir: Path, agent: str) -> bool:
    """The agent's own usage, never another's (scoot and Cursor once got Claude Code's).
    When there is nothing to read the feed says so, instead of staying silent."""
    fetcher = FETCHERS.get(agent)
    ok = bool(fetcher) and fetcher(transport, project_dir)
    if not ok:
        transport.write_event("message", {"role": "assistant",
                                          "content": f"No usage to show: {agent} has no local records on this computer yet."})
    return ok
