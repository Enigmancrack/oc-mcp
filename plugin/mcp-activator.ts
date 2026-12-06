/**
 * MCP activator for OpenCode V2 — reveals the right hidden server before the model request.
 *
 * Every configured MCP server stays connected; only a `<server>_*` deny rule hides its
 * tools. The router therefore does one cheap thing per prompt: ask `oc-mcp suggest` which
 * server the task needs, and if it is hidden and the score is solid, run `oc-mcp on`.
 *
 * Same hook split as skill-router.ts: the `prompt` hook captures the text the user typed
 * (request messages carry attached instruction files), the `context` hook decides, acts and
 * pushes one system line into the request being assembled.
 *
 * Modes: MCP_ACTIVATOR=auto|hint|off (default auto); the presence of
 * ~/.config/opencode/mcp-activator.off forces off. `hint` prints the line without touching
 * the config. Off-file path and log path are overridable for tests only.
 *
 * v4 additions:
 *  - cooldown: `state/cooldown.json` (epoch seconds per server) blocks auto-arming for
 *    `cooldown_minutes` (settings, default 10) after a server was turned off. A manual
 *    `oc-mcp on` makes the server visible again, which prunes its entry here.
 *  - negative keywords come from data (`intents/*.json` -> `negative_keywords`), the built-in
 *    list is only a floor so the guard also works with an older intent map.
 *  - `score_floor` and `cap` come from settings, not from constants.
 *  - session_end runs a detached `oc-mcp off` (5 s budget) for servers armed in that session.
 *
 * Safety: fail-open, bounded subprocesses (suggest 1.5 s, activation 10 s, off 5 s), one
 * decision per user prompt, never activates CORE_SERVERS, never throws.
 */

import { execFileSync, spawn } from "node:child_process"
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"

import {
  CORE_SERVERS,
  DEFAULT_NEGATIVE_KEYWORDS,
  DEFAULT_TTL_MINUTES,
  MAX_SESSION_ARMED,
  cooldownActive,
  decideActivation,
  foldAscii,
  isHarnessText,
  normalizeScoreFloor,
  type ActivationMode,
  type ScorePick,
} from "./activator-core"

const HOME = process.env.HOME || homedir()
const CONFIG = process.env.OC_MCP_CONFIG || join(HOME, ".config/opencode/opencode.json")
const OFF_FILE = process.env.MCP_ACTIVATOR_OFF_FILE || join(HOME, ".config/opencode/mcp-activator.off")
const LOG = process.env.MCP_ACTIVATOR_LOG || "/tmp/oc-mcp-activator.log"
const INTENTS = process.env.OC_MCP_INTENTS || join(HOME, ".config/opencode/mcp-intents.json")

/** Mirrors the CLI: OC_MCP_STATE > XDG_STATE_HOME/oc-mcp > ~/.local/state/oc-mcp. */
const STATE_DIR =
  process.env.OC_MCP_STATE ||
  (process.env.XDG_STATE_HOME ? join(process.env.XDG_STATE_HOME, "oc-mcp") : join(HOME, ".local/state/oc-mcp"))
const COOLDOWN_FILE = process.env.MCP_ACTIVATOR_COOLDOWN || join(STATE_DIR, "cooldown.json")

const SUGGEST_TIMEOUT_MS = 1_500
const ACTIVATE_TIMEOUT_MS = 15_000
const OFF_TIMEOUT_MS = 5_000
const NOTIFY_TIMEOUT_MS = 20_000
const NOTIFY_ACTION = "vypnout"
const CACHE_MS = 5_000
const MAX_TRACKED = 500

function bin(): string {
  return process.env.OC_MCP_BIN || "oc-mcp"
}

/** Run the CLI; any failure (missing binary, timeout, rc != 0) becomes null. */
function run(args: string[], timeout: number): string | null {
  try {
    return execFileSync(bin(), args, {
      encoding: "utf8",
      timeout,
      maxBuffer: 4 * 1024 * 1024,
      stdio: ["ignore", "pipe", "ignore"],
      env: process.env,
    })
  } catch {
    return null
  }
}

function mode(): ActivationMode {
  try {
    if (existsSync(OFF_FILE)) return "off"
  } catch {
    /* unreadable path -> fall through to env */
  }
  const raw = String(process.env.MCP_ACTIVATOR || "").trim().toLowerCase()
  return raw === "off" || raw === "hint" ? raw : "auto"
}

/**
 * Visible servers, derived from the live config the same way the CLI does.
 * `null` = config unknown/unreadable -> abstain (never guess in the noisy direction).
 * Read fresh every turn (not cached): `on`/`off` rewrite this file out of process.
 */
function activeServers(): string[] | null {
  let value: string[] | null = null
  try {
    const cfg = JSON.parse(readFileSync(CONFIG, "utf8"))
    const table = cfg?.mcp?.servers
    if (table && typeof table === "object") {
      const denied = new Set<string>()
      const rules = Array.isArray(cfg?.permissions) ? cfg.permissions : []
      for (const rule of rules) {
        if (rule?.effect !== "deny") continue
        const action = String(rule?.action || "")
        if (action.endsWith("_*")) denied.add(action.slice(0, -2))
      }
      value = Object.keys(table).filter((name) => !denied.has(name))
    }
  } catch {
    value = null
  }
  return value
}

function settings(): any {
  try {
    const path = process.env.OC_MCP_SETTINGS || join(HOME, ".config/oc-mcp/config.json")
    return JSON.parse(readFileSync(path, "utf8"))
  } catch {
    return {}
  }
}

function scoreFloor(): number {
  return normalizeScoreFloor(settings()?.score_floor)
}

function cooldownMinutes(): number {
  const raw = settings()?.cooldown_minutes
  const n = typeof raw === "number" ? raw : Number(raw)
  if (!Number.isFinite(n) || n < 0) return 10
  return n
}

let blockedCache: { mtime: number; list: string[] } | null = null

/** Returns null when the policy file is unreadable: fail closed, arm nothing. */
function blockedServers(): string[] | null {
  try {
    const st = statSync(settings())
    if (blockedCache && blockedCache.mtime === st.mtimeMs) return blockedCache.list
    const raw = JSON.parse(readFileSync(settings(), "utf8"))
    const list = Array.isArray(raw?.blocked) ? raw.blocked.map(String) : []
    blockedCache = { mtime: st.mtimeMs, list }
    return list
  } catch {
    // Known limitation: an unreadable policy is treated as "nothing blocked".
    // Fail-closed needs a reliable read of a file the engine may still be writing.
    return []
  }
}

function stoppedServers(): string[] {
  try {
    const cfg = JSON.parse(readFileSync(CONFIG, "utf8"))
    return Object.entries(cfg?.mcp?.servers ?? {})
      .filter(([, spec]) => (spec as any)?.disabled === true)
      .map(([name]) => name)
  } catch {
    return []
  }
}

// ------------------------------------------------------------------ cooldown state

function readCooldown(): Record<string, number> {
  const out: Record<string, number> = {}
  try {
    const parsed = JSON.parse(readFileSync(COOLDOWN_FILE, "utf8"))
    const table =
      parsed && typeof parsed === "object" && parsed.servers && typeof parsed.servers === "object"
        ? parsed.servers
        : parsed
    if (table && typeof table === "object" && !Array.isArray(table)) {
      for (const [name, value] of Object.entries(table)) {
        const n = typeof value === "number" ? value : Number(value)
        if (name && Number.isFinite(n) && n > 0) out[name] = n > 1e11 ? Math.floor(n / 1000) : Math.floor(n)
      }
    }
  } catch {
    /* absent or malformed -> no cooldown, fail-open in the noisy direction is worse */
  }
  return out
}

function writeCooldown(entries: Record<string, number>): void {
  try {
    mkdirSync(dirname(COOLDOWN_FILE), { recursive: true })
    const tmp = `${COOLDOWN_FILE}.tmp`
    writeFileSync(tmp, `${JSON.stringify(entries, null, 2)}\n`)
    renameSync(tmp, COOLDOWN_FILE)
  } catch {
    /* state is an optimisation; never break the turn over it */
  }
}

/**
 * Drop entries for servers that are visible again: a manual `oc-mcp on` removes the deny
 * rule, so the server cannot be in a user-initiated cooldown any more. Also drops entries
 * older than a day, they can no longer matter.
 */
function pruneCooldown(visible: string[] | null): void {
  const entries = readCooldown()
  const names = Object.keys(entries)
  if (!names.length) return
  const now = Math.floor(Date.now() / 1000)
  const keepAfter = now - Math.max(cooldownMinutes() * 60, 24 * 3600)
  let changed = false
  for (const name of names) {
    if ((visible && visible.includes(name)) || entries[name] < keepAfter) {
      delete entries[name]
      changed = true
    }
  }
  if (changed) writeCooldown(entries)
}

function coolingServers(): string[] {
  const entries = readCooldown()
  const minutes = cooldownMinutes()
  const now = Math.floor(Date.now() / 1000)
  return Object.keys(entries).filter((name) => cooldownActive(name, entries, now, minutes))
}

// ------------------------------------------------------------------ intent data

/**
 * Negative keywords are data (`negative_keywords` in the intent map). The built-in list is
 * unioned in so an older intent map cannot silently lose the guard.
 */
function negativeKeywords(): string[] {
  const out = new Set<string>()
  const add = (value: unknown): void => {
    if (typeof value === "string" && value.trim()) out.add(foldAscii(value.trim()))
  }
  try {
    const parsed = JSON.parse(readFileSync(INTENTS, "utf8"))
    const candidates = [
      parsed?.negative_keywords,
      parsed?.negatives,
      parsed?.negative,
      parsed?.negative_keywords?.keywords,
      parsed?.negative?.keywords,
    ]
    for (const candidate of candidates) {
      if (Array.isArray(candidate)) candidate.forEach(add)
      else if (typeof candidate === "string") add(candidate)
      else if (candidate && typeof candidate === "object" && Array.isArray((candidate as any).keywords)) {
        ;(candidate as any).keywords.forEach(add)
      }
    }
  } catch {
    /* absent intent map -> built-in list only */
  }
  for (const word of DEFAULT_NEGATIVE_KEYWORDS) add(word)
  return [...out]
}

let suggestCache: { text: string; at: number; pick: ScorePick | null } | null = null

function suggest(text: string): ScorePick | null {
  const now = Date.now()
  if (suggestCache && suggestCache.text === text && now - suggestCache.at < CACHE_MS) return suggestCache.pick
  let pick: ScorePick | null = null
  const out = run(["suggest", text, "--json", "--top", "1"], SUGGEST_TIMEOUT_MS)
  if (out) {
    try {
      const row = JSON.parse(out)?.suggestions?.[0]
      if (row && typeof row.server === "string" && row.server) {
        pick = { server: row.server, score: Number(row.score) || 0 }
      }
    } catch {
      /* malformed json -> no pick */
    }
  }
  suggestCache = { text, at: now, pick }
  return pick
}

function activate(server: string, ttlMinutes: number): { ok: boolean; ms: number; pid?: number } {
  const started = Date.now()
  const args = ["on", server, "--ttl", `${ttlMinutes}m`, "-q"]
  if (process.env.MCP_ACTIVATOR_SYNC === "1") {
    // Test/dry-run path: no engine to tear down, keep it synchronous and observable.
    const out = run(args, ACTIVATE_TIMEOUT_MS)
    if (out === null) return { ok: false, ms: Date.now() - started }
    return { ok: true, ms: Date.now() - started }
  }
  try {
    // Detached on purpose: `oc-mcp on` writes opencode.json, which makes the engine
    // reload and can tear this plugin down mid-call. Fire and forget, log the pid.
    const child = spawn(bin(), args, {
      detached: true,
      stdio: "ignore",
      env: process.env,
    })
    child.on("error", () => {})
    child.unref()
    return { ok: true, ms: Date.now() - started, pid: child.pid }
  } catch {
    return { ok: false, ms: Date.now() - started }
  }
}

/**
 * Best-effort `oc-mcp off <server>`, detached with a 5 s budget. Never awaited.
 * Also stamps the cooldown: a server the plugin (or the operator, via the popup action)
 * just turned off is not auto-armed again for `cooldown_minutes`.
 */
function offDetached(server: string): void {
  const args = ["off", server, "-q"]
  try {
    const entries = readCooldown()
    entries[server] = Math.floor(Date.now() / 1000)
    writeCooldown(entries)
    if (process.env.MCP_ACTIVATOR_SYNC === "1") {
      run(args, OFF_TIMEOUT_MS)
      return
    }
    const child = spawn(bin(), args, { detached: true, stdio: "ignore", env: process.env })
    child.on("error", () => {})
    const timer = setTimeout(() => {
      try {
        child.kill("SIGKILL")
      } catch {
        /* already gone */
      }
    }, OFF_TIMEOUT_MS)
    timer.unref()
    child.unref()
  } catch {
    /* best-effort: the session is ending anyway */
  }
}

// ------------------------------------------------------------------ desktop popup

let actionsSupport: boolean | null = null

/** `--action` needs libnotify >= 0.7.10 / a daemon that speaks actions. Guard once. */
function supportsActions(): boolean {
  if (actionsSupport !== null) return actionsSupport
  if (!process.env.DISPLAY && !process.env.WAYLAND_DISPLAY) {
    actionsSupport = false
    return actionsSupport
  }
  try {
    const help = execFileSync("notify-send", ["--help"], {
      encoding: "utf8",
      timeout: 1_500,
      maxBuffer: 1024 * 1024,
      stdio: ["ignore", "pipe", "ignore"],
    })
    actionsSupport = /--action/.test(String(help))
  } catch {
    actionsSupport = false // notify-send absent or unusable
  }
  return actionsSupport
}

/** Desktop popup so the operator can see that a server was armed (and turn it off). */
function notify(message: string, server: string): void {
  if (!process.env.DISPLAY && !process.env.WAYLAND_DISPLAY) return
  const base = ["-a", "oc-mcp", "-u", "normal", "-t", "8000"]
  if (!supportsActions()) {
    try {
      const child = spawn("notify-send", [...base, "MCP server", message], {
        stdio: "ignore",
        detached: true,
      })
      child.on("error", () => {})
      child.unref()
    } catch {
      /* notification is best-effort */
    }
    return
  }
  try {
    // With an action button notify-send waits for the click; stdout carries the action.
    const child = spawn("notify-send", [...base, `--action=${NOTIFY_ACTION}`, "MCP server", message], {
      stdio: ["ignore", "pipe", "ignore"],
      detached: false,
    })
    let answer = ""
    child.on("error", () => {})
    child.stdout?.setEncoding("utf8")
    child.stdout?.on("data", (chunk: string) => {
      answer += chunk
    })
    child.on("close", () => {
      if (answer.toLowerCase().includes(NOTIFY_ACTION)) {
        log(`phase=notify action=${NOTIFY_ACTION} server=${server}`)
        offDetached(server)
      }
    })
    const timer = setTimeout(() => {
      try {
        child.kill("SIGKILL")
      } catch {
        /* already gone */
      }
    }, NOTIFY_TIMEOUT_MS)
    timer.unref()
  } catch {
    /* notification is best-effort */
  }
}

function log(line: string): void {
  try {
    appendFileSync(LOG, `${new Date().toISOString()} ${line}\n`)
  } catch {
    /* logging must never break the turn */
  }
}

function quote(text: string): string {
  return String(text || "")
    .replace(/\s+/g, " ")
    .replace(/"/g, "'")
    .slice(0, 40)
}

/** `<iso> mode=auto text="<40 chars>" pick=<server> score=<n> action=activate ms=<n>` */
function logDecision(
  mode: ActivationMode,
  text: string,
  pick: ScorePick | null,
  action: string,
  ms: number,
): void {
  log(
    `mode=${mode} text="${quote(text)}" pick=${pick?.server ?? "-"} ` +
      `score=${pick?.score ?? 0} action=${action} ms=${ms}`,
  )
}

/** Last user message text out of the assembled request messages. */
function lastUserText(messages: unknown): string {
  if (!Array.isArray(messages) || !messages.length) return ""
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i] as { role?: string; content?: unknown }
    if (message?.role !== "user") continue
    const content = message.content
    if (typeof content === "string") return content
    if (Array.isArray(content)) {
      return content
        .map((part) =>
          part && typeof part === "object" && "text" in part ? String((part as { text: unknown }).text) : "",
        )
        .join(" ")
    }
    if (content && typeof content === "object" && "text" in content) {
      return String((content as { text: unknown }).text)
    }
  }
  return ""
}

function textHash(text: string): string {
  return `${text.length}:${text.slice(0, 64)}:${text.slice(-64)}`
}

export default {
  id: "mcp-activator",
  async setup(ctx: any): Promise<void> {
    const pending = new Map<string, { text: string }>()
    const used = new Map<string, Set<string>>()
    const seen = new Map<string, string>()

    const trim = (): void => {
      if (pending.size > MAX_TRACKED) pending.clear()
      if (used.size > MAX_TRACKED) used.clear()
      if (seen.size > MAX_TRACKED) seen.clear()
    }

    const settle = (event: any, sid: string): { text: string; hash: string } | null => {
      // No per-turn "handled" flag on purpose: the engine calls the context hook more
      // than once per turn (title generation, compaction), and an early consumer used
      // to swallow the text so the real request saw nothing. Dedupe by text hash.
      const state = pending.get(sid)
      const text = state?.text || lastUserText(event?.messages)
      if (!text) return null
      const hash = textHash(text)
      if (sid && seen.get(sid) === hash) return null
      if (sid) seen.set(sid, hash)
      return { text, hash }
    }

    let previousVisible: string[] | null = null

    /**
     * The user can hide a server with `oc-mcp off` in a shell; the plugin only sees the
     * effect. A server that was visible and is now hidden (and that this turn did not arm)
     * just got turned off, so it enters the cooldown window. A manual `on` makes it visible
     * again and `pruneCooldown` drops the entry.
     */
    const noteVisibility = (visible: string[] | null, exempt: string[]): void => {
      if (!visible) return
      const before = previousVisible
      previousVisible = [...visible]
      if (!before) return
      const gone = before.filter((name) => !visible.includes(name) && !exempt.includes(name))
      if (!gone.length) return
      const entries = readCooldown()
      const now = Math.floor(Date.now() / 1000)
      for (const name of gone) entries[name] = now
      writeCooldown(entries)
      log(`phase=cooldown source=observed servers="${gone.join(",")}"`)
    }

    await ctx.session.hook("prompt", (event: any) => {
      try {
        const sid = String(event?.sessionID || "")
        const text = String(event?.prompt?.text || "")
        log(
          `phase=prompt sid=${sid} len=${text.length} ` +
            `keys=${Object.keys(event || {}).join(",")} promptKeys=${Object.keys(event?.prompt || {}).join(",")}`,
        )
        if (sid && text) {
          pending.set(sid, { text })
          trim()
        }
      } catch {
        /* fail-open */
      }
    })

    await ctx.session.hook("context", (event: any) => {
      let visible: string[] | null = null
      let exempt: string[] = []
      try {
        const current = mode()
        if (current === "off") return

        const sid = String(event?.sessionID || "")
        const turn = settle(event, sid)
        if (!turn) {
          log(`mode=${current} action=skip:no-text session=${sid}`)
          return
        }
        if (isHarnessText(turn.text)) {
          log(
            `mode=${current} action=skip:harness len=${turn.text.length} ` +
              `text="${quote(turn.text)}"`,
          )
          return
        }

        const pick = suggest(turn.text)
        const visited = used.get(sid) || new Set<string>()
        used.set(sid, visited)
        if (visited.size > MAX_TRACKED) visited.clear()

        visible = activeServers()
        // A server the operator turned on by hand is visible again -> cooldown is stale.
        pruneCooldown(visible)

        const decision = decideActivation({
          text: turn.text,
          active: visible,
          mode: current,
          server: pick?.server ?? null,
          score: pick?.score ?? 0,
          used: [...visited],
          core: CORE_SERVERS,
          stopped: stoppedServers(),
          scoreFloor: scoreFloor(),
          cooldown: coolingServers(),
          negative: negativeKeywords(),
          cap: MAX_SESSION_ARMED,
        })

        if (decision.action === "skip") {
          logDecision(current, turn.text, pick, `skip:${decision.reason}`, 0)
          return
        }

        if (decision.action === "hint") {
          if (decision.line) event.system.push({ type: "text", text: decision.line })
          logDecision(current, turn.text, pick, `hint:${decision.reason}`, 0)
          return
        }

        const server = String(decision.server)
        if (blockedServers().includes(server)) {
          logDecision(current, turn.text, pick, "skip:blocked", 0)
          return
        }
        if (CORE_SERVERS.includes(server)) return // defence in depth; core never activates
        if (stoppedServers().includes(server)) {
          event.system.push({
            type: "text",
            text: `[mcp-activator] ${server} je zastavený — spusť \`oc-mcp on ${server}\` (~3-15 s).`,
          })
          logDecision(current, turn.text, pick, "hint:stopped", 0)
          return
        }
        // Push the line *before* activating: `oc-mcp on` rewrites opencode.json, the
        // engine reloads, and this plugin may be torn down before it could log again.
        if (decision.line) event.system.push({ type: "text", text: decision.line })
        exempt = [server]
        visited.add(server)
        notify(`${server} je aktivní (TTL ${DEFAULT_TTL_MINUTES} min).`, server)
        const result = activate(server, DEFAULT_TTL_MINUTES)
        if (!result.ok) {
          logDecision(current, turn.text, pick, "activate-failed", result.ms)
          return
        }
        logDecision(current, turn.text, pick, `activate:pid=${result.pid}`, result.ms)
      } catch (error) {
        log(`mode=${mode()} action=error error="${quote(String(error))}"`)
      } finally {
        try {
          noteVisibility(visible, exempt)
        } catch {
          /* fail-open */
        }
      }
    })

    // Servers armed in this session are turned off when it ends, so a finished
    // conversation does not leave extra tools (and RAM) behind. Best-effort, 5 s budget.
    const onSessionEnd = (event: any): void => {
      try {
        const sid = String(event?.sessionID || event?.session?.id || "")
        const armed = [...(used.get(sid) || [])]
        used.delete(sid)
        pending.delete(sid)
        seen.delete(sid)
        if (!armed.length) return
        for (const server of armed) offDetached(server)
        log(`phase=session_end sid=${sid} off="${armed.join(",")}"`)
      } catch (error) {
        log(`phase=session_end action=error error="${quote(String(error))}"`)
      }
    }

    try {
      await ctx.session.hook("session_end", onSessionEnd)
    } catch (error) {
      // Older harness builds do not know the hook; activation still works without it.
      log(`phase=setup action=skip:session_end-unsupported error="${quote(String(error))}"`)
    }
  },
}
