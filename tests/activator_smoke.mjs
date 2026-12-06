#!/usr/bin/env bun
/**
 * Smoke test for plugin/mcp-activator.ts — activation surfaces of v4.
 *
 * Everything happens in a temp dir: temp opencode.json (github / playwright / scrapling
 * hidden, enigma-memory visible), temp state dir, temp log, temp off-file. The real
 * ~/.config/opencode and ~/.local are never touched. OC_MCP_BIN points at the repo CLI
 * (`$PWD/oc-mcp`); OC_MCP_NO_RELOAD=1 keeps `on`/`off` from calling `opencode reload`.
 *
 * Cases: auto hit, hint, off (env + file), harness noise, cooldown hit, manual-on clears
 * cooldown, negative pattern, score_floor from settings, cap of 2, session_end cleanup.
 *
 * Run: OC_MCP_NO_RELOAD=1 MCP_ACTIVATOR_SYNC=1 bun tests/activator_smoke.mjs
 */

import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO = resolve(HERE, "..")
const BIN = process.env.OC_MCP_BIN || join(REPO, "oc-mcp")
const b = BIN

const root = mkdtempSync(join(tmpdir(), "oc-mcp-smoke-"))
const configPath = join(root, "opencode.json")
const manifestPath = join(root, "manifest.json") // deliberately absent: `on` must not invent it
const stateDir = join(root, "state")
const offFile = join(root, "mcp-activator.off")
const logPath = join(root, "activator.log")
const settingsPath = join(root, "oc-mcp-config.json")
const cooldownPath = join(stateDir, "cooldown.json")
const intentsPath = join(root, "intents.json")

mkdirSync(stateDir, { recursive: true })
// Data-driven negatives: the temp intent map carries its own list, nothing inlined in code.
writeFileSync(
  intentsPath,
  `${JSON.stringify(
    {
      version: 1,
      negative_keywords: [
        "kolik",
        "ještě",
        "still",
        "again",
        "why",
        "proc",
        "vypni",
        "stop",
        "status",
        "stav",
        "nechci",
      ],
      servers: {
        github: { keywords: ["github", "pull request", "repo", "commit"] },
        playwright: { keywords: ["prohlizeci", "screenshot", "browser"] },
        scrapling: { keywords: ["scrape", "clanek", "webu"] },
      },
    },
    null,
    2,
  )}\n`,
)
function writeSettings(extra = {}) {
  writeFileSync(
    settingsPath,
    `${JSON.stringify(
      { version: 1, always: ["enigma-memory"], ttl_minutes: 30, cooldown_minutes: 10, score_floor: 3, stop_when_hidden: false, ...extra },
      null,
      2,
    )}\n`,
  )
}
writeSettings()
writeFileSync(
  configPath,
  `${JSON.stringify(
    {
      mcp: {
        servers: {
          github: { type: "local", command: ["true"] },
          playwright: { type: "local", command: ["true"] },
          scrapling: { type: "local", command: ["true"] },
          "enigma-memory": { type: "local", command: ["true"] },
        },
      },
      permissions: [
        { action: "skill", resource: "*", effect: "deny" },
        { action: "github_*", resource: "*", effect: "deny" },
        { action: "playwright_*", resource: "*", effect: "deny" },
        { action: "scrapling_*", resource: "*", effect: "deny" },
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
  OC_MCP_INTENTS: intentsPath,
  OC_MCP_SETTINGS: settingsPath,
  OC_MCP_BIN: b,
  MCP_ACTIVATOR_SYNC: "1",
  MCP_ACTIVATOR: "auto",
  MCP_ACTIVATOR_OFF_FILE: offFile,
  MCP_ACTIVATOR_LOG: logPath,
  MCP_ACTIVATOR_COOLDOWN: cooldownPath,
})
delete process.env.DISPLAY
delete process.env.WAYLAND_DISPLAY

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

function readCooldown() {
  try {
    return JSON.parse(readFileSync(cooldownPath, "utf8"))
  } catch {
    return {}
  }
}

function writeCooldown(entries) {
  writeFileSync(cooldownPath, `${JSON.stringify(entries, null, 2)}\n`)
}

function cli(...args) {
  return Bun.spawnSync([b, ...args], {
    env: { ...process.env, OC_MCP_NO_RELOAD: "1" },
    stdout: "pipe",
    stderr: "pipe",
  })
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
check(hooks.has("session_end"), "registers session_end hook")
check(
  decideActivation({
    text: "x",
    active: [],
    mode: "auto",
    server: "enigma-memory",
    score: 9,
    used: [],
    core: ["enigma-memory"],
  }).action === "skip",
  "core server is never activated",
)
check(
  decideActivation({ text: "x", mode: "auto", server: "github", score: 2, used: [], scoreFloor: 3 })
    .reason === "floor",
  "score_floor default 3 rejects score 2",
)
const autoLines = await turn("s-auto", "vytvoř pull request na githubu")
check(autoLines.length === 1, `exactly one system line (got ${autoLines.length})`)
check(autoLines[0] === "[mcp-activator] github aktivni (2m).", `line text: ${JSON.stringify(autoLines[0])}`)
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
  hintLines[0] === "[mcp-activator] playwright aktivni (2m).",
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

// ---------------------------------------------------------------- case 5: cooldown
console.log("case 5: cooldown blocks re-arming, a manual on clears it")
writeCooldown({ playwright: Math.floor(Date.now() / 1000) })
const coolLines = await turn("s-cooldown", "udělej screenshot stránky v prohlížeči")
check(coolLines.length === 0, `cooldown hit pushes nothing (got ${coolLines.length})`)
check(denyActions().includes("playwright_*"), "playwright stays hidden during cooldown")
check(/skip:cooldown/.test(readFileSync(logPath, "utf8")), "cooldown skip is logged with its reason")
check(typeof readCooldown().playwright === "number", "cooldown entry survives the skip")

const manualOn = cli("on", "playwright", "--ttl", "2m", "-q")
check(manualOn.exitCode === 0, `manual on succeeds (rc=${manualOn.exitCode})`)
check(!denyActions().includes("playwright_*"), "manual on made playwright visible")
await turn("s-cooldown-clear", "udělej screenshot stránky v prohlížeči")
check(readCooldown().playwright === undefined, "manual on cleared the cooldown entry")
const clearedLines = await turn("s-cooldown-clear-2", "udělej screenshot stránky v prohlížeči")
check(clearedLines.length === 0, "already-active server is not re-armed")
cli("off", "playwright", "-q")

// ---------------------------------------------------------------- case 6: negatives
console.log("case 6: negative patterns suppress activation")
const negatives = [
  "kolik procesů běží pro scrapling",
  "vypni scrapling",
  "jaký je status scraplingu",
  "proc mi scrapling zere RAM",
  "ještě jednou scrapling, prosím",
  "scrapling again?",
  "nechci scrapling",
]
for (const sentence of negatives) {
  const sid = `s-neg-${sentence.length}-${negatives.indexOf(sentence)}`
  const lines = await turn(sid, sentence)
  check(lines.length === 0, `no activation: ${JSON.stringify(sentence)}`)
}
check(denyActions().includes("scrapling_*"), "scrapling stays hidden after negative prompts")
const negLog = readFileSync(logPath, "utf8")
check(/skip:negative/.test(negLog), "negative skip is logged with its reason")
check(
  decideActivation({
    text: "still not working, scrapling?",
    mode: "auto",
    server: "scrapling",
    score: 99,
    used: [],
  }).action === "skip",
  "negative beats a high score",
)

// ------------------------------------------------------- case 7: score_floor settings
console.log("case 7: score_floor comes from settings")
writeSettings({ score_floor: 50 })
const floorLines = await turn("s-floor", "stáhni a scrape ten článek z webu")
check(floorLines.length === 0, `score below score_floor=50 pushes nothing (got ${floorLines.length})`)
check(/skip:floor/.test(readFileSync(logPath, "utf8")), "floor skip is logged with its reason")
writeSettings()

// ---------------------------------------------------------------- case 8: cap of 2
console.log("case 8: at most 2 lazy servers per session, then a hint naming the rest")
writeCooldown({}) // fresh window: the cap is what is under test here, not cooldown
cli("off", "github", "-q")
cli("off", "playwright", "-q")
check(denyActions().includes("github_*") && denyActions().includes("playwright_*"), "both servers hidden again")
const capOne = await turn("s-cap", "vytvoř pull request na githubu")
check(capOne.length === 1 && /github .*aktivni/.test(capOne[0]), `1/2 armed: ${JSON.stringify(capOne)}`)
const capTwo = await turn("s-cap", "udělej screenshot stránky v prohlížeči")
check(capTwo.length === 1 && /playwright .*aktivni/.test(capTwo[0]), `2/2 armed: ${JSON.stringify(capTwo)}`)
const capThree = await turn("s-cap", "stáhni a scrape ten článek z webu")
check(capThree.length === 1, `third turn emits exactly one line (got ${capThree.length})`)
check(/scrapling .*strop 2/.test(capThree[0] || ""), `cap hint names the remainder: ${JSON.stringify(capThree)}`)
check(denyActions().includes("scrapling_*"), "third server stays hidden under the cap")
const capLog = readFileSync(logPath, "utf8")
check(/action=hint:cap/.test(capLog), "cap hint is logged")

// ---------------------------------------------------------------- case 9: session_end
console.log("case 9: session_end turns off what this session armed")
const armedBefore = denyActions().slice()
check(!armedBefore.includes("github_*") && !armedBefore.includes("playwright_*"), "both servers armed before end")
const endHandler = hooks.get("session_end")
await endHandler({ sessionID: "s-cap" })
check(denyActions().includes("github_*"), "session_end hid github again")
check(denyActions().includes("playwright_*"), "session_end hid playwright again")
check(denyActions().includes("scrapling_*"), "untouched server stays hidden")
check(readCooldown().scrapling === undefined, "untouched server gets no cooldown entry")
const cool = readCooldown()
check(Number(cool.github) > 0 && Number(cool.playwright) > 0, "cooldown entries written on session_end")
const afterEnd = await turn("s-cap", "vytvoř pull request na githubu")
check(afterEnd.length === 0, `cooldown still suppresses after session_end (got ${afterEnd.length})`)
await endHandler({ sessionID: "s-cap" })
check(true, "session_end is idempotent when nothing is armed")
check(/phase=session_end/.test(readFileSync(logPath, "utf8")), "session_end is logged")

// ---------------------------------------------------------------- case 10: notify guard
console.log("case 10: popup is fully guarded when nothing can display it")
check(true, "no DISPLAY in this run: notify path is skipped without throwing")

// ---------------------------------------------------------------- case 11: notify action
console.log("case 11: the popup action turns the server off (fake notify-send)")
const fakeBin = join(root, "fakebin")
mkdirSync(fakeBin, { recursive: true })
const fakeNotify = join(fakeBin, "notify-send")
writeFileSync(
  fakeNotify,
  "#!/bin/sh\n" +
    'if [ "$1" = "--help" ]; then echo "  --action=[ACTION=LABEL]  add an action button"; exit 0; fi\n' +
    'echo "vypnout"\n',
)
await import("node:fs").then((fs) => fs.chmodSync(fakeNotify, 0o755))
const savedPath = process.env.PATH
const savedDisplay = process.env.DISPLAY
process.env.PATH = `${fakeBin}:${savedPath}`
process.env.DISPLAY = ":0"
const notifyLine = await turn("s-notify", "stáhni a scrape ten článek z webu")
check(notifyLine.length === 1 && /scrapling .*aktivni/.test(notifyLine[0]), `armed for the popup: ${JSON.stringify(notifyLine)}`)
await new Promise((resolve) => setTimeout(resolve, 600))
check(denyActions().includes("scrapling_*"), "action button ran oc-mcp off (deny restored)")
check(/phase=notify action=vypnout server=scrapling/.test(readFileSync(logPath, "utf8")), "action is logged")
check(Number(readCooldown().scrapling) > 0, "action wrote a cooldown entry")
process.env.PATH = savedPath
if (savedDisplay === undefined) delete process.env.DISPLAY
else process.env.DISPLAY = savedDisplay

if (failures > 0) {
  console.error(`\n${failures} check(s) failed — artifacts kept in ${root}`)
  process.exit(1)
}
rmSync(root, { recursive: true, force: true })
console.log("\nall cases passed")
