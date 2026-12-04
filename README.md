# Telepinko

A personal assistant based on [opencode](https://opencode.ai), bridged to Signal.

Give it a persona and a few facts about yourself, a model and whatever skills you want, and then talk to it
like a friend: text, photos, PDFs and voice messages. It answers, remembers what matters, messages you on a
schedule, and can send pictures, voice notes and stories back.

Nothing about the assistant is coded here. The brain is opencode — the model loop, its tools, its skills and
its memory; `agent.py` (standard library plus `httpx`) is the bridge that puts it on Signal: your account, your
owners, their files, and nothing else. One process runs one assistant, in a folder holding `config/` and
`state/`.

## What it does

- **Chat over Signal** with its owners only. Strangers are ignored and blocked, and every signal-cli call is
  checked against a table of allowed methods and recipients.
- **One process, one assistant**, in a folder of its own (`config/` and `state/`): several assistants are
  several processes, each with its own Signal account, persona (`SOUL.md`), session and files.
- **Several owners**, each with a private conversation; owners can pass each other messages through it.
- **Group chats** made only of owners: it speaks when it's mentioned, named or replied to.
- **Photos, PDFs and voice messages**: it looks at photos and PDFs and listens to voice with the transcribe
  skill, and can answer with images (`nanobanana`) and voice notes (`speak`).
- **Schedules**: jobs it sets when you ask ("remind me tomorrow at 9", "a briefing every weekday at 8"; the
  admin can also give other owners their own, like a daily puzzle per kid). They are opencode automations, so
  opencode keeps and times them and its UI shows them; a reply of `NOTHING` sends nothing.
- **Polls**: it sends Signal polls, sees owners' polls and votes as they come in, and votes when asked.
- **Its own history**: `history.jsonl` in each conversation keeps everything said, and the model reads it back
  with its own tools — `/reset` and compaction don't erase it.
- **Stories** to My Story or to an owners-only group, plus profile name and avatar kept in sync.
- **Signal formatting**: the model's markdown becomes Signal's bold, italic, strikethrough, monospace and
  spoiler styles.
- **Memory** is opencode's, through a memory plugin in the agent's opencode folder — this repo provides none.
- **Skills** are opencode's too, and none ship here: it expects `websearch`, `nanobanana`, `speak`, `textcard`
  and `transcribe`. Without the last two, voice messages in and out don't work.
- **Live persona**: the `*.md` files are read on every model call, so an edit applies at the next message;
  `config.toml` and the opencode config need a restart.

## Requirements

- Linux or macOS with Python 3.11+ and `httpx` (the skills' scripts also use `requests` and `Pillow`; `ffmpeg`
  is optional, for voice notes)
- [signal-cli](https://github.com/AsamK/signal-cli) and a registered Signal account for the agent
- [opencode](https://opencode.ai) (`opencode` on the PATH, or `[opencode] cli`)
- A `GEMINI_API_KEY` and/or `OPENROUTER_API_KEY` in the environment

```
python3 -m venv ~/.venv && ~/.venv/bin/pip install httpx requests pillow
```

## Set up an agent

An agent is a folder — its **root** — holding `config/` and `state/`. Pick where it lives (e.g. `~/telepinko/mine`).

1. Register a Signal account for the agent with signal-cli (`signal-cli -a +NUMBER register`, then `verify`).
2. Copy the template: `mkdir -p ~/telepinko/mine && cp -r example-agent/config ~/telepinko/mine/config`.
3. Edit `~/telepinko/mine/config/config.toml`:
   - set `[signal] account` to the agent's number
   - set `[owner]` to your number and/or ACI UUID (only this identity is accepted)
   - set the chat model in `opencode/opencode.json` (e.g. `google/gemini-3.8-flash`); that folder is a normal
     opencode config folder (or point `[opencode] config_dir` at `~/.config/opencode`)
4. Write the persona in `SOUL.md` and a few facts about yourself in `USER.md`. Every `*.md` in the folder goes
   into the system prompt. Optionally add `avatar.jpg`.
5. Put the skills and a memory plugin in `config/opencode/` (`skills/` and `plugins/`, usually symlinks to
   folders you keep elsewhere): this repo provides neither. Without `transcribe` and `speak`, voice messages in
   and out don't work; without a memory plugin it remembers nothing between conversations.
6. Check it: `~/.venv/bin/python agent.py -C ~/telepinko/mine check`.

API keys never go in `config/`: they come from the environment. An agent's `config/` and `state/` hold personal
data, so keep them out of any repository (`/config/` and `/state/` are gitignored here, in case you run one in
the checkout).

## Run

```
~/.venv/bin/python agent.py -C ~/telepinko/mine run [-v]       # the agent, in the foreground
~/.venv/bin/python agent.py -C ~/telepinko/mine send "text"    # notify the owner (no LLM)
~/.venv/bin/python agent.py -C ~/telepinko/mine prompt "q"     # a turn; reply on Signal and stdout
```

`-C` (or `--root`) names the agent's folder and defaults to the current directory. With several owners,
`--to <owner>` picks the conversation (`send --to alice "…"`, `prompt --to alice "…"`, or
`--to "group:Famiglia"` for a group). Nothing restarts a crashed process: run it under systemd (or a shell
loop) if you want that, and restart it yourself after editing `config.toml` or the opencode config.

Over Signal the owner can use `/reset`, `/compact` and `/help`. The agent's log, session and files are in its
`state/`.

## Tests

```
~/.venv/bin/python -m unittest -v
```

## More

`docs/ARCHITECTURE.md` explains how the bridge, opencode and signal-cli fit together. `AGENTS.md` is the full
reference: several owners, groups, stories, the opencode harness, memory, state files,
the skills and the security rules.

## License

GPL-3.0. See [LICENSE](LICENSE).
