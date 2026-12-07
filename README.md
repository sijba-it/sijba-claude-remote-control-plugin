# sijba-claude-remote-control-plugin

sijba channel for **Claude Code Remote Control**: the plugin keeps a
`claude remote-control` server alive (in tmux `sijba-<project>`), mirrors
prompts and answers from paired phone/desktop sessions into the sijba thread
via `post`, and relays sijba chat messages into the active RC session.

## Security

Relayed sijba text is delivered into an **`auto`** permission session with
full shell access on `WORK_DIR`. Only use this channel with the same trust
model as other permission-relay plugins (`SIJBA_PERMISSION_RELAY` on the
channel plugin): anyone who can message the channel can steer the RC session.

The haiku relay helper is limited to **SendMessage** and **ToolSearch**
(`dontAsk`) so injected content in the relayed text cannot run local tools.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install websockets

export SIJBA_URL=https://<account>.sijba.eu
export SIJBA_TOKEN=...
export PROJECT_NAME=my-project
export WORK_DIR=/path/to/project
export REGISTRY_FILE=/path/to/registry.json
export CLAUDE_CMD=/path/to/claude   # optional

python main.py
```

## Name

The plugin is called **`claude-remote-control`** (catalog name, plugin id `claude-remote-control-<project>`,
channel `claude-remote-control:<project>`), in line with `claude-headless`. It used to be `remote-control`; the
controller still accepts that old catalog name. A project whose channel id `remote-control:<project>` is referenced
in routes or kept in history can keep the old prefix with `SIJBA_PLUGIN_NAME=remote-control` in the plugin's
environment.

## First start: the "Enable Remote Control?" question

On an account that has not enabled Remote Control yet, `claude remote-control` asks `Enable Remote Control? (y/n)`
once and waits for a key. The plugin watches the tmux window and answers exactly that question with `y` (nothing
else on screen is ever answered), so a fresh machine does not sit there without a session.

## Controller catalog

```json
"claude-remote-control": {
  "kind": "git",
  "url": "https://github.com/sijba-it/sijba-claude-remote-control-plugin.git",
  "env": { "CLAUDE_CMD": "/home/you/.local/bin/claude" }
}
```

In-channel commands: `/archive`, `/pause`, `/log [n]` (same exit codes as other
git plugins).

## Acknowledgement of a relayed message

A message sent from the app or web into the channel is relayed to the Claude session; the answer then appears in the
thread by itself. The plugin therefore does **not** add a "→ sent to ..." line there (it only closes the request
silently). On other transports (Telegram, ...), which get no mirror, and when several sessions are live (it names the
one that got the message), the acknowledgement stays. Failures ("Relay failed: ...") are always shown.

## Progress in the channel

The channel shows what Claude does, not only what it finally says: one short line per tool call
(`_[Bash: description]_`, `_[Read: file]_`, `_[Edit: file]_`, ...), the state of its task list
(`_[todo 1/3 ▶ current step]_`) and, for a stretch of pure thinking, a `_[thinking…]_` marker (the session
transcript holds no thinking text, only that Claude thought). These lines are posted together with the text in
transcript order: when Claude pauses for `BOT_FLUSH_IDLE_SEC` (15 s), at the end of the turn, and while it keeps
working at least every `BOT_MAX_BATCH_SEC` (30 s). Before, only the text blocks were mirrored, so a long stretch
of tool work showed nothing in sijba until the turn was over.

## Showing images

When the Remote Control session answers with a markdown image that has a local path
(`![caption](path/to/image.png)`) or a `sijba-attach` block, the plugin uploads that file to Core
(`POST /api/upload`) and posts the answer into the sijba channel with the picture attached; only an id
travels with the message, the app fetches the picture itself when it needs it. Markers inside code are
examples and are left alone.

Only png/jpg/gif/webp files inside `WORK_DIR` (symlinks resolved), up to 20 MB, at most 6 per message.
The first message relayed from sijba into a session carries a short footnote after the message telling that session how to
show an image (`SESSION_HINT`; "no reply needed", it used to be a line in front that Claude answered with "Noted."); prompts typed on the phone are posted unchanged.

