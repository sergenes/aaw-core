"""aaw-term: the part of tmux the engine uses, for Windows, where there is no tmux.

The engine drives every terminal session through `tmux_run` (host/tmux.py) with 13 tmux
commands. On Windows `tmux_run` runs `aaw-term` instead of tmux, with the same arguments,
and gets the same output. tmux.py and its callers stay as they are on macOS and Linux.

The pieces:
  cli.py       the `aaw-term` command: tmux's arguments in, tmux's output out
  host.py      one process per session: owns the agent's terminal and outlives the engine,
               as a tmux session does, and answers the cli over a local connection
  screen.py    the rendered screen with scrollback, and the answers to terminal queries
  ptys.py      the agent's terminal: ConPTY (pywinpty) on Windows, a pty elsewhere
  keys.py      tmux key names ("Enter", "C-c", "BTab") as the bytes a terminal sends
  registry.py  where sessions are found: a folder per user, one file and one endpoint each

The host also runs on macOS and Linux (with a pty), only so it can be tested there.
The engine uses it on Windows alone.
"""
