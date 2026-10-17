#!/usr/bin/env python3
"""Daemon: aggregates the state of all Claude Code sessions and sends it to the ESP32 display.

The hooks (claude_status_hook.py) write one file per session in
~/.claude/status-display/sessions/. This process (a LaunchAgent, see
install.sh) reads them every POLL_S seconds, computes the overall state with
priority  attention > working > done > idle  and sends it to the board as a
JSON line, immediately on every change and at least once per second
(heartbeat: when it stops arriving, the board turns the screen off):

    {"s":"working","clk":"14:05:33"}

The board sends "tap" when the screen is touched: the daemon brings the
terminal of the displayed session to the front (see focus_session) and, if
the check mark was shown, dismisses it.

Corrections to the state written by the hooks:
- session whose claude process no longer exists -> file deleted
- interrupted with Esc (no hook fires): detected from the
  "[Request interrupted by user" marker at the end of the transcript -> idle
- working with no activity for WORKING_STALE_S -> idle (safety net)
- done older than DONE_TIMEOUT_S or dismissed with a tap -> idle

Serial port: the first /dev/cu.usbmodem* or /dev/cu.wchusbserial* found, or
the CLAUDE_STATUS_PORT environment variable. DTR/RTS are cleared right after
opening it, otherwise the CH343 auto-download circuit can hold the board in
reset.
"""

import datetime
import fcntl
import glob
import json
import os
import plistlib
import re
import struct
import subprocess
import sys
import termios
import threading
import time

BASE_DIR = os.path.expanduser("~/.claude/status-display")
STATE_DIR = os.path.join(BASE_DIR, "sessions")
LOCK_PATH = os.path.join(BASE_DIR, "daemon.lock")

POLL_S = 0.2
HEARTBEAT_S = 1.0
RECONNECT_S = 2.0
DONE_TIMEOUT_S = 30 * 60
WORKING_STALE_S = 15 * 60
PORT_GLOBS = ("/dev/cu.usbmodem*", "/dev/cu.wchusbserial*")

PRIORITY = {"idle": 0, "done": 1, "working": 2, "attention": 3}
INTERRUPT_MARKER = "[Request interrupted by user"

TIOCMBIC = getattr(termios, "TIOCMBIC", 0x8004746B)
TIOCM_DTR = getattr(termios, "TIOCM_DTR", 0x002)
TIOCM_RTS = getattr(termios, "TIOCM_RTS", 0x004)


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ─── Serial ──────────────────────────────────────────────────────────────────

class Board:
    def __init__(self):
        self.fd = None
        self.path = None
        self.rx = b""

    def find_port(self):
        env = os.environ.get("CLAUDE_STATUS_PORT")
        if env:
            return env if os.path.exists(env) else None
        for pattern in PORT_GLOBS:
            ports = sorted(glob.glob(pattern))
            if ports:
                return ports[0]
        return None

    def connect(self):
        port = self.find_port()
        if not port:
            return False
        try:
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            log("cannot open %s: %s" % (port, e))
            return False
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0                                              # iflag
            attrs[1] = 0                                              # oflag
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # cflag: 8N1, no HUPCL
            attrs[3] = 0                                              # lflag: raw
            attrs[4] = attrs[5] = termios.B115200
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            fcntl.ioctl(fd, TIOCMBIC, struct.pack("I", TIOCM_DTR | TIOCM_RTS))
        except (OSError, termios.error) as e:
            os.close(fd)
            log("cannot configure %s: %s" % (port, e))
            return False
        self.fd, self.path, self.rx = fd, port, b""
        log("connected to %s" % port)
        return True

    def close(self, reason):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            log("disconnected from %s (%s)" % (self.path, reason))
        self.fd = None

    def read_lines(self):
        if self.fd is None:
            return []
        if not os.path.exists(self.path):
            self.close("port disappeared")
            return []
        try:
            while True:
                chunk = os.read(self.fd, 1024)
                if not chunk:
                    break
                self.rx += chunk
        except BlockingIOError:
            pass
        except OSError as e:
            self.close(str(e))
            return []
        *lines, self.rx = self.rx.split(b"\n")
        self.rx = self.rx[-1024:]
        return [l.decode("utf-8", "replace").strip() for l in lines]

    def write(self, data):
        if self.fd is None:
            return False
        try:
            os.write(self.fd, data)
            return True
        except BlockingIOError:
            return False  # buffer full (board in reset): retry on the next round
        except OSError as e:
            self.close(str(e))
            return False


# ─── Session state ───────────────────────────────────────────────────────────

def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError):
        return False


_interrupt_cache = {}


def last_interrupt_ts(transcript):
    """Epoch timestamp of the interruption, if it is the last user/assistant message."""
    try:
        st = os.stat(transcript)
    except (OSError, TypeError):
        return None
    key = (st.st_mtime, st.st_size)
    cached = _interrupt_cache.get(transcript)
    if cached and cached[0] == key:
        return cached[1]

    result = None
    try:
        with open(transcript, "rb") as f:
            f.seek(max(0, st.st_size - 65536))
            tail = f.read()
    except OSError:
        tail = b""
    for raw in reversed(tail.splitlines()):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        kind = entry.get("type")
        if kind not in ("user", "assistant"):
            continue
        if kind == "user" and is_interrupt(entry.get("message")):
            result = parse_ts(entry.get("timestamp"))
        break
    _interrupt_cache[transcript] = (key, result)
    return result


def is_interrupt(message):
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.startswith(INTERRUPT_MARKER)
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text"
                   and str(b.get("text", "")).startswith(INTERRUPT_MARKER) for b in content)
    return False


def parse_ts(value):
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def session_state(rec, now, ack_ts):
    state = rec.get("state")
    ts = rec.get("ts") or 0
    transcript = rec.get("transcript")
    if state in ("working", "attention"):
        interrupted = last_interrupt_ts(transcript)
        if interrupted and interrupted > ts:
            return "idle"
    if state == "working":
        try:
            activity = max(ts, os.stat(transcript).st_mtime)
        except (OSError, TypeError):
            activity = ts
        if now - activity > WORKING_STALE_S:
            return "idle"
    if state == "done" and (ts <= ack_ts or now - ts > DONE_TIMEOUT_S):
        return "idle"
    return state if state in PRIORITY else "idle"


def aggregate(ack_ts):
    """(state to display, record of the session that determines it, or None)."""
    now = time.time()
    best, best_rec = "idle", None
    for path in glob.glob(os.path.join(STATE_DIR, "*.json")):
        try:
            with open(path) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if rec.get("pid") and not pid_alive(rec["pid"]):
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        state = session_state(rec, now, ack_ts)
        if state == "idle":
            continue
        # on equal state, the most recently updated session wins
        if PRIORITY[state] > PRIORITY[best] or (state == best and rec.get("ts", 0) > best_rec.get("ts", 0)):
            best, best_rec = state, rec
    return best, best_rec


# ─── Tap: bring the terminal to the front ────────────────────────────────────

# Terminal and iTerm2: exact tab, matched by tty (macOS asks once for the
# permission to control the app, "Automation").
TERMINAL_SCRIPT = """
on run argv
  tell application "Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        if tty of t is (item 1 of argv) then
          set selected tab of w to t
          set index of w to 1
          activate
          return "ok"
        end if
      end repeat
    end repeat
  end tell
end run
"""

ITERM_SCRIPT = """
on run argv
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if tty of s is (item 1 of argv) then
            select w
            select t
            select s
            activate
            return "ok"
          end if
        end repeat
      end repeat
    end repeat
  end tell
end run
"""

# Other apps (VS Code, Cursor, Ghostty...): the window whose title contains the
# project folder name. Needs the Accessibility permission for the daemon's
# Python; without it, the app is still brought to the front.
WINDOW_TITLES_SCRIPT = """
on run argv
  tell application "System Events" to tell (first process whose bundle identifier is (item 1 of argv))
    set out to ""
    repeat with w in windows
      set out to out & name of w & linefeed
    end repeat
    return out
  end tell
end run
"""

RAISE_WINDOW_SCRIPT = """
on run argv
  tell application "System Events" to tell (first process whose bundle identifier is (item 1 of argv))
    perform action "AXRaise" of window ((item 2 of argv) as integer)
  end tell
end run
"""

TAB_SCRIPTS = {"com.apple.Terminal": TERMINAL_SCRIPT, "com.googlecode.iterm2": ITERM_SCRIPT}

_focus_lock = threading.Lock()
_accessibility_warned = False


def osascript(script, *args):
    """(ok, stdout or error message). Long timeout: the first time, macOS may
    show a permission dialog and osascript waits for the answer."""
    try:
        r = subprocess.run(["osascript", "-", *args], input=script, capture_output=True,
                           text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr).strip()


def bundle_id(app_path):
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f).get("CFBundleIdentifier")
    except (OSError, TypeError, ValueError, plistlib.InvalidFileException):
        return None


def project_names(root):
    """Names of the launch directory and of its ancestors (up to, excluding, home)."""
    names, home = [], os.path.expanduser("~")
    path = os.path.normpath(root) if root else ""
    while path and path not in ("/", home):
        names.append(os.path.basename(path))
        path = os.path.dirname(path)
    return names


def pick_window(titles, names):
    """1-based index of the window with a title segment equal to the most specific name."""
    for name in names:
        for i, title in enumerate(titles, 1):
            if name in (s.strip(" ●") for s in re.split(r" [—–-] ", title)):
                return i
    return None


def focus_session(rec):
    global _accessibility_warned
    bundle = bundle_id(rec.get("app")) or rec.get("bundle")
    tty = rec.get("tty")

    if bundle in TAB_SCRIPTS and tty:
        ok, out = osascript(TAB_SCRIPTS[bundle], tty)
        if ok and out == "ok":
            log("tap: %s, tab %s" % (bundle, tty))
            return
        if not ok:
            log("tap: AppleScript on %s failed (%s)" % (bundle, out[:120]))

    if bundle:
        subprocess.run(["open", "-b", bundle], capture_output=True, timeout=10)
    elif rec.get("app"):
        subprocess.run(["open", "-a", rec["app"]], capture_output=True, timeout=10)
    else:
        log("tap: unknown host app for this session")
        return
    if not bundle or bundle in TAB_SCRIPTS:
        log("tap: %s to the front" % (bundle or rec.get("app")))
        return

    ok, out = osascript(WINDOW_TITLES_SCRIPT, bundle)
    if not ok:
        if not _accessibility_warned:
            _accessibility_warned = True
            log("tap: without the Accessibility permission only the app comes to the front, "
                "not the window (%s). For the exact window: System Settings > Privacy & "
                "Security > Accessibility > add %s" % (out[:80], os.path.realpath(sys.executable)))
        log("tap: %s to the front" % bundle)
        return
    titles = [t for t in out.splitlines() if t.strip()]
    index = pick_window(titles, project_names(rec.get("root")))
    if index:
        osascript(RAISE_WINDOW_SCRIPT, bundle, str(index))
        log("tap: %s, window '%s'" % (bundle, titles[index - 1][:60]))
    else:
        log("tap: %s to the front (no window matches %s)" % (bundle, rec.get("root")))


def start_focus(rec):
    """In a thread: a permission dialog must not block the messages to the board."""
    def run():
        if not _focus_lock.acquire(blocking=False):
            return  # a tap is already being handled
        try:
            focus_session(rec)
        except Exception as e:
            log("tap: error %s" % e)
        finally:
            _focus_lock.release()
    threading.Thread(target=run, daemon=True).start()


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another daemon is already running, exiting")
        sys.exit(0)

    board = Board()
    ack_ts = 0.0
    last_sent = None
    last_send_time = 0.0
    last_connect_try = 0.0
    state, rec = "idle", None
    log("started (sessions in %s)" % STATE_DIR)

    while True:
        now = time.time()
        if board.fd is None and now - last_connect_try >= RECONNECT_S:
            last_connect_try = now
            if board.connect():
                last_sent = None

        for line in board.read_lines():
            if line == "tap":
                log("tap received (state %s)" % state)
                if state == "done":
                    ack_ts = time.time()
                if rec:
                    start_focus(rec)
            elif line:
                log("board: %s" % line[:120])

        state, rec = aggregate(ack_ts)
        if board.fd is not None and (state != last_sent or now - last_send_time >= HEARTBEAT_S):
            msg = json.dumps({"s": state, "clk": time.strftime("%H:%M:%S")}, separators=(",", ":"))
            if board.write((msg + "\n").encode()):
                if state != last_sent:
                    log("state -> %s" % state)
                last_sent = state
                last_send_time = now

        time.sleep(POLL_S)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
