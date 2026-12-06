/**
 * Pure decision core for the MCP activator plugin (no I/O, no timers, no child processes).
 *
 * The plugin supplies the two facts that require I/O:
 *   - `active`  : server names whose tools are currently visible (read from opencode.json)
 *   - `pick`    : the top row of `oc-mcp suggest --json --top 1` (single intent source)
 * Everything else — thresholds, core policy, session de-duplication, the system line —
 * lives here so it can be unit-tested without touching a config or spawning a process.
 *
 * The inert default export exists only so that a loader which scans every `*.ts` file in
 * a plugin directory still gets a valid plugin object instead of a module without a default.
 */

export type ActivationMode = "auto" | "hint" | "off"
export type ActivationAction = "activate" | "hint" | "skip"

/** Always active, never worth activating: they are what the session already runs on. */
/** Fallback when no user policy file exists. The real list comes from settings "always". */
export const CORE_SERVERS: readonly string[] = []

/** A keyword hit is +1, so 2 means at least two independent signals. */
export const SCORE_FLOOR = 2

export const DEFAULT_TTL_MINUTES = 2

export interface ScorePick {
  server: string
  score: number
}

export interface DecideInput {
  /** Last user message text. */
  text: string
  /** Visible servers; `null`/missing = state unknown -> abstain. */
  active?: readonly string[] | null
  /** Resolved mode (env + off-file). Unknown values fall back to `auto`. */
  mode?: string | null
  /** Top suggestion from `oc-mcp suggest --json --top 1`. */
  pick?: ScorePick | null
  /** User policy: servers that always stay available (never activated/hidden). */
  always?: readonly string[]
  /** Servers already activated in this session. */
  used?: readonly string[]
  ttlMinutes?: number
}

export interface ActivationDecision {
  action: ActivationAction
  server: string | null
  score: number
  /** System line to push when `action` is `activate` or `hint`; null on skip. */
  line: string | null
  reason: string
}

/** Harness-injected blobs are not task descriptions. */
const HARNESS_PREFIX =
  /^(Instructions from:|<attachments>|<background-result|<system-update>|<conversation-checkpoint>|<dcp-|\[mcp-activator\]|You are a subagent spawned|You are one worker in an orchestrated run)/

/** Subagent briefs and checkpoint dumps can carry the marker mid-text, not only at char 0. */
const HARNESS_ANYWHERE =
  /<system-update>|<\/system-update>|<background-result|<\/background-result>|<conversation-checkpoint>|<dcp-[a-z-]*|<attachments>/

/** A real typed prompt is short; worker briefs and transcripts are not. */
export const MAX_PROMPT_CHARS = 1_500

export function normalizeMode(value: unknown): ActivationMode {
  const raw = String(value ?? "").trim().toLowerCase()
  return raw === "off" || raw === "hint" ? raw : "auto"
}

/** Remove harness blocks so leftovers cannot score a keyword hit. */
export function sanitizeText(text: string): string {
  return String(text || "")
    .replace(/<system-update>[\s\S]*?<\/system-update>/gi, " ")
    .replace(/<background-result[\s\S]*?<\/background-result>/gi, " ")
    .replace(/<conversation-checkpoint>[\s\S]*?<\/conversation-checkpoint>/gi, " ")
    .replace(/<dcp-[a-z-]+[^>]*>/gi, " ")
    .replace(/^\s*@\d+@\s*(\[[a-z]+\])?\s*$/gm, " ")
}

export function isHarnessText(text: string): boolean {
  const raw = String(text || "").trim()
  if (!raw) return true
  if (HARNESS_PREFIX.test(raw)) return true
  if (raw.length > MAX_PROMPT_CHARS) return true
  return HARNESS_ANYWHERE.test(raw) && sanitizeText(raw).trim().length < 24
}

export function systemLine(server: string, ttlMinutes: number = DEFAULT_TTL_MINUTES): string {
  return `[mcp-activator] ${server} aktivni (${ttlMinutes}m).`
}

function skip(reason: string, score = 0): ActivationDecision {
  return { action: "skip", server: null, score, line: null, reason }
}

/** Decide what one prompt should do. Never throws. */

/** A short question ABOUT a server ("proc bezi scrapling") must not arm it. */
const CONTROL_QUESTION =
  /\b(proc|bezi|running|vypni|vypnout|stop|zastav|zapni|zapnout|aktiv|deaktiv|status|stav|uka|show|co je|co dela|what)\b/

function foldAscii(value: string): string {
  return String(value || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
}

export function isMetaQuestion(text: string, server: string): boolean {
  const t = foldAscii(text)
  if (t.length > 160) return false
  if (!t.includes(foldAscii(server))) return false
  return CONTROL_QUESTION.test(t)
}

export function decideActivation(input: DecideInput): ActivationDecision {
  try {
    const mode = normalizeMode(input?.mode)
    if (mode === "off") return skip("mode-off")

    const text = String(input?.text ?? "").trim()
    if (!text) return skip("empty-text")

    const active = input?.active
    if (!Array.isArray(active)) return skip("state-unknown")

    const pick = input?.pick
    const server = String(pick?.server ?? "").trim()
    const score = Number(pick?.score ?? 0) || 0
    if (!server) return skip("no-pick")
    if (score < SCORE_FLOOR) return skip("low-score", score)

    if (input.pick?.server && isMetaQuestion(input.text, input.pick.server)) {
    return {
      action: "skip",
      server: null,
      score: input.pick.score,
      line: null,
      reason: "meta-question",
    }
  }
  // A short message that merely names the server (no task keywords) must not arm it.
  if (input.pick?.server && input.pick.score <= 5) {
    const t = foldAscii(input.text)
    if (t.length < 60 && t.includes(foldAscii(input.pick.server))) {
      return {
        action: "skip",
        server: null,
        score: input.pick.score,
        line: null,
        reason: "name-only",
      }
    }
  }
  const always = Array.isArray(input.always) ? input.always : CORE_SERVERS
  if (always.includes(server)) return skip("core-server", score)
    if (active.includes(server)) return skip("already-active", score)

    const used = Array.isArray(input?.used) ? input.used : []
    if (used.includes(server)) return skip("session-used", score)

    const ttl = Number(input?.ttlMinutes ?? DEFAULT_TTL_MINUTES) || DEFAULT_TTL_MINUTES
    return {
      action: mode === "hint" ? "hint" : "activate",
      server,
      score,
      line: systemLine(server, ttl),
      reason: mode === "hint" ? "hint" : "auto",
    }
  } catch {
    return skip("error")
  }
}

export default {
  id: "mcp-activator-core",
  async setup(): Promise<void> {
    /* no hooks: this module is imported by mcp-activator.ts and by tests */
  },
}
