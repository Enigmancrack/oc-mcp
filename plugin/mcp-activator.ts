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
 * Safety: fail-open, bounded subprocesses (suggest 1.5 s, activation 10 s), one decision
 * per user prompt, never activates enigma-memory|context7|scrapling, never throws.
 */

import { execFileSync, spawn } from "node:child_process"
import { appendFileSync, existsSync, readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

import {
  CORE_SERVERS,
  DEFAULT_TTL_MINUTES,
  decideActivation,
  isHarnessText,
  type ActivationMode,
  type ScorePick,
} from "./activator-core"

const HOME = process.env.HOME || homedir()
const CONFIG = process.env.OC_MCP_CONFIG || join(HOME, ".config/opencode/opencode.json")
const OFF_FILE = process.env.MCP_ACTIVATOR_OFF_FILE || join(HOME, ".config/opencode/mcp-activator.off")
const LOG = process.env.MCP_ACTIVATOR_LOG || "/tmp/oc-mcp-activator.log"

const SUGGEST_TIMEOUT_MS = 1_500
const ACTIVATE_TIMEOUT_MS = 15_000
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

let activeCache: { at: number; value: string[] | null } | null = null

/**
 * Visible servers, derived from the live config the same way the CLI does.
 * `null` = config unknown/unreadable -> abstain (never guess in the noisy direction).
 */
function activeServers(): string[] | null {
  const now = Date.now()
  if (activeCache && now - activeCache.at < CACHE_MS) return activeCache.value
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
  activeCache = { at: now, value }
  return value
}

let suggestCache: { text: string; at: number; pick: ScorePick | null } | null = null

/** Top suggestion from the single intent source. Cached 5 s, negative results included. */
function settings(): any {
  try {
    const path = process.env.OC_MCP_SETTINGS || join(HOME, ".config/oc-mcp/config.json")
    return JSON.parse(readFileSync(path, "utf8"))
  } catch {
    return {}
  }
}

function alwaysServers(): string[] {
  const list = settings()?.always
  return Array.isArray(list) ? list.map(String) : []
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
    activeCache = null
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
    child.unref()
    activeCache = null // the config is about to change
    return { ok: true, ms: Date.now() - started, pid: child.pid }
  } catch {
    return { ok: false, ms: Date.now() - started }
  }
}

/** Desktop popup so the operator can see that a server was armed (and turn it off). */
function notify(message: string): void {
  if (!process.env.DISPLAY && !process.env.WAYLAND_DISPLAY) return
  try {
    const child = spawn(
      "notify-send",
      ["-a", "oc-mcp", "-u", "normal", "-t", "8000", "MCP server", message],
      { stdio: "ignore", detached: true },
    )
    child.unref()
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
  return String(text || "").replace(/\s+/g, " ").replace(/"/g, "'").slice(0, 40)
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
        .map((part) => (part && typeof part === "object" && "text" in part ? String((part as { text: unknown }).text) : ""))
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

        const decision = decideActivation({
          text: turn.text,
          active: activeServers(),
          mode: current,
          pick,
          always: alwaysServers(),
          used: [...visited],
          ttlMinutes: DEFAULT_TTL_MINUTES,
        })

        if (decision.action === "skip") {
          logDecision(current, turn.text, pick, `skip:${decision.reason}`, 0)
          return
        }

        if (decision.action === "hint") {
          if (decision.line) event.system.push({ type: "text", text: decision.line })
          logDecision(current, turn.text, pick, "hint", 0)
          return
        }

        const server = String(decision.server)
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
        visited.add(server)
        notify(
          `${server} je aktivní (TTL 2 min). Az ho prestanes pouzivat:\noc-mcp off ${server}`,
        )
        const result = activate(server, DEFAULT_TTL_MINUTES)
        if (!result.ok) {
          logDecision(current, turn.text, pick, "activate-failed", result.ms)
          return
        }
        logDecision(current, turn.text, pick, `activate:pid=${result.pid}`, result.ms)
      } catch (error) {
        log(`mode=${mode()} action=error error="${quote(String(error))}"`)
      }
    })
  },
}
