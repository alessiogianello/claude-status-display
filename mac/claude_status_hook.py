#!/usr/bin/env python3
"""Claude Code hook -> state of one session, for the ESP32 display.

Registered in ~/.claude/settings.json (see install.sh) for several events.
Reads the event JSON from stdin and writes the session state to
~/.claude/status-display/sessions/<session_id>.json; the daemon
(claude_status_daemon.py) aggregates all sessions and sends the result to
the board.

Never prints anything to stdout (for SessionStart/UserPromptSubmit it would
end up in Claude's context) and always exits 0, so it never disturbs the
session.
"""

import json
import os
import re
import subprocess
import sys
import time

STATE_DIR = os.path.expanduser("~/.claude/status-display/sessions")

# Tools that wait for an answer from the user (question / plan approval)
ATTENTION_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
ATTENTION_NOTIFICATIONS = {
    "permission_prompt",
    "worker_permission_prompt",
    "elicitation_dialog",
    "elicitation_url_dialog",
    "agent_needs_input",
}
SHELLS = {"sh", "bash", "zsh", "dash", "fish", "env"}


def state_for(event):
    name = event.get("hook_event_name")
    if name == "SessionStart":
        return "idle"
    if name in ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "ElicitationResult"):
        return "working"
    if name == "PreToolUse":
        return "attention" if event.get("tool_name") in ATTENTION_TOOLS else "working"
    # StopFailure: the turn ended because of an API error (rate limit, auth...)
    if name in ("PermissionRequest", "Elicitation", "StopFailure"):
        return "attention"
    if name == "Notification":
        return "attention" if event.get("notification_type") in ATTENTION_NOTIFICATIONS else None
    if name == "Stop":
        return "done"
    return None


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError):
        return False


def inspect_ancestry():
    """Walks up the parent processes: (claude pid, tty, hosting .app bundle).

    claude is the first ancestor that is not a shell or python: the daemon
    uses its PID to drop sessions that died without SessionEnd (crash,
    terminal closed abruptly). tty and app let a tap on the screen bring the
    right terminal to the front (Terminal tab by tty, VS Code window, ...).
    """
    pid, claude, tty, app = os.getppid(), None, None, None
    for _ in range(12):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,tty=,comm=", "-p", str(pid)],
                                 capture_output=True, text=True, timeout=2).stdout.strip()
            ppid, ttyname, comm = out.split(None, 2)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
        if claude is None:
            name = os.path.basename(comm).lstrip("-")
            if name not in SHELLS and not name.startswith("python"):
                claude = pid
                if ttyname.startswith("tty"):
                    tty = "/dev/" + ttyname
        elif ".app/" in comm:
            app = comm[:comm.index(".app/") + 4]  # outermost bundle (VS Code, not Code Helper)
            break
        pid = int(ppid)
        if pid <= 1:
            break
    return claude or os.getppid(), tty, app


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))
    if not sid:
        return
    path = os.path.join(STATE_DIR, sid + ".json")

    if event.get("hook_event_name") == "SessionEnd":
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return

    state = state_for(event)
    if state is None:
        return

    os.makedirs(STATE_DIR, exist_ok=True)
    prev = {}
    try:
        with open(path) as f:
            prev = json.load(f)
    except (OSError, ValueError):
        pass
    pid, tty, app = prev.get("pid"), prev.get("tty"), prev.get("app")
    if not pid_alive(pid) or "tty" not in prev:
        pid, tty, app = inspect_ancestry()

    record = {
        "state": state,
        "ts": time.time(),
        "event": event.get("hook_event_name"),
        "pid": pid,
        "tty": tty,
        "app": app,
        # app that launched the shell (set by macOS), useful when app is unknown (e.g. tmux)
        "bundle": prev.get("bundle") or os.environ.get("__CFBundleIdentifier"),
        "cwd": event.get("cwd") or prev.get("cwd"),
        # launch directory: cwd follows Claude's cd commands, root stays the project
        "root": prev.get("root") or event.get("cwd"),
        "transcript": event.get("transcript_path") or prev.get("transcript"),
    }
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(record, f)
    os.replace(tmp, path)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
