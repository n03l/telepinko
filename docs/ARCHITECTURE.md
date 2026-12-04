# Architecture

How the pieces fit together. `AGENTS.md` is the reference for configuration, commands and behaviour; this file
explains the moving parts and why they are split the way they are.

## The picture

![One agent's pieces: Signal app, Signal servers, then signal-cli, the agent.py bridge and opencode serve inside
the sandbox, and Gemini or OpenRouter outside it](architecture.svg)

The phone and the model are outside; everything between them runs in one sandbox per agent. Solid edges are the
way in, dashed the way back: opencode hands the answer — and its plugin's tool calls — to the bridge, the bridge
asks signal-cli to send, and signal-cli replies to the phone. The diagram is `architecture.svg`, plain SVG
with inline styles: edit it directly (open it in a browser to see it at full size).

The diagram shows one agent, and that is what one process is: `agent.py -C ROOT` runs the agent whose `config/`
and `state/` are in `ROOT`. Several assistants are several processes with separate folders, Signal accounts and
locks; nothing is shared between them but the code (and whatever skills their opencode folders link to).

## Processes

| Process | Started by | Role |
|---|---|---|
| `agent.py -C ROOT run` | you, or your service manager | The bridge for one agent: `ROOT` is its folder (`config/`, `state/`). Holds `state/agent.lock` for its whole life. |
| `signal-cli … jsonRpc` | the bridge | The agent's Signal account. Restarted if it dies. |
| `opencode serve --stdio --port N` | the bridge | The model loop, on a loopback port (`[opencode].port`, or any free one) it announces on its first stdout line. Restarted at the next turn if it dies; it stops when the bridge closes its stdin. |
| skill scripts | opencode's shell, when the model uses a skill | Skills from the agent's opencode folder (image generation, speech, transcription, web search, text cards); none ship with this repo. They write into the conversation's `files/`. |

Nothing reloads on its own: a change to `config.toml`, `opencode.json` or `agent.py` needs a restart, which is
the service manager's job (systemd, a shell loop, or you). What *is* live is the prompt: the plugin's `context`
hook asks the bridge on every model call and `Agent.system_prompt()` re-reads `config/*.md` each time, so an edited
persona or owner note applies at the next message. Skills, scheduled jobs and the avatar are read by opencode and the
watchers as they go.

The bridge and opencode get SIGTERM when their parent dies (`PR_SET_PDEATHSIG`), so a killed bridge doesn't leave
opencode running.

## Who does what

**The bridge (`agent.py`)** owns everything that touches Signal or the owner's data:
- receiving Signal messages: owner check, stranger blocking, group trust, attachments (sniffed by content,
  saved to `files/`), reactions, quotes, polls and votes, and story replies;
- building the system prompt: persona `*.md`, `owners/<id>.md` and the runtime rules;
- running the Signal-side tools (`send_file`, `post_story`, `react`, polls, schedules, …) with all checks
  (paths stay in the conversation's `files/`, recipients are owners, limits);
- sending replies: markdown to Signal text styles, chunking, typing indicator, quoting;
- scheduled jobs as opencode automations (`set_schedule` & co. wrap opencode's API; a due job runs
  `agent.py job`, which queues a `[scheduled]` turn like a CLI request), CLI requests, avatar and profile name.

**opencode** owns the conversation with the model:
- one session per conversation, stored in its own database under `state/opencode/`;
- the model loop: prompt → model → tool calls → model … → answer;
- its own tools and skills, configured by the agent's opencode folder (`config/opencode/`), exactly as the
  TUI would use them; permission prompts are approved once by the bridge (nobody on Signal can answer them);
- provider formats (images and PDFs as `file:` URLs, tool schemas, OpenRouter vs Gemini);
- compaction when the context grows (and on `/compact`), retries, cost and token accounting per step;
- storing and timing scheduled jobs (automations), each attached to the session that set it.

**The plugin (`opencode/plugin/signal-tools/`)** is the glue and holds no logic:
- at start it registers the bridge's tools (names, descriptions and JSON schemas come from `Toolbox.SPECS` via
  the `M1_TOOLS` environment variable);
- a tool call becomes `{op: "tool", session, name, args}` on `bridge.sock`; the result goes back to the model;
- before every model call its `context` hook asks `{op: "context", session}` and adds the answer to the system
  prompt, so persona, skills and tool changes apply immediately.

## A turn, step by step

1. signal-cli delivers a message; the bridge checks the sender and saves attachments (voice messages are
   listed with a note: the model listens with the transcribe skill).
2. The item goes on the agent's queue. The main loop takes items one at a time; quick text messages from the
   same owner join the current turn.
3. `Agent.turn` builds the message text: `[time]`, tags (`[scheduled: …]`, `[cli]`, quotes), notes and backlog
   (reactions, group chatter since the agent last spoke), file paths.
4. `Opencode.turn`:
   - finds the conversation's session (`session.json`), creating it in the conversation's folder if missing or
     lost, and denies the bridge tools this conversation can't use;
   - marks the conversation as the running turn on the bridge socket;
   - `POST /api/session/{id}/prompt` with the text and photos/PDFs as `file:` URLs, then `…/wait` until the
     model is done (approving permission prompts meanwhile);
   - reads the assistant messages after the prompt: their text is the answer, their cost and tokens are logged
     in verbose mode.
5. During step 4 the model calls tools: opencode's own run in opencode; the bridge's go opencode → plugin →
   `bridge.sock` → `Toolbox.call` → result back.
6. If new messages arrived in the meantime, the answer is not sent; they are prompted as a follow-up and the
   model answers everything.
7. The bridge sends the answer to Signal (or nothing for `NOTHING`), and records message refs.

If the model rejects an attached file, the bridge removes that message from opencode's history (`revert`), tells
the owner, and runs the turn again with a note instead of the file.

## Conversations and state

A conversation is the admin's private chat, another owner's private chat, or a trusted group. Each has a
directory: `state/`, `state/owners/<id>/` or `state/groups/<hash>/`, holding:
- `session.json`: the opencode session id, plus bridge-only data (pending notes, the backlog, the last 100
  message refs used for reactions, quotes and polls);
- `history.jsonl`: what was said in this conversation (`ts`, `who`, `text`), one JSON object per line, appended
  by the bridge each turn — a voice message as the transcript the model heard, read from the turn's own tool
  output. It is in the model's working directory, so the model reads it back with its own shell/read/grep;
  `/reset` and compaction don't touch it;
- nothing about memory: it is opencode's, through a memory plugin in the agent's opencode folder (not provided
  here), whose store is per agent and so shared by all of that agent's conversations;
- `files/`: attachments and skill output (deleted after `keep_days`);

The conversation history itself lives only in opencode (`state/opencode/`). `/reset` forgets the session
id, so the next message starts a new session; files stay.

## Trust boundaries

The model, message content, tool output and fetched content can all be hostile. opencode itself is trusted like
the TUI: it has a shell and the user's files and API keys, so **the sandbox around it is what contains it**. The bridge guards what only it can: Signal and the owners' data.

- **opencode's password is full control.** It is random per start, lives in the bridge's memory and opencode's
  environment, and is logged with the URL at startup in `state/agent.log` (0700 dir, the owner reads it to attach
  a client); never in a skill or the plugin. The server listens on `127.0.0.1` only: opencode
  has no stdio transport, so `--stdio --port 0` means "pick a free port and announce it on the first stdout line"
  (`[opencode].port` fixes it, for a published port),
  and the bridge holds the child's stdin (EOF stops it, as does the bridge dying).
- **opencode is configured by the agent's folder only:** its own `HOME` under `state/opencode/`, its config
  from `config/opencode/` (or `[opencode] config_dir`) plus what the bridge adds, and no project or
  Claude Code discovery (the conversation folders sit inside this repo).
- **The bridge socket trusts nothing it receives.** It needs a random token only opencode has, maps the session
  id to at most one conversation (the running turn, else the session's own, else the admin's, so a tool call can
  never act in another owner's conversation), checks the op against a
  fixed table and the tool against the conversation's allowed tools, and type-checks arguments.
- **Signal is closed by default.** Every signal-cli call goes through `Signal._check` and `SIGNAL_METHODS`:
  only listed methods and parameters, recipients that are owners, groups made only of owners. Without the
  sandbox, opencode's shell could still reach signal-cli's data directly.
- **Only files under the conversation's `files/` can be sent** (`send_file`, `post_story`).
- **Config is the owner's.** In the sandbox the project is read-only, so the model can't change `config/` or
  its skills; the bridge only lets it set its own jobs, which are bounded, and denies it opencode's own
  automation tools (they reach every conversation's jobs).

The tests pin the tool table, both socket op tables and `SIGNAL_METHODS`, so widening any of them is a
deliberate change.

## Code map (`agent.py`)

| Part | What |
|---|---|
| `load_config`, `load_owners` | `config.toml`, validated and normalised |
| `Signal`, `Channel`, `GroupGuard` | signal-cli process and its checked JSON-RPC calls; who a message may go to; group trust |
| `owner_message`, `group_message`, `poll_event`, `save_attachments`, `sniff` | turning Signal envelopes into queue items |
| `Agent`, `Session` | one conversation: system prompt, message building, follow-ups |
| `Toolbox` | the model's tools (`TABLE`, `SPECS`) and their checks |
| `Opencode`, `opencode_config`, `session_rules` | the opencode server, its HTTP API and permission prompts |
| `Bridge` | the plugin's socket: `tool` and `context` |
| `job_command`, `parse_job_command`, `op_job` | scheduled jobs: opencode automations that run `agent.py job` |
| `control_server`, `unix_server`, `client` | `agent.sock` for `send` / `prompt` / `job` |
| `run`, `handle`, `_handle` | wiring and the main loop |
| `check`, `Paths` | validate one agent; where its `config/` and `state/` are |
