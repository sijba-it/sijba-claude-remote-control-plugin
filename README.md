# sijba-claude-remote-control-plugin

sijba channel for **Claude Code Remote Control**: the plugin keeps **one interactive** `claude --remote-control <project>`
session alive in tmux `sijba-<project>`, mirrors everything that happens in it (prompts from the phone/desktop app or the
terminal, Claude's answers and tool progress) into the sijba thread via `post`, and **types** sijba chat messages into
that very session with tmux (`paste-buffer` + Enter). It is one session with several input paths, so approvals and
questions can be answered from the Claude app or from sijba, and there is no second helper session.

Output comes from the session transcript (`~/.claude/projects/<cwd>/<session-id>.jsonl`), not from the screen. A restart
resumes the last session (`--resume <id>`, remembered in `WORK_DIR/.sijba-remote-control.json`).

Do not type in the terminal/app and in sijba at the same moment: both land in the same input line.
If the session sits on a dialog (permission question, trust prompt), a relayed message is typed into that dialog.
Answer it in the Claude app (or `tmux attach -t sijba-<project>`).

## Migrating from the old server mode

Older versions ran `claude remote-control` (a server that spawns sessions). On start the plugin recognises that in
the tmux session `sijba-<project>`, kills the session and starts the interactive one in its place; sessions that were
spawned by the old server end with it. Existing phone pairings show the new session under the same name.

## Security

Relayed sijba text is typed into an **`auto`** permission session with full shell access on `WORK_DIR`. Only use this
channel with the same trust model as other permission-relay plugins (`SIJBA_PERMISSION_RELAY` on the channel plugin):
anyone who can message the channel can steer the session. The agent session is started without `SIJBA_TOKEN`/`SIJBA_URL`.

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

On an account that has not enabled Remote Control yet, `claude --remote-control` asks `Enable Remote Control? (y/n)`
once and waits for a key. The plugin watches the tmux window and answers exactly that question with `y` (nothing
else on screen is ever answered), so a fresh machine does not sit there without a session.

## Questions of the agent

When Claude asks a question (AskUserQuestion), the channel shows it with numbered options. Answer it there with the next
message: a number (`2`), with several questions `1a, 2b`, or free text. The plugin closes the dialog in the session
with Esc and types the answer as a normal prompt. The question comes from a hook (`PreToolUse`,
passed with `--settings` when the plugin starts the session), because the transcript often gets it only after the
answer; a session that was started without the hook only gets a hint that Claude is asking. Answering in the Claude app or the terminal works as before, the
answer then shows up in the channel.

## Remote Control is kept on

`--remote-control` only connects while Claude Code starts; if that fails (not logged in, no network) the session would
run on without it. The plugin therefore checks every few seconds whether the session is connected (`bridgeSessionId` in
`~/.claude/sessions/<pid>.json`). If it is not for 20 s, the plugin types `/remote-control` into the session, only while
it is idle and its input box is empty, and retries with growing pauses (1 to 15 min). After three failed attempts, or
if Claude is not logged in, it says so in the channel. `/sessions` shows the current state. Turning Remote Control off
by hand therefore does not last while the plugin runs.

## Controller catalog

```json
"claude-remote-control": {
  "kind": "git",
  "url": "https://github.com/sijba-it/sijba-claude-remote-control-plugin.git",
  "env": { "CLAUDE_CMD": "/home/you/.local/bin/claude" }
}
```

In-channel commands: `/archive`, `/pause`, `/log [n]`, `/sessions`, `/login` (same exit codes as other git plugins).

## Login

If Claude is not logged in (`claude auth status`), the next channel message or `/login` starts `claude auth login --claudeai`. The plugin sends the OAuth link into the channel; you sign in, then paste the code back as a message. After a successful login the tmux session is restarted so Remote Control picks up the new credentials. Only one login runs on the machine at a time.

## First start in a new folder: the trust question

Claude Code asks once per folder "Is this a project you created or one you trust?" and waits. The folder was registered
for this project by its owner, so the plugin answers it: only when the question names `WORK_DIR` itself (never another
path), with `y` in the old server form (`Trust /path? [y/N]`) and, in the interactive dialog where "No, exit" is
preselected, by moving to "Yes, I trust this folder" and confirming only once that option is selected.

## Acknowledgement of a relayed message

A message sent from the app or web into the channel is typed into the Claude session; the answer then appears in the
thread by itself. The plugin therefore does **not** add a "→ sent to ..." line there (it only closes the request
silently). On other transports (Telegram, ...), which get no mirror, and the acknowledgement stays. Failures ("Relay failed: ...") are always shown.

## Progress in the channel

The channel shows what Claude does while it works: `_[thinking…]_`, one short line per tool call
(`_[Bash: description]_`, `_[Read: file]_`, ...) and the task list (`_[todo 1/3 ▶ current step]_`). These lines are
**live only**: they are sent as `post` with `ephemeral: true` and a `parent_id`, which Core streams to the app like a
`reply_chunk` and never stores. Claude's text is posted as the normal stored message (when Claude pauses for
`BOT_FLUSH_IDLE_SEC` = 15 s, at the end of the turn, or at least every `BOT_MAX_BATCH_SEC` = 30 s) with the same
`parent_id`, which replaces the progress bubble. So the thread keeps the answers, not the working noise.

Needs a Core that knows `ephemeral` (otherwise the progress lines would be stored as ordinary messages): deploy Core first.

## Showing images

When the Remote Control session answers with a markdown image that has a local path
(`![caption](path/to/image.png)`) or a `sijba-attach` block, the plugin uploads that file to Core
(`POST /api/upload`) and posts the answer into the sijba channel with the picture attached; only an id
travels with the message, the app fetches the picture itself when it needs it. Markers inside code are
examples and are left alone.

Only png/jpg/gif/webp files inside `WORK_DIR` (symlinks resolved), up to 20 MB, at most 6 per message.
The first message relayed from sijba into a session carries a short footnote after the message telling that session how to
show an image (`SESSION_HINT`; "no reply needed", it used to be a line in front that Claude answered with "Noted."); prompts typed on the phone are posted unchanged.

