#!/usr/bin/env python3
"""Demo mode: steps the display through its states, for filming or testing.

Pauses the LaunchAgent (it owns the serial port), talks to the board
directly, and restarts the agent on exit. No Claude Code session needed.

    python3 tools/demo.py              # press Enter to step: idle > working > attention > done > idle ...
    python3 tools/demo.py --auto       # timed run (idle 3 s, working 6 s, attention 4 s, done 5 s), then exit
    python3 tools/demo.py --auto 2 8 5 6
"""

import argparse
import importlib.util
import os
import select
import subprocess
import sys
import time

STATES = ["idle", "working", "attention", "done"]
LABEL = "local.claude-status-display"
PLIST = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LABEL)
DOMAIN = "gui/%d" % os.getuid()

# Reuse the daemon's serial handling (DTR/RTS clearing, port discovery).
_spec = importlib.util.spec_from_file_location(
    "claude_status_daemon", os.path.join(os.path.dirname(__file__), "..", "mac", "claude_status_daemon.py"))
daemon = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(daemon)


def agent_loaded():
    return subprocess.run(["launchctl", "print", "%s/%s" % (DOMAIN, LABEL)],
                          capture_output=True).returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--auto", nargs="*", type=float, metavar="SECONDS",
                        help="timed run; durations for idle, working, attention, done")
    args = parser.parse_args()
    durations = None
    if args.auto is not None:
        durations = (args.auto + [3, 6, 4, 5][len(args.auto):])[:4]

    paused = agent_loaded()
    if paused:
        subprocess.run(["launchctl", "bootout", "%s/%s" % (DOMAIN, LABEL)], capture_output=True)
        time.sleep(0.5)

    board = daemon.Board()
    try:
        if not board.connect():
            sys.exit("board not found: is it plugged into this Mac?")
        index, since = 0, time.time()
        print("state: %s" % STATES[index] + ("" if durations else "   (Enter = next, Ctrl+C = quit)"))
        while True:
            msg = '{"s":"%s","clk":"%s"}\n' % (STATES[index], time.strftime("%H:%M:%S"))
            board.write(msg.encode())
            for line in board.read_lines():
                if line == "tap":
                    print("  (tap)")

            if durations:
                if time.time() - since >= durations[index]:
                    if index == len(STATES) - 1:
                        break
                    index, since = index + 1, time.time()
                    print("state: %s" % STATES[index])
                time.sleep(0.25)
            elif select.select([sys.stdin], [], [], 0.25)[0]:
                sys.stdin.readline()
                index = (index + 1) % len(STATES)
                print("state: %s" % STATES[index])
    except KeyboardInterrupt:
        pass
    finally:
        board.close("demo finished")
        if paused and os.path.exists(PLIST):
            subprocess.run(["launchctl", "bootstrap", DOMAIN, PLIST], capture_output=True)
            print("daemon restarted")


if __name__ == "__main__":
    main()
