/**
 * Pure decision core for the oc-mcp activator plugin.
 *
 * No filesystem, no processes, no clock: everything that touches the world lives
 * in mcp-activator.ts. That keeps the activation rules testable in one place.
 *
 * Policy data (server names, intent keywords, negative keywords) never lives here.
 * `DEFAULT_NEGATIVE_KEYWORDS` is only the fallback used when the intent map does
 * not ship a `negative_keywords` list.
 */

export const CORE_SERVERS: readonly string[] = [];

export const SCORE_FLOOR = 3;
export const DEFAULT_SCORE_FLOOR = SCORE_FLOOR;
export const DEFAULT_COOLDOWN_MINUTES = 10;
export const MAX_SESSION_ARMED = 2;
export const DEFAULT_TTL_MINUTES = 2;
export const MAX_PROMPT_CHARS = 4000;

/** Words that turn a server mention into a question/status/disable request. */
export const DEFAULT_NEGATIVE_KEYWORDS: readonly string[] = [
  "kolik",
  "jeste",
  "still",
  "again",
  "why",
  "proc",
  "vypni",
  "vypnout",
  "vypnuty",
  "stop",
  "status",
  "stav",
  "zastav",
  "deaktiv",
];

export type ActivationMode = "auto" | "hint" | "off";

export interface ScorePick {
  server: string;
  score: number;
}

export interface ActivationInput {
  text: string;
  mode: string;
  server: string | null;
  score: number;
  used: readonly string[];
  core?: readonly string[];
  active?: readonly string[] | null;
  stopped?: readonly string[];
  /** Minimum score that may arm a server. Comes from settings `score_floor`. */
  scoreFloor?: number;
  /** Servers currently inside their cooldown window. */
  cooldown?: readonly string[];
  /** Negative keyword list (data-driven, from the intent map). */
  negative?: readonly string[];
  /** Max servers armed per session by the plugin. */
  cap?: number;
}

export type ActivationAction = "activate" | "skip" | "hint";

export interface ActivationDecision {
  action: ActivationAction;
  server: string | null;
  line: string;
  reason: string;
}

export function foldAscii(value: string): string {
  return String(value ?? "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase();
}

export function normalizeMode(value: unknown): string {
  return String(value ?? "")
    .trim()
    .toLowerCase();
}

export function sanitizeText(text: string): string {
  return String(text ?? "").slice(0, MAX_PROMPT_CHARS);
}

/** Prompts pasted from the harness (templates, transcripts) must never arm anything. */
export function isHarnessText(text: string): boolean {
  const t = String(text ?? "");
  if (!t.trim()) return true;
  if (
    /<\/?[a-z][a-z0-9_-]*(?:\s[^<>]*)?>/i.test(t) &&
    /<\/(?:system|user|assistant|tools?|result)>/i.test(t)
  ) {
    return true;
  }
  if (/^\s*(?:#{1,6}\s*)?(?:REPORT|DIFF|PATCH|SPEC|GOAL)\b/m.test(t) && t.split("\n").length > 20) {
    return true;
  }
  return false;
}

export function wordPresent(haystackFolded: string, needle: string): boolean {
  const n = foldAscii(needle).trim();
  if (!n) return false;
  const idx = haystackFolded.indexOf(n);
  if (idx < 0) return false;
  if (idx === 0) return true;
  return !/[a-z0-9]/.test(haystackFolded.charAt(idx - 1));
}

export function mentionsServer(text: string, server: string): boolean {
  if (!server) return false;
  return wordPresent(foldAscii(text), server);
}

/**
 * A message that names a server and carries a negative keyword is never armed,
 * however high the score is.
 */
export function isNegative(
  text: string,
  server: string,
  keywords: readonly string[] = DEFAULT_NEGATIVE_KEYWORDS,
): boolean {
  if (!server) return false;
  if (!mentionsServer(text, server)) return false;
  const folded = foldAscii(text);
  return keywords.some((word) => wordPresent(folded, word));
}

/** Backwards-compatible alias: the old meta guard is now the data-driven one. */
export function isMetaQuestion(
  text: string,
  server: string,
  keywords: readonly string[] = DEFAULT_NEGATIVE_KEYWORDS,
): boolean {
  return isNegative(text, server, keywords);
}

export function cooldownActive(
  server: string,
  cooldown: Readonly<Record<string, number>>,
  nowSeconds: number,
  minutes: number,
): boolean {
  if (!server) return false;
  if (!Number.isFinite(minutes) || minutes <= 0) return false;
  const stamp = cooldown[server];
  if (!Number.isFinite(stamp) || stamp <= 0) return false;
  const seconds = stamp > 1e11 ? stamp / 1000 : stamp;
  if (seconds > nowSeconds) {
    // Stamped in the future (clock jump): treat as active, it expires on its own.
    return true;
  }
  return nowSeconds - seconds < minutes * 60;
}

export function normalizeScoreFloor(value: unknown): number {
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n) || n < 0) return DEFAULT_SCORE_FLOOR;
  return n;
}

export function normalizeCap(value: unknown): number {
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n) || n < 1) return MAX_SESSION_ARMED;
  return Math.floor(n);
}

export function systemLine(server: string, ttlMinutes: number = DEFAULT_TTL_MINUTES): string {
  return `[mcp-activator] ${server} aktivni (${ttlMinutes}m).`;
}

export function capHintLine(server: string, cap: number = MAX_SESSION_ARMED): string {
  return `[mcp-activator] ${server} zustava skryty (strop ${cap} servery/session) — rucne: oc-mcp on ${server}`;
}

export function decideActivation(input: ActivationInput): ActivationDecision {
  const text = String(input.text ?? "");
  const server = input.server ?? null;
  const score = Number.isFinite(input.score) ? input.score : 0;
  const used = input.used ?? [];
  const core = input.core ?? CORE_SERVERS;
  const floor = normalizeScoreFloor(input.scoreFloor);
  const cap = normalizeCap(input.cap);
  const current = normalizeMode(input.mode);
  const keywords =
    input.negative && input.negative.length > 0 ? input.negative : DEFAULT_NEGATIVE_KEYWORDS;

  if (current !== "auto" && current !== "hint") {
    return { action: "skip", server, line: "", reason: "mode" };
  }
  if (!text.trim()) {
    return { action: "skip", server, line: "", reason: "empty" };
  }
  if (isHarnessText(text)) {
    return { action: "skip", server, line: "", reason: "harness" };
  }
  if (!server) {
    return { action: "skip", server: null, line: "", reason: "no-candidate" };
  }
  if (score < floor) {
    return { action: "skip", server, line: "", reason: "floor" };
  }
  if (isNegative(text, server, keywords)) {
    return { action: "skip", server, line: "", reason: "negative" };
  }
  if ((input.cooldown ?? []).includes(server)) {
    return { action: "skip", server, line: "", reason: "cooldown" };
  }
  if (core.includes(server)) {
    return { action: "skip", server, line: "", reason: "core" };
  }
  if ((input.stopped ?? []).includes(server)) {
    return { action: "skip", server, line: "", reason: "stopped" };
  }
  if ((input.active ?? []).includes(server)) {
    return { action: "skip", server, line: "", reason: "already-active" };
  }
  if (used.includes(server)) {
    return { action: "skip", server, line: "", reason: "session-used" };
  }
  if (used.length >= cap) {
    return { action: "hint", server: null, line: capHintLine(server, cap), reason: "cap" };
  }
  if (current === "hint") {
    // Hint mode never writes the config; it still announces what would be armed.
    return { action: "hint", server, line: systemLine(server), reason: "hint" };
  }
  return { action: "activate", server, line: systemLine(server), reason: "auto" };
}

/** Inert plugin shape, so a broken import never takes the harness down. */
export default {
  id: "oc-mcp-activator-core",
  server: async () => ({}),
};
