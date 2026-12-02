# Spike findings: opencode serve as the harness (opencode v2.4.3, 2026-12-03)

Run: `~/.venv/bin/python opencode/spike.py [provider/model]` (needs `GEMINI_API_KEY`; default
`google/gemini-3.5-flash-lite`). It uses a throwaway HOME/work dir under `$TMPDIR` and synthetic data only.

## Results
| Check | Result |
|---|---|
| Auth | `OPENCODE_SERVER_PASSWORD` turns on HTTP Basic (`opencode:<password>`). Without it: 401. |
| Isolation from the user's opencode setup | Run with its own `HOME`, `OPENCODE_CONFIG_CONTENT`, `OPENCODE_DISABLE_PROJECT_CONFIG=1`, `OPENCODE_DISABLE_CLAUDE_CODE=1`, `OPENCODE_DISABLE_AUTOUPDATE=1`. `GET /api/config` then lists no other source. |
| Persona | `agents.assistant.system` **replaces** opencode's coding prompt. The first turn was 269 input tokens; `agent.py once` uses 1358 for "hi". |
| (a) Per-conversation text | A plugin `ctx.session.hook("context")` that pushes into `event.system` is **re-read every turn**: changing the memory file changed the next answer (Alice → Carol). This is where memory, `owners/<id>.md` and runtime rules go. There is also `PUT /api/experimental/session/{id}/instructions/entries/{key}` (not tested). |
| (b) Plugin tool identity | `send_file` got the correct `context.sessionID` for each of the two sessions. |
| (c) Lockdown | With `permissions: [{action:"*",resource:"*",effect:"deny"}, {action:"send_file",…allow}]`, denied tools are **not offered** to the model at all (shell/read/web requests: "I only have send_file"). `policies` with `provider.use` deny-all + allow `google` drops opencode's free models. |
| (d) Event stream | Not needed: `POST /api/session/{id}/prompt`, then `POST /api/experimental/session/{id}/wait`, then `GET /api/session/{id}/message?order=desc`. The bridge never depends on the volatile `/api/event`. |
| (e) Image | An inline data URL in `files: [{uri, name, source:{type:"inline"}}]` reached the model ("Red!"). PDF not tested. |
| (f) Latency/cost | 0.4–1.2 s per turn, 2 steps for a tool call. Each assistant message carries `cost` (USD) and `tokens` (`input/output/reasoning/cache.read/write`), so the bridge's `cost …` log line can be kept. |

## Useful API pieces (from `/openapi.json`)
- `POST /api/session` takes `agent`, `model`, `location.directory` and a per-session `permissions` ruleset.
- `prompt` has `delivery: "steer" | "queue"`, which could replace the bridge's own "quick messages join one
  turn" logic.
- `POST /api/session/{id}/compact`; config `compaction: {auto, keep.tokens, buffer}`.
- `POST /api/session/{id}/interrupt` (for `/reset` during a turn).
- Plugin API: `Plugin.define`, `ctx.tool.transform(editor
  => editor.add({name, description, input, execute}))`, `ctx.session.hook("context")`.

## Risks found
- **The server's password is root on the box.** `/api/pty`, `/api/shell`, `/api/fs/*`, `/api/credential` and
  `experimental/fs/write` are all reachable with it. Only the bridge may hold it. It must never reach tools
  or plugins' child processes, and the server must stay on 127.0.0.1 inside the sandbox.
- Plugins run inside the opencode process with its full rights (and its env, including API keys). So the
  `signal-tools` plugin must only forward to the bridge socket, and the bridge re-checks everything.
- `GET /api/agent` and `GET /api/plugin` returned empty lists, although both worked. They are probably
  scoped by location; this doesn't matter for the bridge.
- Not checked: whether opencode makes extra hidden calls (session titles) that cost money, and the prompt
  cache (prompts are too short to hit it here).
- The API is v2 and partly `experimental` (`wait`, instruction entries): pin the opencode version and keep
  this spike as a smoke test after upgrades.

## Verdict
The open questions are answered in favour of the migration. Next step: make the `Agent`/`LLM`/`Session`
part of `agent.py` an opencode client (one server per bot, `HOME=state/opencode`, one session per
conversation in `session.json`). The bridge tools go in `signal-tools`, calling `agent.sock` with
`sessionID`.
