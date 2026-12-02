// signal-tools: the m1ch3ll3 bridge's tools and system prompt, inside the opencode server agent.py starts.
// Every tool call and every system prompt is asked of the bridge over its unix socket ($M1_BRIDGE_SOCK), with
// the token only this opencode process was given ($M1_BRIDGE_TOKEN) and the session the call belongs to (from
// opencode, not from the model). The bridge refuses any session but the one whose turn is running, and runs the
// tools itself with their own checks: this plugin holds no logic and touches no file.
import { connect } from "node:net"
import { Plugin } from "@opencode/plugin"

interface ToolSpec {
  name: string
  description: string
  input: Record<string, unknown>
}

interface ToolCallContext {
  readonly sessionID: string
}

type Reply = { ok: boolean; error?: string; result?: string; text?: string }

const SOCK = process.env.M1_BRIDGE_SOCK ?? ""
const TOKEN = process.env.M1_BRIDGE_TOKEN ?? ""

function ask(request: Record<string, unknown>): Promise<Reply> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    const sock = connect(SOCK, () => sock.end(JSON.stringify({ ...request, token: TOKEN })))
    sock.on("data", (chunk: Buffer) => chunks.push(chunk))
    sock.on("error", reject)
    sock.on("end", () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")) as Reply)
      } catch {
        reject(new Error("the bridge sent no valid answer"))
      }
    })
  })
}

function specs(): ToolSpec[] {
  try {
    const list = JSON.parse(process.env.M1_TOOLS ?? "[]")
    return Array.isArray(list) ? list : []
  } catch {
    return []
  }
}

export default Plugin.define({
  id: "signal-tools",
  async setup(ctx) {
    if (!SOCK || !TOKEN) return // not started by agent.py: no tools, no prompt
    await ctx.tool.transform((editor) => {
      for (const spec of specs()) {
        editor.add({
          name: spec.name,
          description: spec.description,
          input: spec.input,
          options: { codemode: false },
          execute: async (input: unknown, context: ToolCallContext) => {
            const reply = await ask({ op: "tool", session: context.sessionID, name: spec.name, args: input ?? {} })
            if (!reply.ok) throw new Error(reply.error ?? "the bridge refused the call")
            return { content: String(reply.result ?? "") }
          },
        })
      }
    })
    await ctx.session.hook("context", async (event) => {
      const reply = await ask({ op: "context", session: String(event.sessionID) }).catch(() => null)
      if (reply?.ok && reply.text) event.system.push({ type: "text", text: reply.text })
    })
  },
})
