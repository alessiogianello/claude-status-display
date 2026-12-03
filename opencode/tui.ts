/**
 * OpenCode TUI plugin -> state of each session, for the ESP32 display.
 *
 * The OpenCode counterpart of mac/claude_status_hook.py: it writes the same
 * ~/.claude/status-display/sessions/<id>.json records, so the daemon
 * (claude_status_daemon.py) and the firmware need no changes and show Claude
 * Code and OpenCode sessions together.
 *
 * It runs in the TUI rather than in the server part because the daemon needs
 * a process that lives as long as the terminal window: the record's pid is
 * this TUI (closing it clears its sessions from the display) and its tty and
 * host app are what a tap on the screen brings to the front.
 *
 * Installed by mac/install.sh into ~/.config/opencode/plugins/, where OpenCode
 * discovers it. Never throws: a failure here must not disturb the TUI.
 */
import { Plugin } from "@opencode/plugin/tui"
import { execFileSync } from "node:child_process"
import { mkdirSync, readFileSync, readdirSync, renameSync, unlinkSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { basename, join } from "node:path"

const STATE_DIR = join(homedir(), ".claude", "status-display", "sessions")
const SHELLS = new Set(["sh", "bash", "zsh", "dash", "fish", "env"])

type State = "idle" | "working" | "attention" | "done"

type SessionRecord = {
  state: State
  ts: number
  event: string
  pid: number
  tty: string | null
  app: string | null
  bundle: string | null
  cwd: string | null
  root: string | null
  transcript: null
  source: "opencode"
  /** How strongly the owning TUI is tied to the session, see claimFor. */
  claim: number
}

function pidAlive(pid: unknown) {
  if (typeof pid !== "number") return false
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM"
  }
}

/** tty of this TUI and the outermost .app that hosts it (Terminal, iTerm2, VS Code...). */
function inspectHost(): { tty: string | null; app: string | null } {
  let pid = process.pid
  let tty: string | null = null
  for (let i = 0; i < 12 && pid > 1; i++) {
    let out: string
    try {
      out = execFileSync("ps", ["-o", "ppid=,tty=,comm=", "-p", String(pid)], { encoding: "utf8", timeout: 2000 }).trim()
    } catch {
      break
    }
    const [ppid, ttyname, ...rest] = out.split(/\s+/)
    const comm = rest.join(" ")
    if (i === 0 && ttyname?.startsWith("tty")) tty = "/dev/" + ttyname
    const at = comm.indexOf(".app/")
    if (at >= 0) return { tty, app: comm.slice(0, at + 4) }
    if (i > 0 && !SHELLS.has(basename(comm).replace(/^-/, "")) && ttyname === "??") break
    pid = Number(ppid)
  }
  return { tty, app: null }
}

function fileFor(sessionID: string) {
  const safe = sessionID.replace(/[^A-Za-z0-9_-]/g, "")
  return safe ? join(STATE_DIR, `opencode-${safe}.json`) : null
}

function readRecord(path: string): Partial<SessionRecord> {
  try {
    return JSON.parse(readFileSync(path, "utf8"))
  } catch {
    return {}
  }
}

export default Plugin.define({
  id: "claude-status-display",
  setup(context) {
    const host = inspectHost()
    const bundle = process.env.__CFBundleIdentifier ?? null

    const here = context.location?.directory ?? process.cwd()

    const viewing = (sessionID: string) => {
      try {
        const route = context.ui.router.current()
        if (route.type !== "session") return false
        return route.sessionID === sessionID || context.data.session.root(route.sessionID) === sessionID
      } catch {
        return false
      }
    }

    /** 2: the session is on screen here; 1: this TUI runs in the session's folder; 0: neither. */
    const claimFor = (sessionID: string, directory?: string) => {
      if (viewing(sessionID)) return 2
      return directory && directory === here ? 1 : 0
    }

    const rootOf = (sessionID: string) => {
      try {
        return context.data.session.root(sessionID) || sessionID
      } catch {
        return sessionID
      }
    }

    const write = (sessionID: string, state: State, event: string, directory?: string) => {
      const path = fileFor(sessionID)
      if (!path) return
      const prev = readRecord(path)
      // With several TUIs open every one sees every event. The session goes to
      // the TUI that shows it, else to the one started in its folder; on a tie
      // the current owner keeps it, except between two TUIs showing it.
      const claim = claimFor(sessionID, directory ?? prev.root ?? undefined)
      const other = pidAlive(prev.pid) && prev.pid !== process.pid
      const keep = other && ((prev.claim ?? 0) > claim || ((prev.claim ?? 0) === claim && claim < 2))
      const record: SessionRecord = {
        state,
        ts: Date.now() / 1000,
        event,
        pid: keep ? prev.pid! : process.pid,
        tty: keep ? prev.tty ?? null : host.tty,
        app: keep ? prev.app ?? null : host.app,
        bundle: keep ? prev.bundle ?? null : bundle,
        cwd: directory ?? prev.cwd ?? context.location?.directory ?? null,
        root: prev.root ?? directory ?? context.location?.directory ?? null,
        transcript: null,
        source: "opencode",
        claim: keep ? prev.claim ?? 0 : claim,
      }
      mkdirSync(STATE_DIR, { recursive: true })
      const tmp = `${path}.${process.pid}.tmp`
      writeFileSync(tmp, JSON.stringify(record))
      renameSync(tmp, path)
    }

    const remove = (sessionID: string) => {
      const path = fileFor(sessionID)
      if (!path) return
      try {
        unlinkSync(path)
      } catch {}
    }

    const stop = context.data.listen(({ details }) => {
      try {
        const event = details as { type: string; data?: any; location?: { directory?: string } }
        const data = event.data ?? {}
        const sessionID: string | undefined = data.sessionID ?? data.form?.sessionID
        if (!sessionID) return
        const root = rootOf(sessionID)
        const child = root !== sessionID
        const dir = context.data.session.get(root)?.location?.directory ?? event.location?.directory

        switch (event.type) {
          case "session.deleted":
            if (!child) remove(sessionID)
            return
          // A subagent's own run is part of its parent's turn: only the
          // questions it asks reach the display, as the parent's.
          case "session.execution.started":
            if (!child) write(root, "working", event.type, dir)
            return
          case "session.execution.succeeded":
            if (!child) write(root, "done", event.type, dir)
            return
          case "session.execution.failed":
            if (!child) write(root, "attention", event.type, dir)
            return
          case "session.execution.interrupted":
            if (!child) write(root, "idle", event.type, dir)
            return
          case "permission.asked":
          case "form.created":
            write(root, "attention", event.type, dir)
            return
          case "permission.replied":
          case "form.replied":
          case "form.cancelled":
            if (context.data.session.status(root) === "running") write(root, "working", event.type, dir)
            return
        }
      } catch {}
    })

    // The plugin can load in the middle of a turn (OpenCode start, /reload,
    // plugin update): sessions already running, or already waiting for an
    // answer, would stay off the display until their next event.
    const pending = async (sessionID: string) => {
      for (const id of context.data.session.family(sessionID)) {
        await context.data.session.permission.sync(id)
        await context.data.session.form.sync(id)
        if (context.data.session.permission.list(id)?.length || context.data.session.form.list(id)?.length) return true
      }
      return false
    }
    const sweep = async () => {
      for (const session of context.data.session.list()) {
        try {
          if (rootOf(session.id) !== session.id || context.data.session.status(session.id) !== "running") continue
          const state = (await pending(session.id)) ? "attention" : "working"
          write(session.id, state, "opencode.loaded", session.location?.directory)
        } catch {}
      }
    }
    const timer = setTimeout(() => void sweep(), 2000)

    return () => {
      clearTimeout(timer)
      stop()
      // Sessions owned by this TUI leave the display with it (the daemon would
      // also drop them once this pid is gone).
      try {
        for (const name of readdirSync(STATE_DIR)) {
          if (!name.startsWith("opencode-") || !name.endsWith(".json")) continue
          const path = join(STATE_DIR, name)
          if (readRecord(path).pid === process.pid) unlinkSync(path)
        }
      } catch {}
    }
  },
})
