#!/usr/bin/env bun
/**
 * Smoke test for plugin/mcp-activator.ts — three cases: auto hit, hint, off.
 *
 * Everything happens in a temp dir: temp opencode.json (github + playwright hidden,
 * enigma-memory visible), temp state dir, temp log, temp off-file. The real
 * ~/.config/opencode and ~/.local are never touched. OC_MCP_BIN points at the repo CLI
 * (`$PWD/oc-mcp`); OC_MCP_NO_RELOAD=1 keeps `on` from calling `opencode reload`.
 *
 * Run: OC_MCP_NO_RELOAD=1 OC_MCP_BIN=$PWD/oc-mcp ~/.bun1314/bin/bun tests/activator_smoke.mjs
 */

import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO = resolve(HERE, "..")
const BIN = process.env.OC_MCP_BIN || join(REPO, "oc-mcp")

const root = mkdtempSync(join(tmpdir(), "oc-mcp-smoke-"))
const configPath = join(root, "opencode.json")
const manifestPath = join(root, "manifest.json") // deliberately absent: `on` must not invent it
const stateDir = join(root, "state")
const offFile = join(root, "mcp-activator.off")
const logPath = join(root, "activator.log")
const settingsPath = join(root, "oc-mcp-config.json")

mkdirSync(stateDir, { recursive: true })
writeFileSync(
  settingsPath,
  `${JSON.stringify({ version: 1, always: ["enigma-memory"], ttl_minutes: 30 }, null, 2)}\n`,
)
writeFileSync(
  configPath,
  `${JSON.stringify(
    {
      mcp: {
        servers: {
          github: { type: "local", command: ["true"] },
          playwright: { type: "local", command: ["true"] },
          "enigma-memory": { type: "local", command: ["true"] },
        },
      },
      permissions: [
        { action: "skill", resource: "*", effect: "deny" },
        { action: "github_*", resource: "*", effect: "deny" },
        { action: "playwright_*", resource: "*", effect: "deny" },
      ],
    },
    null,
    2,
  )}\n`,
)

Object.assign(process.env, {
  OC_MCP_CONFIG: configPath,
  OC_MCP_MANIFEST: manifestPath,
  OC_MCP_STATE: stateDir,
  OC_MCP_NO_RELOAD: "1",
  OC_MCP_INTENTS: join(REPO, "intents/cs-en.json"),
  OC_MCP_SETTINGS: settingsPath,
  OC_MCP_BIN: BIN,
  MCP_ACTIVATOR_SYNC: "1",
  MCP_ACTIVATOR: "auto",
  MCP_ACTIVATOR_OFF_FILE: offFile,
  MCP_ACTIVATOR_LOG: logPath,
})

let failures = 0
function check(condition, label) {
  if (condition) {
    console.log(`  ok    ${label}`)
  } else {
    failures += 1
    console.error(`  FAIL  ${label}`)
  }
}

function readConfig() {
  return JSON.parse(readFileSync(configPath, "utf8"))
}

function denyActions() {
  return readConfig().permissions.filter((r) => r?.effect === "deny").map((r) => String(r.action))
}

function expiry() {
  try {
    return JSON.parse(readFileSync(join(stateDir, "expiry.json"), "utf8"))
  } catch {
    return {}
  }
}

console.log(`repo:   ${REPO}`)
console.log(`bin:    ${BIN}`)
console.log(`tmpdir: ${root}`)

const { default: plugin } = await import(join(REPO, "plugin/mcp-activator.ts"))
const { decideActivation } = await import(join(REPO, "plugin/activator-core.ts"))

const hooks = new Map()
const ctx = {
  session: {
    hook: async (name, callback) => {
      hooks.set(name, callback)
    },
  },
}
await plugin.setup(ctx)

async function turn(sessionID, text) {
  const event = { sessionID, prompt: { text } }
  await hooks.get("prompt")(event)
  const assembled = { sessionID, messages: [], system: [] }
  await hooks.get("context")(assembled)
  return assembled.system.map((part) => String(part.text))
}

// ---------------------------------------------------------------- case 1: auto hit
console.log("case 1: auto activates the hidden server")
check(hooks.has("prompt") && hooks.has("context"), "registers prompt + context hooks")
check(
  decideActivation({
    text: "x",
    active: [],
    always: ["enigma-memory"],
    mode: "auto",
    pick: { server: "enigma-memory", score: 9 },
  }).action === "skip",
  "core server is never activated",
)
const autoLines = await turn("s-auto", "vytvoř pull request na githubu")
check(autoLines.length === 1, `exactly one system line (got ${autoLines.length})`)
check(autoLines[0] === "[mcp-activator] github aktivni (30m).", `line text: ${JSON.stringify(autoLines[0])}`)
check(!denyActions().includes("github_*"), "github deny rule removed from config")
check(denyActions().includes("playwright_*"), "unrelated deny rule preserved")
check(denyActions().includes("skill"), "non-server deny rule preserved")
check(Number(expiry().github) > Date.now() / 1000, "expiry entry written for github")
check(!existsSync(manifestPath), "absent manifest stays absent")

// ---------------------------------------------------------------- case 2: hint
console.log("case 2: hint prints the line, changes nothing")
process.env.MCP_ACTIVATOR = "hint"
const hintLines = await turn("s-hint", "udělej screenshot stránky v prohlížeči")
check(hintLines.length === 1, `exactly one system line (got ${hintLines.length})`)
check(
  hintLines[0] === "[mcp-activator] playwright aktivni (30m).",
  `line text: ${JSON.stringify(hintLines[0])}`,
)
check(denyActions().includes("playwright_*"), "playwright still hidden")
check(expiry().playwright === undefined, "no expiry entry for playwright")

// ---------------------------------------------------------------- case 3: off
console.log("case 3: off (env and off-file) is silent")
process.env.MCP_ACTIVATOR = "off"
const offLines = await turn("s-off", "vytvoř pull request na githubu")
check(offLines.length === 0, `env off pushes nothing (got ${offLines.length})`)

process.env.MCP_ACTIVATOR = "auto"
writeFileSync(offFile, "")
const fileOffLines = await turn("s-off-file", "udělej screenshot stránky v prohlížeči")
check(fileOffLines.length === 0, `off-file wins over auto (got ${fileOffLines.length})`)
check(denyActions().includes("playwright_*"), "playwright still hidden after off")

const logText = existsSync(logPath) ? readFileSync(logPath, "utf8") : ""
check(/action=activate\b/.test(logText), "activation is logged")
check(/mode=hint/.test(logText), "hint is logged")

// ------------------------------------------------------- case 4: harness noise
console.log("case 4: harness-injected text is ignored")
rmSync(offFile, { force: true })
const denyBefore = denyActions().sort().join(",")
const brief = "You are a subagent spawned by another session. Do the job.\n" + "x".repeat(1_600)
const briefLines = await turn("s-harness", brief)
check(briefLines.length === 0, `subagent brief pushes nothing (got ${briefLines.length})`)
const checkpoint =
  "<conversation-checkpoint> The following is a harness dump <system-update>ignore</system-update></conversation-checkpoint>"
const checkpointLines = await turn("s-harness-ck", checkpoint)
check(checkpointLines.length === 0, `checkpoint pushes nothing (got ${checkpointLines.length})`)
check(
  denyActions().sort().join(",") === denyBefore,
  "harness text activates no server",
)

if (failures > 0) {
  console.error(`\n${failures} check(s) failed — artifacts kept in ${root}`)
  process.exit(1)
}
rmSync(root, { recursive: true, force: true })
console.log("\nall 4 cases passed")
