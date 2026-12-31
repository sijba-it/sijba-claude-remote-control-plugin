#!/usr/bin/env python3
"""Claude Remote Control plugin for sijba — keeps ONE interactive `claude --remote-control`
session alive in tmux, mirrors prompts and answers (phone, terminal, sijba) into the sijba
channel via `post`, and types sijba messages into that same session with tmux
(paste-buffer + Enter), so approvals and questions work from the Claude app and from sijba alike.

Plugin contract: sijba-agent-controller/README.md (env vars, /archive, /pause).
"""
from __future__ import annotations

import asyncio
import collections
import fcntl
import json
import os
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import websockets

EXIT_ARCHIVED = 90
EXIT_PAUSED = 91

# Renamed from "remote-control" (plugin id and channel prefix are derived from it). Projects whose channel id
# ("remote-control:<project>") is referenced in routes or kept in history can keep the old prefix by setting
# SIJBA_PLUGIN_NAME=remote-control in the plugin's environment.
PLUGIN_NAME = os.environ.get("SIJBA_PLUGIN_NAME") or "claude-remote-control"

SIJBA_URL = os.environ.get("SIJBA_URL", "")
SIJBA_TOKEN = os.environ.get("SIJBA_TOKEN", "")
PROJECT_NAME = os.environ.get("PROJECT_NAME", "")
WORK_DIR = Path(os.environ.get("WORK_DIR", ""))
REGISTRY_FILE = os.environ.get("REGISTRY_FILE", "")
CLAUDE_CMD = os.environ.get("CLAUDE_CMD", "claude")

BOT_FLUSH_IDLE_SEC = 15
# While Claude keeps working (tools, no pause) what it did so far is posted at least this often.
BOT_MAX_BATCH_SEC = 30
SERVER_WATCH_SEC = 30
SESSION_SCAN_SEC = 2
# Remote Control watchdog: how long a session may be without a connection before the plugin turns it on, the
# (doubling) pause between attempts, and after how many failed attempts the channel is told.
RC_GRACE_SEC = 20
RC_RETRY_SEC = 60
RC_RETRY_MAX_SEC = 900
RC_WARN_AFTER = 3
SESSION_WAIT_SEC = 45
MAX_CHARS_TO_UI = 8000
CONFIG_PATH = WORK_DIR / ".sijba-remote-control.json"

FALLBACK_SUBTYPES = ("model_fallback", "model_refusal_fallback", "model_consent_fallback")

if not SIJBA_URL or not SIJBA_TOKEN or not PROJECT_NAME or not WORK_DIR.is_dir() or not REGISTRY_FILE:
    print("ERROR: need SIJBA_URL, SIJBA_TOKEN, PROJECT_NAME, WORK_DIR (dir), REGISTRY_FILE", file=sys.stderr)
    sys.exit(1)

PLUGIN_ID = f"{PLUGIN_NAME}-{PROJECT_NAME}"
CHANNEL_ID = f"{PLUGIN_NAME}:{PROJECT_NAME}"
TMUX_SESSION = f"sijba-{PROJECT_NAME}"
SESSIONS_DIR = Path.home() / ".claude" / "sessions"
PROJECTS_DIR = Path.home() / ".claude" / "projects"

_LOG_BUFFER: collections.deque[str] = collections.deque(maxlen=200)
_AGENT_ENV_STRIP = ("SIJBA_TOKEN", "SIJBA_URL", "REGISTRY_FILE")


# Claude Code often writes a question into the transcript only after it was answered. So the session is started with a
# hook that stores the call of the question tool in this file the moment it is made.
QUESTION_FILE = Path.home() / ".claude" / f".sijba-question-{re.sub(r'[^A-Za-z0-9._-]', '_', PROJECT_NAME)}.json"
UNKNOWN_QUESTION_SEC = 6  # Claude waits for input, but nobody told us the question (session started without the hook)


def _hook_settings() -> str:
    tmp, dst = shlex.quote(f"{QUESTION_FILE}.tmp"), shlex.quote(str(QUESTION_FILE))
    hook = {"type": "command", "command": f"umask 077; cat > {tmp} && mv {tmp} {dst}"}
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [hook]}]}})


def _agent_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in _AGENT_ENV_STRIP}


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"{ts} [{PROJECT_NAME}] {msg}"
    _LOG_BUFFER.append(line)
    print(line, flush=True)


LOGIN_TIMEOUT_SEC = 900
LOGIN_LOCK_PATH = Path.home() / ".claude" / ".sijba-login.lock"
_LOGIN_URL_RE = re.compile(r"https://(?:claude\.ai|console\.anthropic\.com)/\S+")


def _strip_ansi(text: str) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    return re.sub(r"\x1b].*?(?:\x07|\x1b\\)", "", text)


def _extract_login_url(text: str) -> str | None:
    """OAuth URL from `claude auth login` — may wrap across lines in a narrow pane."""
    compact = re.sub(r"\n(?=\S)", "", _strip_ansi(text))
    m = _LOGIN_URL_RE.search(compact) or _LOGIN_URL_RE.search(_strip_ansi(text))
    return m.group(0).rstrip(").,]") if m else None


def claude_logged_in() -> bool:
    try:
        r = subprocess.run(
            [CLAUDE_CMD, "auth", "status"],
            capture_output=True, text=True, timeout=20, env=_agent_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    raw = (r.stdout or "").strip()
    try:
        return bool(json.loads(raw).get("loggedIn"))
    except (json.JSONDecodeError, AttributeError, TypeError):
        return "logged in" in raw.lower() and "not logged in" not in raw.lower()


class ClaudeLoginSession:
    """One `claude auth login` on a pty: print the URL, later paste the code."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.master_fd: int | None = None
        self.lock_fd: int | None = None
        self.url: str | None = None
        self.buf = ""

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
        self.proc = None
        self.master_fd = None
        self.url = None
        self.buf = ""
        if self.lock_fd is not None:
            try:
                fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
                os.close(self.lock_fd)
            except OSError:
                pass
            self.lock_fd = None

    def _read_some(self, timeout: float) -> str:
        if self.master_fd is None:
            return ""
        ready, _, _ = select.select([self.master_fd], [], [], timeout)
        if not ready:
            return ""
        try:
            chunk = os.read(self.master_fd, 4096)
        except OSError:
            return ""
        text = chunk.decode(errors="replace")
        self.buf += text
        return text

    def start(self) -> tuple[str, str | None]:
        """Returns (status, url_or_error). status: ready | busy | error."""
        if self.alive() and self.url:
            return "ready", self.url
        self.close()
        LOGIN_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(LOGIN_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return "busy", None
        self.lock_fd = fd
        master, slave = pty.openpty()
        try:
            self.proc = subprocess.Popen(
                [CLAUDE_CMD, "auth", "login", "--claudeai"],
                stdin=slave, stdout=slave, stderr=slave,
                env=_agent_env(), start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            os.close(master)
            os.close(slave)
            self.close()
            return "error", str(exc)
        os.close(slave)
        self.master_fd = master
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self._read_some(0.4)
            url = _extract_login_url(self.buf)
            if url:
                self.url = url
                _log("login: got OAuth URL")
                return "ready", url
            if self.proc.poll() is not None:
                break
        err = _strip_ansi(self.buf).strip() or "claude auth login printed no URL"
        self.close()
        return "error", err[:500]

    def submit_code(self, code: str) -> tuple[bool, str]:
        if not self.alive() or self.master_fd is None:
            return False, "login process is gone — send /login again"
        os.write(self.master_fd, (code.strip() + "\n").encode())
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            self._read_some(0.4)
            if self.proc is not None and self.proc.poll() is not None:
                break
        ok = claude_logged_in()
        detail = _strip_ansi(self.buf).strip()[-400:]
        self.close()
        return ok, detail


def _truncate(text: str, limit: int = MAX_CHARS_TO_UI) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated, {len(text) - limit} more chars]"


def _set_registry_status(name: str, status: str) -> None:
    path = Path(REGISTRY_FILE)
    with open(path, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            raw = f.read().strip()
            data = json.loads(raw) if raw else {"roots": [], "projects": {}}
            data.setdefault("projects", {}).setdefault(name, {})["status"] = status
            data["projects"][name]["status_changed_at"] = time.time()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
            os.replace(tmp, path)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _cwd_slug(cwd: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve()))


def _jsonl_path(session_id: str) -> Path:
    return PROJECTS_DIR / _cwd_slug(WORK_DIR) / f"{session_id}.jsonl"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _is_descendant(child: int, ancestor: int) -> bool:
    pid = child
    while pid > 1:
        if pid == ancestor:
            return True
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().split()[3])
        except (FileNotFoundError, ProcessLookupError, IndexError, ValueError):
            break
    return False


def _base_model(model_id: str) -> str:
    return re.sub(r"(\[.*\]|-\d{8})$", "", model_id.strip().lower())


def _first(event: dict, *keys: str) -> str:
    return next((str(event[k]) for k in keys if event.get(k)), "")


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True)


def _tmux_has_session() -> bool:
    return _tmux("has-session", "-t", TMUX_SESSION).returncode == 0


def _pane_pid() -> int | None:
    r = _tmux("list-panes", "-t", TMUX_SESSION, "-F", "#{pane_pid}")
    if r.returncode != 0:
        return None
    line = (r.stdout or "").strip().splitlines()
    if not line:
        return None
    try:
        return int(line[0])
    except ValueError:
        return None


# Claude Code asks this once when `claude remote-control` starts on an account that has not enabled it yet, and
# then waits for a key press - the server would sit there forever and no session would exist. Starting this
# server is what the plugin is for, so it answers exactly this question (and nothing else on screen).
_RC_CONSENT_RE = re.compile(r"Enable Remote Control\?\s*\(y/n\)", re.IGNORECASE)


def _pane_text() -> str:
    r = _tmux("capture-pane", "-p", "-t", TMUX_SESSION)
    return (r.stdout or "") if r.returncode == 0 else ""


def _confirm_remote_control_prompt() -> bool:
    """If the server is waiting on the 'Enable Remote Control? (y/n)' question, answer y. True if it did."""
    if not _RC_CONSENT_RE.search(_pane_text()):
        return False
    _tmux("send-keys", "-t", TMUX_SESSION, "y")
    time.sleep(1)
    if _RC_CONSENT_RE.search(_pane_text()):  # a line prompt that wants Enter as well
        _tmux("send-keys", "-t", TMUX_SESSION, "Enter")
    _log("answered the 'Enable Remote Control? (y/n)' question with y")
    return True


# Claude Code asks once per folder whether the user trusts it, and waits. The folder was registered for this project
# by its owner (agent-controller registry / install.sh), which is that decision, so the plugin answers it - but only
# for WORK_DIR itself, never for another path. Two forms:
#   `claude remote-control` (old server mode):  "Trust /path? [y/N]"                         -> y + Enter
#   interactive `claude --remote-control`:     "Accessing workspace: /path ... one you trust?"
#                                                "❯ No, exit" preselected, "Yes, I trust this folder" below
#                                                -> Down, check that Yes is selected, Enter
_TRUST_LINE_RE = re.compile(r"^\s*Trust (.+?)\? \[y/N\]", re.MULTILINE)
_TRUST_DIALOG_RE = re.compile(  # second wording: Claude Code 2.1.358
    r"(?:Accessing workspace:(?=.*?Quick safety check)|Trust this folder\?(?=.*?Files here can run code))"
    r"(.*?)(?:Quick safety check|Files here can run code)", re.IGNORECASE | re.DOTALL)
_TRUST_YES_RE = re.compile(r"Yes, I trust this folder")
_TRUST_YES_SELECTED_RE = re.compile(r"❯\s*Yes, I trust this folder")


def _is_work_dir(raw: str) -> bool:
    flat = re.sub(r"\s+", "", raw)  # tmux wraps long paths
    return flat in {str(WORK_DIR), str(WORK_DIR.resolve())}


def _confirm_trust_prompt() -> bool:
    """If Claude Code waits on the folder-trust question for WORK_DIR, answer yes. True if it did."""
    text = _pane_text()
    m = _TRUST_LINE_RE.search(text)
    if m:
        if not _is_work_dir(m.group(1)):
            _log(f"trust question for an unexpected folder {m.group(1)!r} - not answering")
            return False
        _tmux("send-keys", "-t", TMUX_SESSION, "y", "Enter")
        _log(f"answered the trust question for {WORK_DIR} with y")
        return True
    m = _TRUST_DIALOG_RE.search(text)
    if not m or not _TRUST_YES_RE.search(text):
        return False
    if not _is_work_dir(m.group(1)):
        _log(f"trust dialog for an unexpected folder {m.group(1).strip()!r} - not answering")
        return False
    for _ in range(3):  # move the selection onto "Yes" (default is "No, exit"), never press Enter elsewhere
        if _TRUST_YES_SELECTED_RE.search(text):
            _tmux("send-keys", "-t", TMUX_SESSION, "Enter")
            _log(f"accepted the trust dialog for {WORK_DIR}")
            return True
        _tmux("send-keys", "-t", TMUX_SESSION, "Down")
        time.sleep(0.5)
        text = _pane_text()
    _log("trust dialog: could not select 'Yes, I trust this folder' - leaving it")
    return False


# `--remote-control` only connects while Claude Code starts. If that fails (not logged in, no network) the session runs
# on without Remote Control and never tries again. Claude Code writes `bridgeSessionId` into its session file while
# the connection exists, so a missing one is noticed there and fixed by typing /remote-control into the session.
RC_COMMAND = "/remote-control"
_SGR_DIM_RE = re.compile(r"\x1b\[(?:\d+;)*2m.*?(?=\x1b\[|$)")  # placeholder / suggested prompt, not typed text


def _rc_connected(meta: dict) -> bool:
    return bool(meta.get("bridgeSessionId"))


def _prompt_input(pane: str) -> str | None:
    """Text in Claude Code's input box ("" = empty), from `capture-pane -e`. None if no input box is on screen
    (a dialog or menu is open, or the input has several lines)."""
    raw = pane.splitlines()
    plain = [_strip_ansi(ln).replace("\xa0", " ").strip() for ln in raw]
    for i in range(len(raw) - 2, 0, -1):
        if plain[i].startswith("❯") and plain[i - 1].startswith("──") and plain[i + 1].startswith("──"):
            typed = _strip_ansi(_SGR_DIM_RE.sub("", raw[i])).replace("\xa0", " ").strip()
            return typed.removeprefix("❯").strip()
    return None


def _read_prompt_input() -> str | None:
    if _tmux("display-message", "-p", "-t", TMUX_SESSION, "#{pane_in_mode}").stdout.strip() != "0":
        return None  # somebody is scrolling: keys would go to tmux's copy mode
    r = _tmux("capture-pane", "-e", "-p", "-t", TMUX_SESSION)
    return _prompt_input(r.stdout or "") if r.returncode == 0 else None


def _type_rc_command() -> bool:
    """Type /remote-control into the session, only into an empty input box. True if it was submitted."""
    if _read_prompt_input() != "":
        return False
    _tmux("send-keys", "-t", TMUX_SESSION, "-l", RC_COMMAND)
    time.sleep(0.7)
    if _read_prompt_input() != RC_COMMAND:  # somebody typed at the same moment: do not submit their text
        _log("remote control: input box changed while typing - not submitting")
        return False
    _tmux("send-keys", "-t", TMUX_SESSION, "Enter")
    return True


class RemoteControlWatchdog:
    """Notices a session without a Remote Control connection and turns it on."""

    def __init__(self, input_lock: asyncio.Lock, notify) -> None:
        self.input_lock = input_lock  # shared with the relay: both type into the same input box
        self.notify = notify          # async callable(text) -> bool, posts to the sijba channel
        self.session: tuple | None = None
        self._reset()

    def _reset(self) -> None:
        self.state = ""
        self.next_try = 0.0
        self.attempts = 0
        self.warned = False

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            _log(f"remote control: {state}")

    async def _warn(self, text: str) -> None:
        if not self.warned:
            self.warned = await self.notify(text)

    async def check(self, meta: dict) -> None:
        now = time.monotonic()
        session = (meta.get("pid"), meta["sessionId"])
        if session != self.session:
            self.session = session
            self._reset()
        if _rc_connected(meta):
            if self.warned:
                await self.notify(f"✅ Remote Control is on again for '{PROJECT_NAME}'.")
            if self.state != "connected":
                self._reset()
                self._set_state("connected")
            return
        if self.state in ("", "connected"):
            self._set_state("not connected")
            self.next_try = now + RC_GRACE_SEC  # it may still be starting or reconnecting by itself
            return
        if now < self.next_try:
            return
        if self.attempts >= RC_WARN_AFTER:
            await self._warn(f"⚠️ Remote Control is off for '{PROJECT_NAME}' and {self.attempts} attempts to turn it on "
                             f"failed. I keep trying; look at it with `tmux attach -t {TMUX_SESSION}`.")
        if meta.get("status") != "idle":
            self._set_state("not connected, waiting until the session is idle")
            return
        if not await asyncio.to_thread(claude_logged_in):
            self._set_state("not connected, Claude is not logged in")
            self.next_try = time.monotonic() + RC_RETRY_SEC
            await self._warn(f"⚠️ Remote Control is off for '{PROJECT_NAME}': Claude is not logged in. Send /login.")
            return
        async with self.input_lock:
            typed = await asyncio.to_thread(_type_rc_command)
        if not typed:
            self._set_state("not connected, waiting for an empty input box")
            return
        self.attempts += 1
        self.next_try = time.monotonic() + min(RC_RETRY_SEC * 2 ** (self.attempts - 1), RC_RETRY_MAX_SEC)
        self._set_state(f"turning it on (attempt {self.attempts})")


def _load_rc_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save_rc_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def _session_display(meta: dict) -> str:
    return str(meta.get("name") or meta["sessionId"][:8])


# ---------------------------------------------------------------------------
# Remote-control server (tmux + claude remote-control)
# ---------------------------------------------------------------------------

def _is_legacy_server(root_pid: int) -> bool:
    """True if the pane runs the old `claude remote-control` server (a subcommand, not the --remote-control flag)."""
    try:
        out = subprocess.run(["ps", "-e", "-o", "pid=,ppid=,args="], capture_output=True, text=True).stdout
    except OSError:
        return False
    rows = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows[int(parts[0])] = (int(parts[1]), parts[2])
    for pid, (_, args) in rows.items():
        if _is_descendant(pid, root_pid):
            argv = args.split()
            if len(argv) >= 2 and os.path.basename(argv[0]) == "claude" and argv[1] == "remote-control":
                return True
    return False


class RemoteControlServer:
    def __init__(self) -> None:
        self.root_pid: int | None = None
        self._wrap_proc: asyncio.subprocess.Process | None = None

    async def ensure(self) -> None:
        pid = _pane_pid() if _tmux_has_session() else None
        if pid and _pid_alive(pid):
            if await asyncio.to_thread(_is_legacy_server, pid):
                # left over from the old server mode: it holds no interactive session, replace it
                _log("tmux session runs the old `claude remote-control` server - replacing it with an interactive session")
                _tmux("kill-session", "-t", TMUX_SESSION)
                await asyncio.sleep(1)
            else:
                self.root_pid = pid
                return
        await self._spawn()

    async def _spawn(self) -> None:
        argv = [CLAUDE_CMD, "--remote-control", PROJECT_NAME, "--name", PROJECT_NAME, "--permission-mode", "auto",
                "--settings", _hook_settings()]
        inner = " ".join(shlex.quote(a) for a in argv)
        last = _load_rc_config().get("session_id")
        if last and _jsonl_path(str(last)).exists():
            # a restart (crash, reboot) continues the same conversation; a fresh one only if there is none
            resumed = " ".join(shlex.quote(a) for a in [*argv, "--resume", str(last)])
            inner = f"{resumed} || {inner}"
        inner = f"sh -c {shlex.quote(inner)}"
        tmux_cmd = (
            f"tmux new-session -A -s {shlex.quote(TMUX_SESSION)} "
            f"-c {shlex.quote(str(WORK_DIR))} {inner}"
        )
        env = _agent_env()  # the agent session itself must not see the sijba token
        env.setdefault("TERM", "xterm-256color")
        self._wrap_proc = await asyncio.create_subprocess_exec(
            "script", "-qc", tmux_cmd, "/dev/null",
            cwd=str(WORK_DIR), env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        for _ in range(40):
            await asyncio.sleep(0.25)
            pid = _pane_pid()
            if pid and _pid_alive(pid):
                self.root_pid = pid
                _log(f"remote-control server ready (tmux pane pid={pid})")
                return
        raise RuntimeError("remote-control server did not start in tmux")

    async def watch(self) -> None:
        ticks = 0
        while True:
            await asyncio.sleep(3)  # short: the consent question should not wait half a minute
            ticks += 1
            try:
                if _tmux_has_session():
                    await asyncio.to_thread(_confirm_trust_prompt)
                    await asyncio.to_thread(_confirm_remote_control_prompt)
                if ticks % max(1, SERVER_WATCH_SEC // 3):
                    continue
                pid = _pane_pid() if _tmux_has_session() else None
                if pid and _pid_alive(pid):
                    self.root_pid = pid
                    continue
                _log("remote-control server missing — respawning")
                await self.ensure()
            except Exception as exc:
                _log(f"server watch error: {exc}")


def _owned_sessions(root_pid: int | None) -> list[dict]:
    if not root_pid:
        return []
    out: list[dict] = []
    work = WORK_DIR.resolve()
    try:
        paths = list(SESSIONS_DIR.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            meta = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        pid = meta.get("pid")
        if not isinstance(pid, int) or not _pid_alive(pid):
            continue
        if not _is_descendant(pid, root_pid):
            continue
        try:
            if Path(meta.get("cwd", "")).resolve() != work:
                continue
        except OSError:
            continue
        if meta.get("kind") not in (None, "interactive"):
            continue
        out.append(meta)
    return out


async def _wait_for_live_session(server: RemoteControlServer, timeout: float = SESSION_WAIT_SEC) -> list[dict]:
    """After the RC server starts it pre-creates a session (--create-session-in-dir)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        owned = _owned_sessions(server.root_pid)
        if owned:
            return owned
        await asyncio.sleep(0.5)
    return []


# ---------------------------------------------------------------------------
# JSONL mirror → sijba post
# ---------------------------------------------------------------------------

def _user_text_from_event(d: dict) -> str | None:
    origin = d.get("origin") or {}
    if origin.get("kind") == "peer":
        return None
    if d.get("type") == "user":
        if origin.get("kind") != "human":
            return None
        content = (d.get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            text = "".join(parts).strip()
            return text or None
        return None
    if d.get("type") == "attachment":
        att = d.get("attachment") or {}
        if att.get("type") != "queued_command":
            return None
        if (att.get("origin") or {}).get("kind") != "human":
            return None
        prompt = att.get("prompt")
        return str(prompt).strip() if prompt else None
    return None


def _assistant_text_blocks(d: dict) -> list[str]:
    if d.get("type") != "assistant":
        return []
    content = (d.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    return [b.get("text", "") for b in content if b.get("type") == "text" and b.get("text")]


_QUIET_TOOLS = {"ToolSearch", "AskUserQuestion"}  # housekeeping, nothing the user needs to see


def _tool_note(name: str, inp: dict, todos: dict) -> str | None:
    """One short line for a tool call. (The transcript holds no thinking text, only that Claude thought.)"""
    if name in _QUIET_TOOLS:
        return None
    if name == "TodoWrite":
        items = inp.get("todos")
        if isinstance(items, list):
            todos.clear()
            for i, it in enumerate(x for x in items if isinstance(x, dict)):
                todos[i] = it
            total = len(todos)
            done = sum(1 for t in todos.values() if t.get("status") == "completed")
            active = [str(t.get("activeForm") or t.get("content") or "") for t in todos.values()
                      if t.get("status") == "in_progress"]
            if active:
                return f"todo {done}/{total} ▶ {' · '.join(active)[:140]}"
            return f"todo {done}/{total}" + (" ✓ all done" if total and done == total else "")
    detail = next((str(inp[k]) for k in ("description", "file_path", "path", "command", "pattern", "query", "url",
                                         "prompt", "subject") if inp.get(k)), "")
    detail = " ".join(detail.split())[:100]
    return f"{name}: {detail}" if detail else name


def _assistant_progress(d: dict, todos: dict) -> list[str]:
    """Progress lines of an assistant message: a line per tool call, one marker if Claude was thinking."""
    if d.get("type") != "assistant":
        return []
    content = (d.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    notes: list[str] = []
    thought = has_text = False
    for b in content:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_use":
            note = _tool_note(str(b.get("name") or "tool"), b.get("input") or {}, todos)
            if note:
                notes.append(note)
        elif b.get("type") == "thinking":
            thought = True
        elif b.get("type") == "text" and b.get("text"):
            has_text = True
    if thought and not notes and not has_text:
        notes.append("thinking…")  # the transcript holds no thinking text, only that Claude thought
    return notes

# ---- questions of the agent: shown as a normal chat message, answered by the user's next message ----

def _norm_questions(raw) -> list[dict]:
    """The questions of a question tool call as [{"q", "multi", "options": [[label, description], ...]}]."""
    out = []
    for q in raw if isinstance(raw, list) else []:
        if not isinstance(q, dict):
            continue
        text = str(q.get("prompt") or q.get("question") or "").strip()
        options = [[str(o.get("label") or o.get("id") or "").strip(), str(o.get("description") or "").strip()]
                   for o in q.get("options") or [] if isinstance(o, dict)]
        if text:
            out.append({"q": text, "multi": bool(q.get("allowMultiple") or q.get("multiSelect")), "options": options[:26]})
    return out


def _format_questions(questions: list[dict]) -> str:
    several = len(questions) > 1
    blocks = []
    for n, q in enumerate(questions, 1):
        lines = [f"❓ **{f'{n}. ' if several else ''}{q['q']}**" + (" (several possible)" if q["multi"] else "")]
        for i, (label, desc) in enumerate(q["options"]):
            key = f"**{n}{chr(97 + i)}**" if several else f"**{i + 1}**"
            lines.append(f"- {key} {label}" + (f" – {desc}" if desc and desc != label else ""))
        blocks.append("\n".join(lines))
    if any(q["options"] for q in questions):
        blocks.append("_Reply with " + ("e.g. `1a, 2b`" if several else "the number") + " or in your own words._")
    return "\n\n".join(blocks)


def _picked_options(questions: list[dict], text: str) -> list[str] | None:
    """The labels a short reply like "2" or "1a, 2bc" stands for, one entry per question; None if it is free text."""
    text = text.strip().lower().rstrip(".)")
    picks: dict[int, list[int]] = {}
    if len(questions) == 1:
        if not re.fullmatch(r"\d+(?:[\s,;+]+\d+)*", text):
            return None
        picks[0] = [int(n) - 1 for n in re.findall(r"\d+", text)]
    else:
        if not re.fullmatch(r"\d+\s?[a-z]+(?:[\s,;+]+\d+\s?[a-z]+)*", text):
            return None
        for n, letters in re.findall(r"(\d+)\s?([a-z]+)", text):
            picks.setdefault(int(n) - 1, []).extend(ord(c) - 97 for c in letters)
    out = ["(not answered)"] * len(questions)
    for n, chosen in picks.items():
        if not 0 <= n < len(questions) or (len(chosen) > 1 and not questions[n]["multi"]):
            return None
        options = questions[n]["options"]
        if any(not 0 <= c < len(options) for c in chosen):
            return None
        out[n] = ", ".join(options[c][0] for c in chosen)
    return out


def _answer_prompt(questions: list[dict], text: str) -> str:
    """What the agent gets to read when the user replied `text` to its questions."""
    picked = _picked_options(questions, text)
    if picked is None:
        asked = " / ".join(q["q"] for q in questions)
        return f"{text}\n\n(This is my reply to the question you asked me: {asked} - do not ask it again.)"
    lines = "\n".join(f"- {q['q']} → {a}" for q, a in zip(questions, picked))
    return (f"You asked me with your question tool, here are my answers:\n{lines}\n\n"
            "The questions are settled, do not ask them again. Continue with what comes after them and do not repeat "
            "finished steps.")


def _waits_for_answer(meta: dict) -> bool:
    return meta.get("status") == "waiting" and meta.get("waitingFor") == "input needed"


def _asked_questions(d: dict) -> tuple[str, list[dict]] | None:
    """(tool_use id, questions) if this transcript line is Claude asking the user something (AskUserQuestion)."""
    content = (d.get("message") or {}).get("content")
    if d.get("type") == "assistant" and isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                questions = _norm_questions((b.get("input") or {}).get("questions"))
                if questions:
                    return str(b.get("id")), questions
    return None


def _has_result_for(d: dict, tool_use_id: str) -> bool:
    content = (d.get("message") or {}).get("content")
    return d.get("type") == "user" and isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") == tool_use_id for b in content)


def _hooked_question(session_id: str) -> tuple[str, list[dict]] | None:
    """The last question the hook stored, if it belongs to this session."""
    try:
        d = json.loads(QUESTION_FILE.read_text())
        questions = _norm_questions((d.get("tool_input") or {}).get("questions"))
        if d.get("session_id") == session_id and d.get("tool_use_id") and questions:
            return str(d["tool_use_id"]), questions
    except (OSError, ValueError, AttributeError):
        pass
    return None


class SessionMirror:
    """Tails one session's jsonl from the current EOF — no history replay."""

    def __init__(self, client: "PluginClient", meta: dict, multi: bool) -> None:
        self.client = client
        self.meta = meta
        self.session_id = meta["sessionId"]
        self.display_name = str(meta.get("name") or self.session_id[:8])
        self.multi = multi
        self.path = _jsonl_path(self.session_id)
        self.offset = self.path.stat().st_size if self.path.exists() else 0
        self.pending: list[str] = []          # text blocks waiting to be posted as a stored message
        self.bubble = ""                       # id of the live progress bubble the next final post replaces
        self.bubble_lines: list[str] = []
        self.last_text_at = 0.0       # last time anything (text or progress) was added to `pending`
        self.first_pending_at = 0.0   # when the oldest not yet posted piece arrived
        self.todos: dict = {}
        self.turn_model: str | None = None
        self.last_served: str | None = None
        self.warnings: list[str] = []
        self.question: tuple[str, list[dict]] | None = self._open_question()  # Claude waits for this answer
        self.asked_ids = {self.question[0]} if self.question else set()  # questions already posted
        hooked = _hooked_question(self.session_id)
        if hooked:
            self.asked_ids.add(hooked[0])
        self.waiting_since = 0.0
        self.waiting_told = False

    def _open_question(self) -> tuple[str, list[dict]] | None:
        """A question that was already open when the plugin started (it was posted back then)."""
        found = _hooked_question(self.session_id)
        if self.offset:
            with open(self.path, "rb") as f:
                f.seek(max(0, self.offset - 1_000_000))
                for raw in f.read().splitlines():
                    if b"AskUserQuestion" not in raw and not (found and found[0].encode() in raw):
                        continue
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    if found and _has_result_for(d, found[0]):
                        found = None
                    found = _asked_questions(d) or found
        return found

    def _fmt(self, text: str) -> str:
        if self.multi:
            return f"[{self.display_name}] {text}"
        return text

    async def _post_user(self, text: str, queued: bool) -> None:
        # A bubble stays on screen until a stored message with its id replaces it, so it is never just forgotten.
        # A queued prompt does not end the turn: its answer still replaces the bubble. Any other prompt that finds a
        # bubble comes after a turn that ended without an answer.
        await self._flush_bot("" if queued or not self.bubble or self.pending else "_(stopped)_")
        if _was_relayed(text):
            return
        await self.client.post("user", self._fmt(f"📱 {text}"), source="phone")

    async def _progress(self, note: str) -> None:
        """A live line ("thinking…", a tool call): shown while Claude works, never stored, replaced by the next
        stored message of this turn."""
        if self.bubble_lines and self.bubble_lines[-1] == note:  # no repeated markers
            return
        if not self.bubble:
            self.bubble = f"rc-{self.session_id[:8]}-{int(time.time() * 1000)}"
        text = f"_[{note}]_"
        await self.client.post("bot", ("\n" if self.bubble_lines else "") + text, source="claude",
                               ephemeral=True, parent_id=self.bubble)
        self.bubble_lines.append(note)

    async def _flush_bot(self, extra: str = "") -> None:
        if not self.pending and not extra and not self.warnings:
            return
        body = "".join(self.pending).strip()
        self.pending.clear()
        if self.warnings:
            body = ("\n\n".join([*self.warnings, body]) if body else "\n\n".join(self.warnings))
            self.warnings.clear()
        if extra:
            body = f"{body}\n\n{extra}".strip() if body else extra
        if not body:
            return
        parent = self.bubble or None  # the stored message replaces the live progress bubble
        self.bubble, self.bubble_lines = "", []
        await self.client.post("bot", self._fmt(_truncate(body)), source="claude", parent_id=parent)

    async def _note_model(self, model: str) -> None:
        if self.turn_model and model and _base_model(model) != _base_model(self.turn_model):
            self.warnings.append(f"⚠️ model changed: {self.turn_model} → {model}")
        self.turn_model = model

    async def _handle_line(self, d: dict) -> None:
        if self.question and _has_result_for(d, self.question[0]):
            self.question = None
            result = d.get("toolUseResult")
            answers = result.get("answers") if isinstance(result, dict) else None
            if isinstance(answers, dict) and answers:  # answered in the Claude app or the terminal
                await self.client.post("user", self._fmt("📱 " + "\n".join(f"{q} → {a}" for q, a in answers.items())),
                                       source="phone")
            return
        user = _user_text_from_event(d)
        if user:
            await self._post_user(user, queued=d.get("type") == "attachment")
            self.turn_model = None
            return

        if d.get("type") == "system":
            subtype = d.get("subtype")
            if subtype in FALLBACK_SUBTYPES:
                to = _first(d, "fallback_model", "fallbackModel", "to_model", "toModel")
                frm = _first(d, "original_model", "originalModel", "from_model", "fromModel")
                self.warnings.append(f"⚠️ model fallback: {frm or '?'} → {to or '?'}")
            return

        texts = _assistant_text_blocks(d)
        progress = _assistant_progress(d, self.todos)
        if texts or progress:
            model = (d.get("message") or {}).get("model") or ""
            if model:
                await self._note_model(model)
                self.last_served = model
            if texts and not self.pending:
                self.first_pending_at = time.monotonic()
            # what Claude said is stored; what it does is shown live and replaced by the next stored message
            self.pending.extend(texts)
            for n in progress:
                await self._progress(n)
            if texts:
                self.last_text_at = time.monotonic()

        asked = _asked_questions(d)
        if asked:
            await self._ask(asked)
            return

        msg = d.get("message") or {}
        if d.get("type") == "assistant" and msg.get("stop_reason") == "end_turn":
            note = ""
            if self.turn_model and self.last_served and _base_model(self.turn_model) != _base_model(self.last_served):
                note = f"⚠️ answered by {self.last_served} (started as {self.turn_model})"
            # "thinking" and the answer are separate lines, both marked end_turn: without text yet the bubble stays
            await self._flush_bot(note)

    async def _ask(self, asked: tuple[str, list[dict]]) -> None:
        if asked[0] in self.asked_ids:
            return
        self.asked_ids.add(asked[0])
        self.question = asked
        await self._flush_bot(_format_questions(asked[1]))

    async def _check_waiting(self) -> None:
        """Claude waits for an answer: post the question (hook), or at least say that there is one."""
        hooked = _hooked_question(self.session_id)
        if hooked:
            await self._ask(hooked)
        if not _waits_for_answer(self.meta):
            self.waiting_since, self.waiting_told = 0.0, False
        elif not self.waiting_since:
            self.waiting_since = time.monotonic()
        elif (not self.question and not self.waiting_told
              and time.monotonic() - self.waiting_since >= UNKNOWN_QUESTION_SEC):
            self.waiting_told = True
            await self._flush_bot("❓ Claude asks something in the session, its text is not available here. Look at it in "
                                  "the Claude app, or reply here in your own words.")

    async def poll(self) -> None:
        await self._check_waiting()
        if not self.path.exists():
            return
        size = self.path.stat().st_size
        if size < self.offset:
            self.offset = 0
        if size == self.offset:
            if self._flush_due():
                await self._flush_bot()
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            chunk = f.read(size - self.offset)
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        for raw in chunk[:end].splitlines():
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await self._handle_line(d)
        if self._flush_due():
            await self._flush_bot()

    def _flush_due(self) -> bool:
        """Post when Claude paused for a while, or when what it did has been collecting for too long."""
        if not self.pending:
            return False
        now = time.monotonic()
        return now - self.last_text_at >= BOT_FLUSH_IDLE_SEC or now - self.first_pending_at >= BOT_MAX_BATCH_SEC


# ---------------------------------------------------------------------------
# Relay sijba → the RC session (typed into its tmux pane)
# ---------------------------------------------------------------------------

def _norm(text: str) -> str:
    return " ".join(text.split())


# What we typed into the session ourselves: the transcript shows it as a human prompt, but the user's message is
# already in the sijba thread, so the mirror must not post it a second time.
_RELAYED: collections.deque[tuple[float, str]] = collections.deque(maxlen=50)


_PASTED_TAG_RE = re.compile(r"</?pasted_content\b[^>]*>")  # Claude Code wraps a pasted text of several lines in it


def _was_relayed(text: str) -> bool:
    now = time.time()
    text = _PASTED_TAG_RE.sub("", text)
    want = _norm(text)
    for ts, sent in list(_RELAYED):
        if now - ts < 6 * 3600 and sent == want:
            _RELAYED.remove((ts, sent))
            return True
    return False


def _close_question_dialog() -> bool:
    """Esc on Claude's question dialog; True once the normal, empty input box is back. The answer is then typed as a
    normal prompt, which does not depend on how the dialog looks."""
    _tmux("send-keys", "-t", TMUX_SESSION, "Escape")
    for _ in range(15):
        time.sleep(0.3)
        if _read_prompt_input() == "":
            return True
    return False


async def relay_to_session(text: str) -> tuple[bool, str]:
    """Type `text` into the Remote Control session's tmux pane, exactly as if the user had typed it (paste as one
    block, then Enter). While the session is busy Claude Code queues the prompt."""
    if not _tmux_has_session():
        return False, f"tmux session {TMUX_SESSION!r} is gone"
    buf = f"sijba-{PROJECT_NAME}"
    r = await asyncio.to_thread(
        lambda: subprocess.run(["tmux", "load-buffer", "-b", buf, "-"], input=text, capture_output=True, text=True))
    if r.returncode != 0:
        return False, (r.stderr or "tmux load-buffer failed").strip()
    r = await asyncio.to_thread(_tmux, "paste-buffer", "-p", "-d", "-b", buf, "-t", TMUX_SESSION)
    if r.returncode != 0:
        return False, (r.stderr or "tmux paste-buffer failed").strip()
    await asyncio.sleep(0.4)  # let the pasted block land before Enter
    r = await asyncio.to_thread(_tmux, "send-keys", "-t", TMUX_SESSION, "Enter")
    if r.returncode != 0:
        return False, (r.stderr or "tmux send-keys failed").strip()
    _RELAYED.append((time.time(), _norm(text)))
    return True, "ok"


# ---------------------------------------------------------------------------
# sijba plugin WebSocket client
# ---------------------------------------------------------------------------

def _strip_trigger(text: str) -> str:
    for trigger in (f"@{CHANNEL_ID}", f"@{PROJECT_NAME}", CHANNEL_ID, PROJECT_NAME):
        if text.lower().startswith(trigger.lower()):
            return text[len(trigger):].strip()
    return text.strip()


def _http_base() -> str:
    return SIJBA_URL.replace("wss://", "https://").replace("ws://", "http://")


def _download_attachment(url: str, token: str, dest: Path) -> None:
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "User-Agent": "sijba-claude-remote-control/1.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        dest.write_bytes(resp.read())


async def _fetch_attachments(attachments: list, work_dir: Path) -> list[str]:
    if not attachments:
        return []
    dest_dir = work_dir / "sijba-uploads"
    dest_dir.mkdir(exist_ok=True)
    fetched = []
    for att in attachments:
        filename = Path(att.get("filename") or "file").name
        dest = dest_dir / filename
        url = f"{_http_base()}/api/upload/{att['id']}"
        try:
            await asyncio.to_thread(_download_attachment, url, SIJBA_TOKEN, dest)
            fetched.append(f"sijba-uploads/{filename}")
        except (urllib.error.URLError, OSError, KeyError) as exc:
            _log(f"attachment download failed ({filename}): {exc}")
    return fetched


def _project_description() -> str:
    """The channel hint: what this project is about. sijba's router tells
    channels apart by it, so it has to be specific to the project — generic
    plugin text would read the same on every channel. The controller's
    per-project description (PROJECT_DESCRIPTION, `describe` command) wins,
    else the first paragraph of the project's README.md, else just the
    project name. Not CLAUDE.md / AGENTS.md: those are instructions to the
    agent (personas, internal URLs), not a description of the project."""
    desc = os.environ.get("PROJECT_DESCRIPTION", "").strip()
    if desc:
        return desc
    for name in ("README.md",):
        try:
            text = (WORK_DIR / name).read_text(errors="replace")
        except OSError:
            continue
        para: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "![", "[![", "<", "---", "```", "|", ">")):
                if para:
                    break
                continue
            para.append(line)
        if para:
            text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", " ".join(para))   # [text](url) -> text
            text = re.sub(r"[*_`]", "", text).strip()
            if text:
                return text[:300] + ("…" if len(text) > 300 else "")
    return f"Project {PROJECT_NAME}"


# ---- images the agent wants to show: it marks them, we upload them and attach them to the reply ----
#
# Two explicit markers (nothing is guessed from the file system):
#   ```sijba-attach            one image path per line
#   path/to/image.png
#   ```
#   ![caption](path/to/image.png)        markdown image with a local path
# Markers inside code (a fenced block or `inline code`) are examples and are left alone. The files are
# uploaded to Core (/api/upload); only an id travels with the reply, the app fetches the picture itself.

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}  # no svg: the app cannot show it inline
MAX_IMAGES_PER_REPLY = 6
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # Core refuses uploads over 25 MB
_ATTACH_BLOCK_RE = re.compile(r"```sijba-attach[ \t]*\n(.*?)\n?```[ \t]*\n?", re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CODE_RE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)
# A footnote after the user's message, not a line in front of it: in front, Claude answered it ("Noted. ...").
SESSION_HINT = (
    "\n\n(Note from sijba, no reply needed: to show the user an image, use a markdown image with a path inside "
    "the project folder, e.g. ![caption](path/to/image.png). Do not paste image data.)"
)


def _resolve_image(raw: str, work_dir: Path) -> Path | None:
    """The file `raw` names, if it is an image inside work_dir (symlinks resolved) and small enough."""
    raw = raw.strip().strip("'\"")
    if not raw or "://" in raw:
        return None
    root = work_dir.resolve()
    cand = Path(os.path.expanduser(raw))
    try:
        real = (cand if cand.is_absolute() else root / cand).resolve()
        if (real.suffix.lower() in IMAGE_EXTS and real.is_file() and root in real.parents
                and 0 < real.stat().st_size <= MAX_IMAGE_BYTES):
            return real
    except (OSError, ValueError):
        pass
    return None


def _extract_images(text: str, work_dir: Path) -> tuple[str, list[Path]]:
    """(text without the sijba-attach blocks and the attached markdown images, the images to upload)."""
    raw: list[str] = []
    for m in _ATTACH_BLOCK_RE.finditer(text or ""):
        raw += [ln for ln in m.group(1).splitlines() if ln.strip()]
    text = _ATTACH_BLOCK_RE.sub("", text or "")
    seen: dict[Path, None] = {}
    for r in raw:
        p = _resolve_image(r, work_dir)
        if p:
            seen.setdefault(p)

    def _md(m: re.Match) -> str:  # a markdown image that became an attachment leaves the text
        p = _resolve_image(m.group(1), work_dir)
        if p:
            seen.setdefault(p)
            return ""
        return m.group(0)

    parts = _CODE_RE.split(text)  # odd entries are the code segments
    text = "".join(part if i % 2 else _MD_IMAGE_RE.sub(_md, part) for i, part in enumerate(parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, list(seen)[:MAX_IMAGES_PER_REPLY]


def _upload_image(path: Path) -> dict:
    """POST the file to Core's /api/upload (multipart, stdlib only). Returns Core's JSON."""
    import mimetypes
    import uuid
    boundary = uuid.uuid4().hex
    name = re.sub(r'["\r\n]', "_", path.name)
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{_http_base()}/api/upload", data=body, method="POST",
        headers={"Authorization": f"Bearer {SIJBA_TOKEN}", "User-Agent": "sijba-claude-remote-control/1.0",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


async def _upload_images(paths: list[Path]) -> list[dict]:
    attachments = []
    for path in paths:
        try:
            res = await asyncio.to_thread(_upload_image, path)
            attachments.append({"id": res["id"]})
            _log(f"image attached: {path.name} ({res.get('size')} bytes)")
        except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
            _log(f"image upload failed ({path.name}): {exc}")
    return attachments


class PluginClient:
    def __init__(self) -> None:
        self.ws = None
        self.shutdown_event = asyncio.Event()
        self.exit_code = 0
        self._reconnect_backoff = 5
        self._msg_queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._inflight: dict[str, asyncio.Event] = {}
        self._completed_replies: dict[str, str] = {}
        self.server = RemoteControlServer()
        self.mirrors: dict[str, SessionMirror] = {}
        self._hinted_sessions: set[str] = set()  # sessions already told how to show an image
        self._login = ClaudeLoginSession()
        self._waiting_login_code: asyncio.Future | None = None
        self._input_lock = asyncio.Lock()
        self.rc_watchdog = RemoteControlWatchdog(self._input_lock, self._notify)

    async def _notify(self, text: str) -> bool:
        if not self.ws:
            return False
        await self.post("bot", text)
        return True

    async def _rc_watch_loop(self) -> None:
        while not self.shutdown_event.is_set():
            await asyncio.sleep(3)
            try:
                owned = _owned_sessions(self.server.root_pid)
                if owned:
                    await self.rc_watchdog.check(owned[0])
            except Exception as exc:
                _log(f"remote control watchdog: {exc}")

    async def post(self, role: str, text: str, source: str = "plugin", *, parent_id: str | None = None,
                   ephemeral: bool = False) -> None:
        if not self.ws:
            return
        images: list[dict] = []
        if role == "bot":  # what the session answered: pictures it marked go along as attachments
            text, image_paths = _extract_images(text, WORK_DIR)
            images = await _upload_images(image_paths)
            if not text and not images:
                return
        try:
            await self.ws.send(json.dumps({
                "type": "post", "channel": CHANNEL_ID, "role": role,
                "text": text, "source": source,
                **({"parent_id": parent_id} if parent_id else {}),
                **({"ephemeral": True} if ephemeral else {}),
                **({"attachments": images} if images else {}),
            }))
        except Exception as exc:
            _log(f"post failed: {exc}")

    async def connect(self) -> None:
        ws_url = SIJBA_URL.replace("https://", "wss://").replace("http://", "ws://")
        ws_url = f"{ws_url}/api/plugin/ws"
        _log(f"Connecting as {PLUGIN_ID}")
        self.ws = await websockets.connect(
            ws_url, ping_interval=30, ping_timeout=60, close_timeout=5,
            additional_headers={"Authorization": f"Bearer {SIJBA_TOKEN}"},
        )
        await self.ws.send(json.dumps({
            "type": "register",
            "plugin_id": PLUGIN_ID,
            "capabilities": ["conversation", "relay"],
            "channels": {
                CHANNEL_ID: {
                    "label": f"Remote Control: {PROJECT_NAME}",
                    "hint": _project_description(),
                    "triggers": [PROJECT_NAME, CHANNEL_ID],
                    "capabilities": ["relay", "phone"],
                    "metadata": {"plugin": PLUGIN_NAME, "project": PROJECT_NAME, "working_dir": str(WORK_DIR),
                                 "note": "relays into an auto-approve session — trusted senders only"},
                },
            },
        }))
        self._reconnect_backoff = 5
        self._worker_task = asyncio.create_task(self._message_worker())
        try:
            await self.message_loop()
        finally:
            if self._worker_task is not None:
                self._worker_task.cancel()
                try:
                    await self._worker_task
                except asyncio.CancelledError:
                    pass
                self._worker_task = None

    async def _message_worker(self) -> None:
        while True:
            msg = await self._msg_queue.get()
            try:
                await self.handle_message(msg)
            except Exception as exc:
                _log(f"handle_message error: {exc}")
            finally:
                self._msg_queue.task_done()

    async def message_loop(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "registered":
                    _log(f"registered: {msg.get('plugin_id')}")
                elif mtype == "channel_registered":
                    _log(f"channel {msg.get('channel_id')} ok={msg.get('ok')}")
                elif mtype == "message":
                    payload = msg.get("payload") or {}
                    text = _strip_trigger(payload.get("text", ""))
                    fut = self._waiting_login_code
                    if fut is not None and text.strip() and not text.lstrip().startswith("/"):
                        self._waiting_login_code = None
                        if not fut.done():
                            fut.set_result((text.strip(), payload.get("envelope_id"), msg.get("channel")))
                        continue
                    await self._msg_queue.put(msg)
                elif mtype == "ping":
                    await self.ws.send(json.dumps({"type": "pong"}))
                elif mtype == "error":
                    _log(f"server error: {msg.get('message')}")
        except websockets.ConnectionClosed:
            _log("connection closed")

    async def _reply(self, channel_id: str, envelope_id: str, text: str) -> None:
        await self.ws.send(json.dumps({
            "type": "reply", "channel": channel_id, "envelope_id": envelope_id,
            "text": text, "continue": True,
        }))

    async def _handle_local_command(self, channel_id: str, envelope_id: str, text: str) -> bool:
        cmd, _, rest = text[1:].partition(" ")
        cmd = cmd.lower().strip()
        if cmd == "log":
            n = min(int(rest.strip()), len(_LOG_BUFFER)) if rest.strip().isdigit() else 10
            reply = "\n".join(list(_LOG_BUFFER)[-n:]) or "(no logs yet)"
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return True
        if cmd == "login":
            await self.login_flow(channel_id, envelope_id)
            return True
        if cmd == "sessions":
            await self.server.ensure()
            owned = _owned_sessions(self.server.root_pid)
            if not owned:
                reply = f"No live Remote Control session for '{PROJECT_NAME}' yet (tmux {TMUX_SESSION!r})."
            else:
                reply = "Live session:\n" + "\n".join(f"- {_session_display(s)} ({s.get('status', '?')}, "
                                                       f"remote control {'on' if _rc_connected(s) else 'OFF'})" for s in owned)
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return True

        if cmd in ("archive", "pause"):
            status = "archived" if cmd == "archive" else "paused"
            code = EXIT_ARCHIVED if cmd == "archive" else EXIT_PAUSED
            _set_registry_status(PROJECT_NAME, status)
            reply = f"{PROJECT_NAME} {status}. Stopping."
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            self.exit_code = code
            self.shutdown_event.set()
            await self.ws.close()
            return True
        if cmd:
            reply = (
                "Commands: /archive, /pause, /log [n], /sessions, /login."
            )
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return True
        return False

    async def login_flow(self, channel_id: str, envelope_id: str, quiet_ok: bool = False) -> bool:
        """Show the Claude OAuth link, wait for the code, restart the session."""
        if await asyncio.to_thread(claude_logged_in) and not self._login.alive():
            reply = "✅ Claude is already logged in."
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return True
        if self._waiting_login_code is not None:
            reply = "🔑 Login already in progress — send the code from the link."
            if self._login.url:
                reply += f"\n{self._login.url}"
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return False
        status, info = await asyncio.to_thread(self._login.start)
        if status == "busy":
            reply = ("🔑 Another Claude channel is already showing a login link. "
                     "Finish that login, then send your message again.")
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return False
        if status != "ready" or not info:
            reply = f"❌ Could not start Claude login: {info or 'unknown error'}"
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return False
        prompt = (
            "🔑 Claude needs to log in.\n"
            f"1. Open the link and sign in with your Claude account:\n{info}\n"
            "2. Send the code shown afterwards here as a message."
        )
        await self._reply(channel_id, envelope_id, prompt)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._waiting_login_code = fut
        try:
            code, code_env, code_ch = await asyncio.wait_for(fut, timeout=LOGIN_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            self._waiting_login_code = None
            self._login.close()
            reply = "⏱ Login cancelled (no code)."
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return False
        self._waiting_login_code = None
        if code_env:
            self._completed_replies[str(code_env)] = ""
            await self._reply(code_ch or channel_id, str(code_env), "")
        ok, detail = await asyncio.to_thread(self._login.submit_code, code)
        if not ok:
            reply = "❌ Login failed. Send /login for a new link."
            if detail:
                reply += f"\n```\n{detail}\n```"
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return False
        _log("login: logged in, restarting remote-control session")
        if _tmux_has_session():
            _tmux("kill-session", "-t", TMUX_SESSION)
            await asyncio.sleep(1)
        try:
            await self.server.ensure()
        except Exception as exc:
            _log(f"login: session restart failed: {exc}")
        if not quiet_ok:
            reply = "✅ Claude is logged in."
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
        return True

    async def handle_message(self, msg: dict) -> None:
        channel_id = msg["channel"]
        payload = msg["payload"]
        envelope_id = payload["envelope_id"]
        if envelope_id in self._completed_replies:
            await self._reply(channel_id, envelope_id, self._completed_replies[envelope_id])
            return
        if envelope_id in self._inflight:
            await self._inflight[envelope_id].wait()
            if envelope_id in self._completed_replies:
                await self._reply(channel_id, envelope_id, self._completed_replies[envelope_id])
            return
        done = asyncio.Event()
        self._inflight[envelope_id] = done
        try:
            await self._handle_inner(channel_id, envelope_id, payload)
        finally:
            done.set()
            self._inflight.pop(envelope_id, None)

    async def _handle_inner(self, channel_id: str, envelope_id: str, payload: dict) -> None:
        text = _strip_trigger(payload.get("text", ""))
        attachments = payload.get("attachments") or []
        if text.lstrip().startswith("/"):
            if await self._handle_local_command(channel_id, envelope_id, text.lstrip()):
                return
        if not text.strip() and not attachments:
            self._completed_replies[envelope_id] = ""
            await self._reply(channel_id, envelope_id, "")
            return

        if not await asyncio.to_thread(claude_logged_in):
            if not await self.login_flow(channel_id, envelope_id, quiet_ok=True):
                return

        fetched = await _fetch_attachments(attachments, WORK_DIR)
        parts = []
        if fetched:
            parts.append(f"[Anhänge: {', '.join(fetched)}]")
        if text.strip():
            parts.append(text.strip())
        relay_text = "\n\n".join(parts)
        if not relay_text:
            self._completed_replies[envelope_id] = ""
            await self._reply(channel_id, envelope_id, "")
            return

        await self.server.ensure()
        owned = _owned_sessions(self.server.root_pid) or await _wait_for_live_session(self.server)
        if not owned:
            reply = (
                f"No live Remote Control session for '{PROJECT_NAME}' yet. "
                f"The interactive session runs in tmux {TMUX_SESSION!r}; check it with `tmux attach -t {TMUX_SESSION}`."
            )
            self._completed_replies[envelope_id] = reply
            await self._reply(channel_id, envelope_id, reply)
            return

        target = owned[0]
        name = _session_display(target)
        async with self._input_lock:
            mirror = self.mirrors.get(target["sessionId"])
            question = mirror.question if mirror else None
            waiting = any(s["sessionId"] == target["sessionId"] and _waits_for_answer(s)
                          for s in _owned_sessions(self.server.root_pid))
            ok, detail = True, ""
            if waiting:  # typing into the open dialog would pick one of its options
                ok = await asyncio.to_thread(_close_question_dialog)
                detail = f"Claude's question dialog did not close, look at it with `tmux attach -t {TMUX_SESSION}`"
                if question:
                    relay_text = _answer_prompt(question[1], relay_text)
            if ok:
                ok, detail = await relay_to_session(self._with_hint(name, relay_text))
        if ok:
            self._hinted_sessions.add(name)
            # In the app/web the answer shows up in this thread by itself (the mirror posts it), and the user's own
            # message is already there, so "sent to ..." is only noise: acknowledge silently (an empty reply just
            # closes the request). Other transports (Telegram, ...) get no mirror and keep the acknowledgement.
            quiet = payload.get("source") in ("web", "app")
            reply = "" if quiet else f"→ sent to {name}"
        else:
            reply = f"Relay failed: {detail}"
        self._completed_replies[envelope_id] = reply
        await self._reply(channel_id, envelope_id, reply)

    def _with_hint(self, session_name: str, text: str) -> str:
        """The first message relayed into a session also tells it how to show an image."""
        return text if session_name in self._hinted_sessions else text + SESSION_HINT

    async def _sync_mirrors(self) -> None:
        owned = _owned_sessions(self.server.root_pid)
        multi = len(owned) > 1
        live = {s["sessionId"] for s in owned}
        if owned:
            newest = max(owned, key=lambda m: float(m.get("updatedAt") or 0))["sessionId"]
            cfg = _load_rc_config()
            if cfg.get("session_id") != newest:
                cfg["session_id"] = newest
                _save_rc_config(cfg)
        for sid in list(self.mirrors):
            if sid not in live:
                del self.mirrors[sid]
        for meta in owned:
            sid = meta["sessionId"]
            if sid not in self.mirrors:
                self.mirrors[sid] = SessionMirror(self, meta, multi)
            else:
                self.mirrors[sid].multi = multi
                self.mirrors[sid].meta = meta
                self.mirrors[sid].display_name = str(meta.get("name") or sid[:8])
        for m in self.mirrors.values():
            await m.poll()

    async def _mirror_loop(self) -> None:
        while not self.shutdown_event.is_set():
            try:
                await self._sync_mirrors()
            except Exception as exc:
                _log(f"mirror loop: {exc}")
            await asyncio.sleep(SESSION_SCAN_SEC)

    async def run_forever(self) -> None:
        loop = asyncio.get_event_loop()

        def _shutdown() -> None:
            self.shutdown_event.set()
            if self.ws:
                asyncio.ensure_future(self.ws.close())

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _shutdown)
            except NotImplementedError:
                pass

        await self.server.ensure()
        asyncio.create_task(self.server.watch())
        asyncio.create_task(self._mirror_loop())
        asyncio.create_task(self._rc_watch_loop())

        while not self.shutdown_event.is_set():
            try:
                await self.connect()
            except Exception as exc:
                _log(f"connect failed: {exc}")
            if self.shutdown_event.is_set():
                break
            await asyncio.sleep(self._reconnect_backoff)
            self._reconnect_backoff = min(self._reconnect_backoff * 2, 300)
        _log("shutdown complete")


async def main() -> int:
    client = PluginClient()
    await client.run_forever()
    return client.exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
