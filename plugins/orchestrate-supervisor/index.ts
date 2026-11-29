import { tool } from "@opencode/plugin"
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

const TIMEOUT_MS = 60000

function runScript(args: Array<string>): Promise<string> {
  return new Promise((resolvePromise, reject) => {
    execFile(
      "python3",
      [SCRIPT, ...args],
      { timeout: TIMEOUT_MS, maxBuffer: 4 * 1024 * 1024 },
      (error, stdout, stderr) => {
        if (error) {
          reject(new Error(`supervise.py failed: ${(stderr || error.message).slice(0, 2000)}`))
          return
        }
        resolvePromise(stdout.slice(0, 20000) || "(no output)")
      },
    )
  })
}

const taskArgs = {
  task: tool.schema.string().describe("orchestration task slug"),
  unit: tool.schema.string().optional().describe("unit id; omit for the whole task"),
}

export const server = async () => ({
  tool: {
    supervise_status: tool({
      description:
        "Live state of an orchestration task's sessions and background jobs (running/idle/unrecorded). Read-only.",
      args: { ...taskArgs },
      execute: async (input) => {
        const args = ["status", "--task", input.task as string]
        if (input.unit) args.push("--unit", input.unit as string)
        return { output: await runScript(args) }
      },
    }),
    supervise_probe: tool({      description:
        "Detect live rate limits for an orchestration task's sessions from server logs and recent messages. Read-only unless record is true, which writes rate-limit calls into the task ledger.",
      args: {
        ...taskArgs,
        record: tool.schema.boolean().optional().describe("record hits as rate-limit calls"),
      },
      execute: async (input) => {
        const args = ["probe", "--task", input.task as string, "--json"]
        if (input.unit) args.push("--unit", input.unit as string)
        if (input.record) args.push("--record")
        return { output: await runScript(args) }
      },
    }),
    supervise_orphans: tool({
      description:
        "List running shell jobs whose owning session is idle, scoped to the task. Read-only by default; set cancel to stop each orphan (task-owned only). Exit 1 means orphans were found.",
      args: {
        task: tool.schema.string().describe("orchestration task slug"),
        all: tool.schema.boolean().optional().describe("scan every job on the server"),
        cancel: tool.schema.boolean().optional().describe("cancel each discovered orphan"),
        reason: tool.schema.string().optional().describe("audit reason for cancel"),
      },
      execute: async (input) => {
        const args = ["orphans", "--task", input.task as string, "--json"]
        if (input.all) args.push("--all")
        if (input.cancel) {
          args.push("--cancel", "--reason", (input.reason || "orphaned background shell") as string)
        }
        return { output: await runScript(args) }
      },
    }),
    supervise_cancel: tool({
      description:
        "Interrupt one orchestration task session (unit or session id plus reason). The target must be recorded in the task manifest and inside the caller's session subtree; anything else is refused. Never deletes sessions.",
      args: {
        task: tool.schema.string().describe("orchestration task slug"),
        unit: tool.schema.string().optional().describe("unit id"),
        session: tool.schema.string().optional().describe("session id (alternative to unit)"),
        reason: tool.schema.string().describe("why the session is stopped"),
      },
      execute: async (input, context) => {
        const args = ["interrupt", "--task", input.task as string, "--caller", context.sessionID]
        if (input.unit) args.push("--unit", input.unit as string)
        else if (input.session) args.push("--session", input.session as string)
        else throw new Error("pass unit or session")
        args.push("--reason", input.reason as string)
        return { output: await runScript(args) }
      },
    }),
  },
})

export default server
