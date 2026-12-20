# Agents At Work Core shell integration. Loaded by:  eval "$(aaw shell-init)"
#
# Typing claude, codex, gemini, grok, cursor-agent, agent, scoot or copilot in a folder starts
# a bridged session (tmux + daemon) and attaches to it, so the phone follows along.
# Runs under bash and zsh alike.

# True only for an interactive launch of the agent itself. A --version or --help
# probe, print mode, output piped into another program, or another tool calling
# the binary must reach the real binary untouched: starting the bridge from such
# a call would create a phantom session and daemon.
_aaw_interactive() {
    [ -t 1 ] || return 1
    local a
    for a in "$@"; do
        case "$a" in
            --version|-v|-V|--help|-h|-p|--print|--output-format|--output-format=*) return 1 ;;
        esac
    done
    return 0
}

# _aaw_run AGENT BINARY ARGS...: start (or find) the bridged session for $PWD and
# attach to it; fall back to the plain binary when the host is off or unlinked.
_aaw_run() {
    local agent="$1" bin="$2"; shift 2
    # Only a bare call is bridged: `aaw start` cannot pass arguments on, and
    # `claude --model opus` started the default model (review, 2026-12-06).
    if [ $# -gt 0 ] || ! _aaw_interactive || [ -n "${TMUX:-}" ]; then
        command "$bin" "$@"
        return
    fi
    local enabled="${AAW_STATE_DIR:-$HOME/.aaw}/enabled"
    if ! command -v aaw >/dev/null 2>&1 || [ ! -f "$enabled" ]; then
        command "$bin" "$@"
        return
    fi
    # The host decides the session id: a second agent on this folder gets its own
    # (proj-codex), so read the id back rather than assuming the folder name.
    local sid
    sid="$(aaw start "$PWD" --agent "$agent" --porcelain 2>/dev/null)"
    if [ -n "$sid" ] && tmux has-session -t "=aaw-$sid" 2>/dev/null; then
        tmux attach -t "=aaw-$sid"
    else
        command "$bin" "$@"
    fi
}

# Each wrapper stands on its own: a tool that copies the shell's functions into a shell
# of its own may leave the helpers above behind (Claude Code's Bash tool drops the names
# that start with an underscore), and the wrapper must then reach the real binary instead
# of failing with "command not found: _aaw_run".
claude() {
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run claude claude "$@"; else command claude "$@"; fi
}
codex() {
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run codex codex "$@"; else command codex "$@"; fi
}
gemini() {
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run gemini gemini "$@"; else command gemini "$@"; fi
}
grok() {
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run grok grok "$@"; else command grok "$@"; fi
}
copilot() {
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run copilot copilot "$@"; else command copilot "$@"; fi
}
# Antigravity CLI: bridged only bare, as the session it starts; a subcommand (`agy models`),
# a flag or a prompt (`agy -p`) goes to the program untouched.
agy() {
    if [ "$#" -eq 0 ] && command -v _aaw_run >/dev/null 2>&1; then _aaw_run antigravity agy; else command agy "$@"; fi
}
# Cursor's CLI is cursor-agent.
cursor-agent() {
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run cursor cursor-agent "$@"; else command cursor-agent "$@"; fi
}
# `agent` belongs to whichever program installed it last: Grok Build (agent-host, which
# replaces the Grok and Cursor CLIs), the Cursor CLI, or the old Grok CLI. It is bridged
# only bare, as the session that program starts, and as the agent it really is; any
# argument (a subcommand, a prompt) goes to the program untouched.
agent() {
    local kind="" target="" link=""
    if [ "$#" -eq 0 ] && command -v _aaw_run >/dev/null 2>&1; then
        # The file on PATH (`command -v agent` would name this function).
        target="$(printf '%s\n' "$PATH" | tr ':' '\n' | while IFS= read -r d; do
            [ -x "${d:-.}/agent" ] && [ ! -d "${d:-.}/agent" ] && { printf '%s\n' "${d:-.}/agent"; break; }
        done)"
        while [ -n "$target" ] && [ -L "$target" ]; do
            link="$(readlink "$target")"
            case "$link" in
                /*) target="$link" ;;
                *) target="$(dirname "$target")/$link" ;;
            esac
        done
        case "$(basename "${target:-x}")" in
            agent-host*) kind=grok ;;
        esac
        case "$target" in
            */cursor-agent*|*/.cursor/*|*/cursor/*) [ -z "$kind" ] && kind=cursor ;;
        esac
    fi
    if [ -n "$kind" ]; then _aaw_run "$kind" agent; else command agent "$@"; fi
}
# scoot's non-REPL invocations go straight to the real binary.
scoot() {
    case "${1:-}" in
        models|auth|--version|-v|-V|--help|-h|--json|--headless|-p|--print) command scoot "$@"; return ;;
    esac
    if command -v _aaw_run >/dev/null 2>&1; then _aaw_run scoot scoot "$@"; else command scoot "$@"; fi
}
