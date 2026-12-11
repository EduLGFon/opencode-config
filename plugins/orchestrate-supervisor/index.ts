import { Plugin } from "@opencode/plugin"
import { execFile } from "node:child_process"
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const SCRIPT = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "skills",
  "orchestrate",
  "scripts",
  "supervise.py",
)

// Match the shell tool default foreground timeout (120s in opencode v2.3+).
// supervise.py fans out one opencode api call per unit, so a 60s cap times
// out on tasks with more than a few units and looks like a stall.
const TIMEOUT_MS = 120000
const OUTPUT_LIMIT = 50000

function runScript(args: Array<string>, signal?: AbortSignal): Promise<string> {
  return new Promise((resolvePromise, reject) => {
    if (signal?.aborted) {
      reject(new Error("cancelled"))
      return
    }
    execFile(
      "python3",
      [SCRIPT, ...args],
      { timeout: TIMEOUT_MS, maxBuffer: 4 * 1024 * 1024, signal },
      (error, stdout, stderr) => {
        if (error) {
          const msg = (stderr || error.message || "").slice(0, 2000)
          // Distinguish cancellation from real failures so the orchestrator
          // does not record an abort as a supervision error.
          if (signal?.aborted || (error as NodeJS.ErrnoException).code === "ABORT_ERR") {
            reject(new Error("cancelled"))
            return
          }
          if ((error as NodeJS.ErrnoException).code === "ETIMEDOUT") {
            reject(new Error("supervise.py timed out after 120s; run with --unit for one unit or check server load. " + msg))
            return
          }
          reject(new Error("supervise.py failed: " + msg))
          return
        }
        resolvePromise(stdout.slice(0, OUTPUT_LIMIT) || "(no output)")
      },
    )
  })
}

type StatusInput = { task: string; unit?: string }
type ProbeInput = { task: string; unit?: string; record?: boolean }
type OrphansInput = { task: string; all?: boolean; cancel?: boolean; cancelSuspects?: boolean; reason?: string }
type CancelInput = { task: string; unit?: string; session?: string; reason: string }

type ToolContext = {
  sessionID: string
  agent: string
  messageID: string
  signal: AbortSignal
}

export default Plugin.define({
  id: "orchestrate-supervisor",
  async setup(ctx) {
    await ctx.tool.transform((editor) => {
      editor.add({
        name: "supervise_status",
        description:
          "Live state of an orchestration task's sessions and background jobs (running/idle/unrecorded). Read-only.",
        input: {
          type: "object",
          properties: {
            task: { type: "string", description: "orchestration task slug" },
            unit: { type: "string", description: "unit id; omit for the whole task" },
          },
          required: ["task"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as StatusInput
          const args = ["status", "--task", argsIn.task]
          if (argsIn.unit) args.push("--unit", argsIn.unit)
          return { content: await runScript(args, (context as ToolContext).signal) }
        },
      })

      editor.add({
        name: "supervise_probe",
        description:
          "Detect live rate limits for an orchestration task's sessions from server logs and recent messages. Read-only unless record is true, which writes rate-limit calls into the task ledger.",
        input: {
          type: "object",
          properties: {
            task: { type: "string", description: "orchestration task slug" },
            unit: { type: "string", description: "unit id; omit for the whole task" },
            record: { type: "boolean", description: "record hits as rate-limit calls" },
          },
          required: ["task"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as ProbeInput
          const args = ["probe", "--task", argsIn.task, "--json"]
          if (argsIn.unit) args.push("--unit", argsIn.unit)
          if (argsIn.record) args.push("--record")
          return { content: await runScript(args, (context as ToolContext).signal) }
        },
      })

      editor.add({
        name: "supervise_orphans",
        description:
          "List running shell jobs whose owning session is idle, scoped to the task. Read-only by default; set cancel to stop each orphan (task-owned only). Exit 1 means orphans were found.",
        input: {
          type: "object",
          properties: {
            task: { type: "string", description: "orchestration task slug" },
            all: { type: "boolean", description: "scan every job on the server" },
            cancel: { type: "boolean", description: "cancel each discovered orphan" },
           cancelSuspects: { type: "boolean", description: "with cancel, also cancel shells still owned by an active session (hung builds/tests)" },
            reason: { type: "string", description: "audit reason for cancel" },
          },
          required: ["task"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as OrphansInput
          const args = ["orphans", "--task", argsIn.task, "--json"]
          if (argsIn.all) args.push("--all")
          if (argsIn.cancel) {
            args.push("--cancel", "--reason", argsIn.reason || "orphaned background shell")
            if (argsIn.cancelSuspects) args.push("--cancel-suspects")
          }
          return { content: await runScript(args, (context as ToolContext).signal) }
        },
      })

      editor.add({
        name: "supervise_cancel",
        description:
          "Interrupt one orchestration task session (unit or session id plus reason). The target must be recorded in the task manifest; ordinary sessions must also be inside the caller's session subtree. Pipeline root sessions are task-owned. Anything else is refused. Never deletes sessions.",
        input: {
          type: "object",
          properties: {
            task: { type: "string", description: "orchestration task slug" },
            unit: { type: "string", description: "unit id" },
            session: { type: "string", description: "session id (alternative to unit)" },
            reason: { type: "string", description: "why the session is stopped" },
          },
          required: ["task", "reason"],
          additionalProperties: false,
        },
        options: { codemode: true },
        execute: async (input, context) => {
          const argsIn = input as CancelInput
          const caller = (context as ToolContext).sessionID
          if (!caller) throw new Error("missing caller sessionID")
          const args = ["interrupt", "--task", argsIn.task, "--caller", caller]
          if (argsIn.unit) args.push("--unit", argsIn.unit)
          else if (argsIn.session) args.push("--session", argsIn.session)
          else throw new Error("pass unit or session")
          args.push("--reason", argsIn.reason)
          return { content: await runScript(args, (context as ToolContext).signal) }
        },
      })
    })
  },
})
