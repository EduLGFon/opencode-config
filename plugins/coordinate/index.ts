import { Plugin } from "@opencode/plugin"
import { execFile } from "node:child_process"
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const SCRIPT = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "skills",
  "coordinate",
  "scripts",
  "coord.py",
)

const TIMEOUT_MS = 120000
const GUARD_TIMEOUT_MS = 15000
const HOOK_TIMEOUT_MS = 10000
const TOUCH_INTERVAL_MS = 15000
const OUTPUT_LIMIT = 50000
const WRITE_TOOLS = new Set([
  "edit",
  "write",
  "apply_patch",
  "patch",
  "multiedit",
  "edit_file",
  "write_file",
])

type ExecResult = { code: number; stdout: string; stderr: string; failed: boolean }

function execPython(args: string[], signal?: AbortSignal, timeout = TIMEOUT_MS): Promise<ExecResult> {
  return new Promise((resolvePromise, reject) => {
    if (signal?.aborted) {
      reject(new Error("cancelled"))
      return
    }
    execFile(
      "python3",
      [SCRIPT, ...args],
      { timeout, maxBuffer: 4 * 1024 * 1024, signal },
      (error, stdout, stderr) => {
        if (signal?.aborted || (error as NodeJS.ErrnoException | null)?.code === "ABORT_ERR") {
          reject(new Error("cancelled"))
          return
        }
        if (error) {
          const rawCode = (error as NodeJS.ErrnoException).code
          const numeric = typeof rawCode === "number"
          resolvePromise({
            code: numeric ? rawCode : 1,
            stdout: String(stdout || ""),
            stderr: String(stderr || error.message || ""),
            failed: !numeric,
          })
          return
        }
        resolvePromise({ code: 0, stdout: String(stdout || ""), stderr: String(stderr || ""), failed: false })
      },
    )
  })
}

async function runCoord(args: string[], signal?: AbortSignal) {
  const result = await execPython(args, signal)
  if (result.code !== 0) {
    const message = (result.stderr || result.stdout || `coord.py exited ${result.code}`).trim()
    throw new Error(message.slice(0, 2000) || "coord.py failed")
  }
  const output = result.stdout.trim() ? result.stdout.slice(0, OUTPUT_LIMIT) : "(no output)"
  return { content: output }
}

function extractPath(input: unknown): string | null {
  if (!input || typeof input !== "object") return null
  const data = input as Record<string, unknown>
  for (const key of ["filePath", "filepath", "file_path", "path"]) {
    const value = data[key]
    if (typeof value === "string" && value) return value
  }
  return null
}

type RegisterInput = { task?: string; role?: string; summary?: string; ttlSeconds?: number }
type SendInput = { to: string; body: string; topic?: string; replyTo?: string }
type InboxInput = { peek?: boolean; limit?: number }
type ClaimInput = { paths: Array<string>; task?: string; note?: string; ttlSeconds?: number }
type ReleaseInput = { id?: string }
type ProposeInput = {
  title: string
  body?: string
  options?: Array<string>
  quorum?: number
  deadlineSeconds?: number
}
type VoteInput = { proposal: string; choice: string; reason?: string }
type ProposalsInput = { all?: boolean }

type ToolContext = {
  sessionID: string
  signal: AbortSignal
}

export default Plugin.define({
  id: "coordinate-mailbox",
  async setup(ctx) {
    const repo = (ctx as unknown as { location?: { directory?: string } }).location?.directory || process.cwd()
    const baseAgent = (sessionID: string, args: string[]) => [...args, "--agent", sessionID, "--repo", repo]
    const lastTouch = new Map<string, number>()

    const touchSession = async (sessionID: string, agent: string) => {
      const nowMs = Date.now()
      const last = lastTouch.get(sessionID) || 0
      if (nowMs - last < TOUCH_INTERVAL_MS) return
      lastTouch.set(sessionID, nowMs)
      const result = await execPython(
        ["heartbeat", "--create", "--agent", sessionID, "--role", agent, "--repo", repo],
        undefined,
        HOOK_TIMEOUT_MS,
      )
      if (result.failed) {
        console.error("coord auto-heartbeat unavailable:", (result.stderr || `exit ${result.code}`).trim().slice(0, 300))
      }
    }

    await ctx.tool.transform((editor) => {
      editor.add({
        name: "coord_register",
        description:
          "Register this session in the repository coordination mailbox or refresh its heartbeat. Records task, role, summary and branch, enables the write guard for this session, and renews active claims. Call at session start when sharing the repository with peers and again each turn to stay live.",
        input: {
          type: "object",
          properties: {
            task: { type: "string", description: "short task or program slug" },
            role: { type: "string", description: "role label, for example orchestrator or worker" },
            summary: { type: "string", description: "one-line description of current work" },
            ttlSeconds: { type: "integer", minimum: 1, description: "presence time to live in seconds" },
          },
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as RegisterInput
          const args = ["register", "--guard"]
          if (argsIn.task) args.push("--task", argsIn.task)
          if (argsIn.role) args.push("--role", argsIn.role)
          if (argsIn.summary) args.push("--summary", argsIn.summary)
          if (argsIn.ttlSeconds) args.push("--ttl", String(argsIn.ttlSeconds))
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_status",
        description:
          "Snapshot of the repository coordination mailbox for this session: live agents, active path claims, open proposals, recent decisions and unread message count. Read-only.",
        input: { type: "object", properties: {}, additionalProperties: false },
        options: { codemode: true },
        execute: async (_input, context) => {
          const args = baseAgent((context as ToolContext).sessionID, ["status"])
          return runCoord(args, (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_send",
        description:
          "Send a coordination message to a peer session id or 'all'. Messages are appended to the shared mailbox log and read by peers through coord_inbox.",
        input: {
          type: "object",
          properties: {
            to: { type: "string", description: "recipient agent/session id, or 'all'" },
            body: { type: "string", description: "message text" },
            topic: { type: "string", description: "optional topic label" },
            replyTo: { type: "string", description: "optional message id being replied to" },
          },
          required: ["to", "body"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as SendInput
          const args = ["send", "--to", argsIn.to, "--body", argsIn.body]
          if (argsIn.topic) args.push("--topic", argsIn.topic)
          if (argsIn.replyTo) args.push("--reply-to", argsIn.replyTo)
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_inbox",
        description:
          "Read unread coordination messages for this session. Marks delivered messages read unless peek is true. Call at the start of each turn and before claiming paths or merging.",
        input: {
          type: "object",
          properties: {
            peek: { type: "boolean", description: "read without marking messages as read" },
            limit: { type: "integer", minimum: 1, description: "maximum messages to return" },
          },
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as InboxInput
          const args = ["inbox"]
          if (argsIn.peek) args.push("--peek")
          if (argsIn.limit) args.push("--limit", String(argsIn.limit))
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_claim",
        description:
          "Claim repo-relative paths or globs before editing. Fails when another agent holds an overlapping active claim. Active claims renew on guarded writes and heartbeats; release when done. Shared surfaces (public API, schema, AGENTS.md, DECISIONS.md) need a claim plus proposal.",
        input: {
          type: "object",
          properties: {
            paths: {
              type: "array",
              items: { type: "string" },
              minItems: 1,
              description: "repo-relative file paths, directories or globs",
            },
            task: { type: "string", description: "optional task slug" },
            note: { type: "string", description: "optional reason or scope note" },
            ttlSeconds: { type: "integer", minimum: 1, description: "claim lease time in seconds" },
          },
          required: ["paths"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as ClaimInput
          const args = ["claim"]
          for (const path of argsIn.paths) args.push("--path", path)
          if (argsIn.task) args.push("--task", argsIn.task)
          if (argsIn.note) args.push("--note", argsIn.note)
          if (argsIn.ttlSeconds) args.push("--ttl", String(argsIn.ttlSeconds))
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_release",
        description:
          "Release one path claim by id, or all of this session's claims when id is omitted. Call after finishing or merging the claimed work.",
        input: {
          type: "object",
          properties: {
            id: { type: "string", description: "claim id; omit to release all own claims" },
          },
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as ReleaseInput
          const args = ["release"]
          if (argsIn.id) args.push("--id", argsIn.id)
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_propose",
        description:
          "Open a proposal for peers to agree on. Without options it is yes/no (vote approve, object or abstain). With two or more options, votes pick an option or abstain. Resolves early when every participant has voted and quorum is met, otherwise at the deadline; objections block and approvals append a decision record.",
        input: {
          type: "object",
          properties: {
            title: { type: "string", description: "short proposal title" },
            body: { type: "string", description: "optional rationale" },
            options: {
              type: "array",
              items: { type: "string" },
              minItems: 2,
              description: "two or more option names; omit for a yes/no proposal",
            },
            quorum: { type: "integer", minimum: 1, description: "decisive votes needed, default 1" },
            deadlineSeconds: { type: "integer", minimum: 1, description: "seconds until the deadline, default 300" },
          },
          required: ["title"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as ProposeInput
          const args = ["propose", "--title", argsIn.title]
          if (argsIn.body) args.push("--body", argsIn.body)
          for (const option of argsIn.options || []) args.push("--option", option)
          if (argsIn.quorum) args.push("--quorum", String(argsIn.quorum))
          if (argsIn.deadlineSeconds) args.push("--deadline", String(argsIn.deadlineSeconds))
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_vote",
        description:
          "Vote on an open proposal. For yes/no proposals choose approve, object or abstain. For options proposals choose one option or abstain. Voting again before resolution replaces your vote. Closed proposals reject votes.",
        input: {
          type: "object",
          properties: {
            proposal: { type: "string", description: "proposal id" },
            choice: { type: "string", description: "option, approve, object or abstain" },
            reason: { type: "string", description: "optional short reason" },
          },
          required: ["proposal", "choice"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as VoteInput
          const args = ["vote", argsIn.proposal, "--choice", argsIn.choice]
          if (argsIn.reason) args.push("--reason", argsIn.reason)
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })

      editor.add({
        name: "coord_proposals",
        description:
          "List open proposals with options, votes, deadlines and status. Resolves expired proposals first. Set all to include closed proposals.",
        input: {
          type: "object",
          properties: {
            all: { type: "boolean", description: "include closed proposals" },
          },
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as ProposalsInput
          const args = ["proposals"]
          if (argsIn.all) args.push("--all")
          return runCoord(baseAgent((context as ToolContext).sessionID, args), (context as ToolContext).signal)
        },
      })
    })

    await ctx.tool.hook("execute.before", async (event) => {
      try {
        await touchSession(String(event.sessionID), String(event.agent))
      } catch (error) {
        console.error("coord auto-heartbeat failed:", error instanceof Error ? error.message : String(error))
      }
      if (!WRITE_TOOLS.has(event.tool)) return
      const filePath = extractPath(event.input)
      if (!filePath) return
      const args = [
        "guard",
        "--agent",
        String(event.sessionID),
        "--file",
        filePath,
        "--repo",
        repo,
      ]
      const result = await execPython(args, undefined, GUARD_TIMEOUT_MS)
      if (result.failed) {
        // Infrastructure failure: never brick edits, surface the problem in logs.
        console.error("coord guard unavailable:", (result.stderr || `exit ${result.code}`).trim().slice(0, 500))
        return
      }
      if (result.code === 0) return
      throw new Error((result.stderr || "write blocked by coordinate guard").trim().slice(0, 2000))
    })

    await ctx.session.hook("context", async (event) => {
      try {
        const sessionID = String(event.sessionID)
        const agent = String(event.agent)
        const result = await execPython(
          ["brief", "--agent", sessionID, "--role", agent, "--repo", repo],
          undefined,
          HOOK_TIMEOUT_MS,
        )
        if (result.failed) {
          console.error("coord brief unavailable:", (result.stderr || `exit ${result.code}`).trim().slice(0, 300))
          return
        }
        if (result.code !== 0) return
        lastTouch.set(sessionID, Date.now())
        const text = result.stdout.trim()
        if (!text) return
        event.system.push({ type: "text", text })
      } catch (error) {
        console.error("coord context injection failed:", error instanceof Error ? error.message : String(error))
      }
    })
  },
})