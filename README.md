# tg-claude-code-bridge

Telegram ↔ Claude Code CLI bridge. You DM a Telegram bot from your phone,
it fires `claude -p --resume <session>` on this machine, and the bot sends
the reply back. Full Claude Code tool loop (Read/Edit/Bash/…), controlled
from anywhere you have Telegram.

- Zero Python dependencies (stdlib only).
- Uses your existing `claude` CLI auth (API key / Console key / OAuth).
- One `claude -p` child process per message, session continuity via
  `--resume`.
- `~/Library/LaunchAgents/` keeps it alive across reboots.

## Prerequisites

- macOS (tested on Darwin 25.x). Linux should work too but the launchd
  install script is macOS-only.
- Python 3.10+.
- Claude Code CLI installed and usable: `which claude` must return a
  path, and `echo hi | claude -p` must give a reply.
- A Telegram bot: talk to [@BotFather](https://t.me/BotFather), `/newbot`,
  get the token.
- Your numeric Telegram user id: talk to
  [@userinfobot](https://t.me/userinfobot).
- A local HTTP proxy reachable from this machine that can talk to
  `api.telegram.org`. Clash / mihomo on `127.0.0.1:7897` is the default
  assumption. **HTTP proxy only** — SOCKS silently hangs long-polling.

## Setup

```sh
cd ~/Work/develop/workspace/tg-claude-code-bridge

# 1. configure
cp config.example.json config.json
# edit config.json:
#   - bot_token   → paste the BotFather token
#   - allowed_user_ids → your numeric user id (at minimum)

# 2. install as a launchd agent (starts now + on every login)
bash launchd/install.sh

# 3. check it's alive
launchctl list | grep tg-claude-code
tail -f logs/bridge.log
```

DM your bot from Telegram. First reply can take ~5-10 seconds (Claude cold
start, first API call pays cache-creation cost). Follow-ups stay within the
same session, so they're cheap and fast.

## Bot commands

Anything not starting with `/` is treated as a user prompt to Claude.

| Command | Effect |
|---|---|
| `/reset` or `/new` | Drop the current `session_id`, next message starts a new conversation |
| `/status` or `/ping` | Show whether the bridge is alive + current session id |

## How it works

```
Telegram App ─DM─▶ Telegram Bot API
                      │
                      │ long-poll (getUpdates, 25s)
                      ▼
             bridge (this script, launchd)
                      │
                      │ spawn
                      ▼
              claude -p --resume <sid> --output-format json
                      │
                      ▼ stdout JSON {result, session_id, is_error}
             bridge parses, posts sendMessage, sets 👌/👎 reaction
```

Per-chat serialization: each `chat_id` gets a dedicated worker thread with
its own queue, so one chat can't block another. Long-polling happens on the
main thread; HTTP openers are per-thread (`threading.local`) so workers
don't fight the long-poll connection.

## Config reference

```json
{
  "bot_token":        "string, required — from BotFather",
  "allowed_user_ids": "array of integers, required — Telegram user ids",
  "telegram_proxy":   "string, default http://127.0.0.1:7897 (HTTP only)",
  "claude_binary":    "string, default 'claude' (resolved via $PATH)",
  "state_file":       "string, default './state.json' — persists update_offset",
  "log_file":         "string, default './logs/bridge.log'"
}
```

Set `TG_CLAUDE_CODE_CONFIG=/path/to/config.json` to override the config
location (useful if you want secrets outside the repo tree).

## Operations

| Want to | Command |
|---|---|
| Check state | `launchctl list \| grep tg-claude-code` |
| Tail log | `tail -f logs/bridge.log` |
| Hot-restart after editing code | `launchctl kickstart -k gui/$(id -u)/ai.zacharybyte.tg-claude-code-bridge` |
| Stop | `launchctl unload ~/Library/LaunchAgents/ai.zacharybyte.tg-claude-code-bridge.plist` |
| Start again | `launchctl load -w ~/Library/LaunchAgents/ai.zacharybyte.tg-claude-code-bridge.plist` |
| Uninstall | `launchctl unload ...plist && rm ...plist` |

## Foreground debugging

Need live stderr? Unload first so you don't double-poll the same bot token:

```sh
launchctl unload ~/Library/LaunchAgents/ai.zacharybyte.tg-claude-code-bridge.plist
python3 tg_claude_code_bridge.py
# Ctrl+C to stop
launchctl load -w ~/Library/LaunchAgents/ai.zacharybyte.tg-claude-code-bridge.plist
```

## Known pitfalls

> **Never run `claude --channels plugin:telegram@claude-plugins-official`.**
> Under API-key auth the flag is silently ignored, but the telegram MCP
> plugin still boots an in-process bot that grabs the same token and
> produces nonstop `409 Conflict`. Plain `claude` is fine.

> **Never hand-start a second bridge (`python3 tg_claude_code_bridge.py`,
> `nohup ... &`) while launchd's copy is running.** Two pollers on one
> token = permanent 409. Use `launchctl kickstart -k` to restart in place.

> **Proxy must be HTTP, not SOCKS.** Many SOCKS proxies stall long-polling
> silently: the bridge logs "bridge starting" then nothing. Clash/mihomo
> `http://127.0.0.1:7897` works; `socks5://...` doesn't.

> **Cold start cost.** The first message after a new session spends
> ~50k tokens creating the system-prompt cache. At Opus pricing that's
> roughly $0.30. Subsequent messages hit the cache and cost cents. Use
> `/reset` sparingly if you're billing-sensitive.

## Layout

```
tg-claude-code-bridge/
├── tg_claude_code_bridge.py    # the bridge (stdlib only)
├── config.example.json         # template
├── config.json                 # real config, gitignored
├── state.json                  # runtime: last Telegram update_offset
├── logs/
│   ├── bridge.log              # app log (one line per event)
│   ├── launchd.out             # stdout captured by launchd
│   └── launchd.err             # stderr captured by launchd
├── launchd/
│   ├── ai.zacharybyte.tg-claude-code-bridge.plist
│   └── install.sh              # render + load helper
├── README.md                   # you are here
└── .gitignore
```
