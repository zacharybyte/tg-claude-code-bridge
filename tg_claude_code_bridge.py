#!/usr/bin/env python3
"""
Telegram <-> Claude Code CLI bridge.

- Long-polls Telegram getUpdates
- Filters by config.json's `allowed_user_ids`
- Per-chat serialized: one `claude -p` process at a time per chat
- Sends reply back to Telegram, chunked to Telegram's 4096-char limit
- Zero runtime dependencies (stdlib only)

Config file search order (first hit wins):
  1. $TG_CLAUDE_CODE_CONFIG
  2. <script_dir>/config.json
"""

from __future__ import annotations

import json
import os
import queue
import signal
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

SCRIPT_DIR = Path(__file__).resolve().parent

TG_API = "https://api.telegram.org/bot{token}/{method}"
TG_MSG_LIMIT = 4000  # leave headroom under 4096
LONG_POLL_SECS = 25
CLAUDE_TIMEOUT = 600  # 10 minutes per message

# Telegram reaction lifecycle emojis.
# NOTE: Bot reactions only accept TG's whitelist (see ReactionTypeEmoji
# in the Bot API docs). ✅/❌/🟢/🔴 are NOT in the whitelist — use 👌/👎.
REACTION_WORKING = "⚡"
REACTION_DONE = "👌"
REACTION_FAILED = "👎"


# ───────────────────────────── config ─────────────────────────────


def _config_path() -> Path:
    envp = os.environ.get("TG_CLAUDE_CODE_CONFIG")
    if envp:
        return Path(envp).expanduser()
    return SCRIPT_DIR / "config.json"


def load_config() -> dict[str, Any]:
    path = _config_path()
    if not path.exists():
        raise SystemExit(
            f"missing config: {path}\n"
            f"copy config.example.json to config.json and fill it in, "
            f"or set TG_CLAUDE_CODE_CONFIG=/path/to/config.json"
        )
    try:
        cfg = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise SystemExit(f"invalid JSON in {path}: {e}")

    if not cfg.get("bot_token"):
        raise SystemExit(f"{path}: bot_token is required")
    if not cfg.get("allowed_user_ids"):
        raise SystemExit(f"{path}: allowed_user_ids must be a non-empty list")

    cfg.setdefault("telegram_proxy", "http://127.0.0.1:7897")
    cfg.setdefault("claude_binary", "claude")
    cfg.setdefault(
        "state_file",
        str(SCRIPT_DIR / "state.json"),
    )
    cfg.setdefault("log_file", str(SCRIPT_DIR / "logs" / "bridge.log"))
    cfg["state_file"] = str(Path(cfg["state_file"]).expanduser())
    cfg["log_file"] = str(Path(cfg["log_file"]).expanduser())
    return cfg


CFG: dict[str, Any] = {}  # populated in main(); module-level for log() access


# ───────────────────────────── http plumbing ─────────────────────────────

# Telegram is unreachable without the local HTTP proxy (Clash on 7897).
# Using the proxy means traffic is TLS-MITMed by its self-signed CA, so
# stdlib ssl refuses to verify. The bot token is already visible to the
# proxy, so skipping verify here adds no new exposure.
_SSL_CTX = ssl._create_unverified_context()
_thread_local = threading.local()


def _opener() -> urlrequest.OpenerDirector:
    op = getattr(_thread_local, "opener", None)
    if op is None:
        proxy = CFG["telegram_proxy"]
        op = urlrequest.build_opener(
            urlrequest.ProxyHandler({"http": proxy, "https": proxy}),
            urlrequest.HTTPSHandler(context=_SSL_CTX),
        )
        _thread_local.opener = op
    return op


def tg_call(
    token: str,
    method: str,
    params: dict[str, Any],
    timeout: int = 30,
    retries: int = 2,
) -> dict[str, Any]:
    """Call a Telegram Bot API method. On transient network errors retries
    up to `retries` times with short backoff. Telegram application errors
    (4xx returned as ok=false) propagate immediately — retrying them is
    pointless and hides real bugs like 409 Conflict."""
    url = TG_API.format(token=token, method=method)
    data = urlparse.urlencode(params).encode()
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        req = urlrequest.Request(url, data=data)
        try:
            with _opener().open(req, timeout=timeout) as resp:
                body = resp.read().decode()
        except urlerror.HTTPError as e:
            try:
                body = e.read().decode()
            except Exception:
                raise
            raise urlerror.HTTPError(
                e.url, e.code, f"{e.reason}: {body[:300]}", e.headers, None
            ) from e
        except (urlerror.URLError, TimeoutError, ConnectionError) as e:
            last_exc = e
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
        obj = json.loads(body)
        if not obj.get("ok"):
            raise RuntimeError(f"Telegram API error: {obj}")
        return obj["result"]
    raise last_exc if last_exc else RuntimeError("tg_call exhausted retries")


# ───────────────────────────── logging ─────────────────────────────


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}\n"
    log_file = CFG.get("log_file") if CFG else None
    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a") as f:
                f.write(line)
        except Exception:
            pass
    sys.stderr.write(line)
    sys.stderr.flush()


# ───────────────────────────── state ─────────────────────────────


def load_state() -> dict[str, Any]:
    path = Path(CFG["state_file"])
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {"offset": 0}


def save_state(state: dict[str, Any]) -> None:
    path = Path(CFG["state_file"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))


# ───────────────────────────── telegram helpers ─────────────────────────────


def set_reaction(token: str, chat_id: int, message_id: int, emoji: str | None) -> None:
    """Set (or clear when emoji is None) a reaction. Reaction failures are
    swallowed — main flow must not break if TG hiccups, but we log them."""
    try:
        tg_call(
            token,
            "setMessageReaction",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": json.dumps(
                    [{"type": "emoji", "emoji": emoji}] if emoji else []
                ),
            },
        )
    except Exception as e:
        log(f"setMessageReaction({emoji!r}) failed: {e}")


def send_message(token: str, chat_id: int, text: str, reply_to: int | None = None) -> None:
    if not text:
        text = "(空回复)"
    chunks = [text[i : i + TG_MSG_LIMIT] for i in range(0, len(text), TG_MSG_LIMIT)]
    for i, chunk in enumerate(chunks):
        params: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
        if i == 0 and reply_to is not None:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = "true"
        try:
            tg_call(token, "sendMessage", params)
        except Exception as e:
            log(f"sendMessage failed: {e}")


# ───────────────────────────── claude runner ─────────────────────────────


def run_claude(user_text: str, session_id: str | None) -> tuple[str, str | None, bool]:
    """Run `claude -p` and return (reply_text, new_session_id, ok)."""
    # --dangerously-skip-permissions: because this bridge is headless — the
    # real Claude Code process runs in the background with no UI to prompt
    # for permission dialogs, so any tool call that would normally ask
    # would just hang forever. We trust the TG sender (allowlist is
    # enforced earlier) and let Claude run unattended.
    cmd = [
        CFG["claude_binary"],
        "-p",
        "--output-format", "json",
        "--dangerously-skip-permissions",
    ]
    if session_id:
        cmd += ["--resume", session_id]

    log(f"run_claude: session={session_id} text_len={len(user_text)}")

    try:
        proc = subprocess.run(
            cmd,
            input=user_text,
            capture_output=True,
            text=True,
            timeout=CLAUDE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return ("[超时] claude 执行超过 10 分钟,已中断。", session_id, False)
    except FileNotFoundError:
        return (f"[错误] 找不到 {CFG['claude_binary']} 命令。", session_id, False)

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""

    if proc.returncode != 0:
        log(f"claude exited {proc.returncode}: stderr={stderr[:500]}")
        return (f"[claude 退出码 {proc.returncode}]\n{stderr[:1500]}", session_id, False)

    try:
        obj = json.loads(stdout)
    except json.JSONDecodeError:
        return (stdout.strip() or "(空输出)", session_id, True)

    reply = obj.get("result") or obj.get("text") or stdout
    new_sid = obj.get("session_id") or session_id
    ok = not obj.get("is_error", False)
    return (reply, new_sid, ok)


# ───────────────────────────── workers ─────────────────────────────


class ChatWorker(threading.Thread):
    """One worker per chat_id — serializes claude calls for that chat."""

    def __init__(
        self,
        token: str,
        chat_id: int,
        initial_session_id: str | None = None,
        on_session_change: "Callable[[int, str | None], None] | None" = None,
    ):
        super().__init__(daemon=True, name=f"chat-{chat_id}")
        self.token = token
        self.chat_id = chat_id
        self.q: queue.Queue[tuple[str, int] | None] = queue.Queue()
        self.session_id: str | None = initial_session_id
        # Callback fired whenever session_id changes (including reset → None),
        # so the bridge can persist it across restarts.
        self._on_session_change = on_session_change

    def _set_session(self, sid: str | None) -> None:
        if sid == self.session_id:
            return
        self.session_id = sid
        if self._on_session_change is not None:
            try:
                self._on_session_change(self.chat_id, sid)
            except Exception as e:
                log(f"session-change callback failed for chat {self.chat_id}: {e}")

    @staticmethod
    def _is_resume_failure(reply: str) -> bool:
        """Heuristic: did claude refuse --resume because the sid is gone?

        We don't get a structured error from `claude -p`; the binary just
        returns non-zero with a message on stderr (which we relay into reply).
        Match a few known phrasings conservatively to avoid masking real
        failures by silently retrying.
        """
        if not reply:
            return False
        low = reply.lower()
        return any(
            kw in low
            for kw in (
                "no conversation found",
                "session not found",
                "could not find session",
                "unknown session",
                "no such session",
            )
        )

    def run(self) -> None:
        # Outer guard: even if queue.get itself raises, or BaseException
        # sneaks out (KeyboardInterrupt / SystemExit / MemoryError), we log
        # and restart rather than silently let the worker die. A dead worker
        # = that chat_id becomes a black hole until whole bridge restarts.
        while True:
            try:
                self._loop()
                return  # clean shutdown via sentinel
            except BaseException as e:
                import traceback
                log(f"worker {self.chat_id} CRASHED at top level: {e}\n{traceback.format_exc()}")
                time.sleep(2)  # avoid tightloop on deterministic crashes

    def _loop(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                return
            text, msg_id = item
            try:
                self._handle(text, msg_id)
            except Exception as e:
                log(f"worker {self.chat_id} error: {e}")
                try:
                    send_message(self.token, self.chat_id, f"[内部错误] {e}", reply_to=msg_id)
                except Exception:
                    pass

    def _handle(self, text: str, msg_id: int) -> None:
        t = text.strip()
        if t in ("/reset", "/new"):
            self._set_session(None)
            send_message(self.token, self.chat_id, "会话已重置,下一条消息开始新上下文。", reply_to=msg_id)
            return
        if t in ("/status", "/ping"):
            sid = self.session_id or "(未开始)"
            send_message(self.token, self.chat_id, f"bridge alive\nsession: {sid}", reply_to=msg_id)
            return

        # Three-state reaction: ⚡ received → 👌 done / 👎 failed
        set_reaction(self.token, self.chat_id, msg_id, REACTION_WORKING)

        reply, new_sid, ok = run_claude(text, self.session_id)
        # If --resume failed because the persisted session_id no longer exists
        # on the local claude side (e.g. ~/.claude/projects/ pruned, or claude
        # upgraded across an incompatible schema), retry once with a fresh
        # session so the user doesn't get stuck on a permanently-broken sid.
        if not ok and self.session_id is not None and self._is_resume_failure(reply):
            log(f"resume failed for {self.session_id}, retrying with fresh session")
            self._set_session(None)
            reply, new_sid, ok = run_claude(text, None)
        if new_sid:
            self._set_session(new_sid)

        set_reaction(
            self.token,
            self.chat_id,
            msg_id,
            REACTION_DONE if ok else REACTION_FAILED,
        )
        send_message(self.token, self.chat_id, reply, reply_to=msg_id)


# ───────────────────────────── bridge main ─────────────────────────────


class Bridge:
    def __init__(self):
        self.token = CFG["bot_token"]
        self.allow = {int(x) for x in CFG["allowed_user_ids"]}
        self.state = load_state()
        # Normalize chat_sessions key to str (json keys are strings on disk).
        # Stored shape: {"chat_sessions": {"<chat_id>": "<claude_session_id>"}}
        raw_sessions = self.state.get("chat_sessions") or {}
        self.state["chat_sessions"] = {str(k): str(v) for k, v in raw_sessions.items() if v}
        self._state_lock = threading.Lock()
        self.workers: dict[int, ChatWorker] = {}
        self.stop = threading.Event()
        log(f"allowlist: {sorted(self.allow)}")
        if self.state["chat_sessions"]:
            log(
                f"restored {len(self.state['chat_sessions'])} session(s) "
                f"from state: {list(self.state['chat_sessions'].keys())}"
            )

    def _on_session_change(self, chat_id: int, sid: str | None) -> None:
        # Called from worker threads → guard with lock and atomically rewrite state.
        with self._state_lock:
            sessions = self.state.setdefault("chat_sessions", {})
            key = str(chat_id)
            if sid:
                sessions[key] = sid
            else:
                sessions.pop(key, None)
            save_state(self.state)

    def worker_for(self, chat_id: int) -> ChatWorker:
        w = self.workers.get(chat_id)
        if w is None or not w.is_alive():
            initial_sid = (self.state.get("chat_sessions") or {}).get(str(chat_id))
            w = ChatWorker(
                self.token,
                chat_id,
                initial_session_id=initial_sid,
                on_session_change=self._on_session_change,
            )
            w.start()
            self.workers[chat_id] = w
        return w

    def handle_update(self, update: dict[str, Any]) -> None:
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return
        user = msg.get("from") or {}
        user_id = user.get("id")
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        text = msg.get("text") or msg.get("caption")
        msg_id = msg.get("message_id")

        if user_id is None or chat_id is None or text is None:
            return

        if int(user_id) not in self.allow:
            log(f"reject {user_id}: not in allowlist")
            send_message(
                self.token, chat_id, "你不在 allowlist 里,消息已忽略。", reply_to=msg_id
            )
            return

        log(f"accept user={user_id} chat={chat_id} msg={msg_id} text={text[:80]!r}")
        self.worker_for(chat_id).q.put((text, msg_id))

    def poll_loop(self) -> None:
        log(f"bridge starting, offset={self.state.get('offset', 0)}")
        while not self.stop.is_set():
            try:
                params = {
                    "timeout": LONG_POLL_SECS,
                    "offset": self.state.get("offset", 0),
                    "allowed_updates": json.dumps(["message", "edited_message"]),
                }
                updates = tg_call(
                    self.token, "getUpdates", params, timeout=LONG_POLL_SECS + 10
                )
            except urlerror.URLError as e:
                log(f"network error: {e}; sleeping 5s")
                time.sleep(5)
                continue
            except Exception as e:
                log(f"poll error: {e}; sleeping 5s")
                time.sleep(5)
                continue

            for upd in updates:
                self.handle_update(upd)
                self.state["offset"] = max(
                    self.state.get("offset", 0), int(upd["update_id"]) + 1
                )
            if updates:
                with self._state_lock:
                    save_state(self.state)

    def shutdown(self, *_: Any) -> None:
        log("shutdown requested")
        self.stop.set()
        for w in self.workers.values():
            w.q.put(None)
        with self._state_lock:
            save_state(self.state)


def main() -> None:
    global CFG
    CFG = load_config()
    bridge = Bridge()
    signal.signal(signal.SIGINT, bridge.shutdown)
    signal.signal(signal.SIGTERM, bridge.shutdown)
    try:
        bridge.poll_loop()
    finally:
        bridge.shutdown()
    log("exited")


if __name__ == "__main__":
    main()
