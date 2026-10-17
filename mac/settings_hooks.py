#!/usr/bin/env python3
"""Adds/removes the status display hooks in ~/.claude/settings.json.

    settings_hooks.py add "<hook command>"
    settings_hooks.py remove

Only touches entries whose command contains MARKER; the rest of the file is
left as is. Saves a copy to settings.json.bak-claude-status before writing.
"""

import json
import os
import shutil
import sys

SETTINGS = os.path.expanduser("~/.claude/settings.json")
MARKER = "claude_status_hook.py"

EVENTS = [
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "Notification",
    "Elicitation",
    "ElicitationResult",
    "Stop",
    "StopFailure",
]


def strip_ours(groups):
    kept = []
    for group in groups:
        hooks = [h for h in group.get("hooks", []) if MARKER not in str(h.get("command", ""))]
        if hooks:
            kept.append(dict(group, hooks=hooks))
    return kept


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("add", "remove") or (mode == "add" and len(sys.argv) < 3):
        sys.exit(__doc__)

    settings = {}
    if os.path.exists(SETTINGS):
        with open(SETTINGS) as f:
            settings = json.load(f)
        shutil.copy2(SETTINGS, SETTINGS + ".bak-claude-status")

    hooks = settings.get("hooks", {})
    for event in list(hooks):
        hooks[event] = strip_ours(hooks[event])
        if not hooks[event]:
            del hooks[event]

    if mode == "add":
        entry = {"type": "command", "command": sys.argv[2], "timeout": 5}
        for event in EVENTS:
            hooks.setdefault(event, []).append({"hooks": [dict(entry)]})

    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)

    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    if os.path.exists(SETTINGS):
        shutil.copymode(SETTINGS, tmp)
    os.replace(tmp, SETTINGS)
    print("hooks %s: %s" % ("added" if mode == "add" else "removed", SETTINGS))


if __name__ == "__main__":
    main()
