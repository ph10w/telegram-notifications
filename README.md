# Telegram Forwarder and Notifications

Two runtime packages and one setup package share Telegram access through
`tg_api`:

- `tg-forwarder` monitors Telegram sources and forwards voice messages.
- `tg-notification` sends general notifications and monitors Codex/Work usage, Gemini Models usage, and X reset announcements.
- `tg-setup` performs interactive Telegram account and bot provisioning.

## Requirements

- Python 3.13+
- A Telegram application from [my.telegram.org/apps](https://my.telegram.org/apps)
- A bot created with [@BotFather](https://t.me/BotFather)
- Access to the configured source chats and permission to forward their content

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
Copy-Item .env.example .env
tg-setup init-config
```

Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in `.env`, then list account
dialogs to obtain chat IDs. The first run requests Telegram login data and
creates the session file configured by `[forwarder].session_path` in
`config/voice-forwarder.toml` (or `TELEGRAM_SESSION`).

```powershell
tg-setup list-chats
```

Set the source and target chats, add the bot to the
target-chat as an admin, then run the interactive bot setup:

```powershell
tg-setup configure-bot
```
The complete step-by-step setup and forwarding reset behavior are in
[docs/setup.md](docs/setup.md).

## Configuration

Private credentials and chat IDs live in `.env` (gitignored; template in
`.env.example`). Non-sensitive runtime settings live in gitignored module files
under `config/` and can be generated with default values via `tg-setup init-config`
(existing files are preserved unless `--force` is passed):

- `config/voice-forwarder.toml` (`tg-forwarder`, `tg-setup`)
- `config/app-usage-reset.toml` (`tg-notification run`, `send`, `send-test`)
- `config/x-announcement-ai-reset.toml` (`tg-notification x-announcement-ai-reset`)

Precedence is: process environment variables > `.env` > module TOML file > code
defaults. Relative paths require running commands from the directory containing
`.env`.

### Private values (`.env`)

| Key | Used by | Purpose |
| --- | --- | --- |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | Forwarder / Setup | Telegram application credentials |
| `TELEGRAM_PHONE` | Forwarder / Setup | Optional phone number for first login |
| `TELEGRAM_SOURCE_CHATS` | Forwarder | Comma-separated numeric IDs or `@usernames` |
| `TELEGRAM_TARGET_CHAT` | Forwarder | Bot target chat |
| `TELEGRAM_NOTIFICATION_BOT_TOKEN` | Both / Setup | Bot token; `tg-setup configure-bot` stores it |
| `TELEGRAM_GENERAL_NOTIFICATION_CHAT` | Notifications / X-Reset | Separate general-notification target |
| `X_API_BEARER_TOKEN` | X-Reset | Optional X API v2 bearer token (takes precedence over RSS and syndication) |
| `DEPLOY_REMOTE_HOST`, `DEPLOY_REMOTE_TARGET` | Deploy script | SSH target (`user@host`) and remote path for `deploy-to-raspberry-pi.ps1` |

### Public settings (`config/*.toml`)

| File | TOML key | Env override | Purpose | Default |
| --- | --- | --- | --- | --- |
| All `config/*.toml` | `log_level` | `LOG_LEVEL` | Logging level | `INFO` |
| `voice-forwarder.toml` | `[forwarder].session_path` | `TELEGRAM_SESSION` | Account session path | `data/telegram-monitor` |
| `voice-forwarder.toml` | `[forwarder].state_db` | `STATE_DB` | Forwarder SQLite state | `data/forwarder.sqlite3` |
| `voice-forwarder.toml` | `[forwarder].entity_cache_limit` | `TELETHON_ENTITY_CACHE_LIMIT` | Telethon entity cache; minimum `100` | `500` |
| `voice-forwarder.toml` | `[forwarder].initial_scan_limit` | `INITIAL_SCAN_LIMIT` | First-scan message count per source; `0` skips history | `100` |
| `voice-forwarder.toml` | `[forwarder].min_voice_duration_seconds` | `MIN_VOICE_DURATION_SECONDS` | Minimum first-message duration; `0` disables it | `0` |
| `voice-forwarder.toml` | `[forwarder].include_video_notes` | `INCLUDE_VIDEO_NOTES` | Treat round video messages as voice | `false` |
| `voice-forwarder.toml` | `[forwarder].duration_exempt_authors` | `MIN_VOICE_DURATION_EXEMPT_AUTHORS` | User IDs or `@usernames` exempt from duration limit | `[]` |
| `app-usage-reset.toml`, `x-announcement-ai-reset.toml` | `log_path` | `TELEGRAM_NOTIFICATION_LOG` | Notification log | `data/logs/telegram-notifications.log` |
| `app-usage-reset.toml` | `[codex].app_server_executable` | `CODEX_APP_SERVER_EXECUTABLE` | Optional absolute Codex executable (overrides `app_server_command`) | `""` |
| `app-usage-reset.toml` | `[codex].app_server_command` | `CODEX_APP_SERVER_COMMAND` | App-server command | `codex app-server` |
| `app-usage-reset.toml` | `[codex].rate_limit_id` | `CODEX_RATE_LIMIT_ID` | Codex rate-limit identifier | `codex` |
| `app-usage-reset.toml` | `[codex].poll_seconds` | `CODEX_RATE_LIMIT_POLL_SECONDS` | Usage polling interval | `900` |
| `app-usage-reset.toml` | `[codex].state_path` | `CODEX_NOTIFICATION_STATE` | Per-account monitor state | `data/codex-rate-limit.json` |
| `app-usage-reset.toml` | `[gemini].enabled` | `GEMINI_MONITOR_ENABLED` | Enable Gemini Models 5h/weekly monitor | `true` |
| `app-usage-reset.toml` | `[gemini].usage_executable` | `GEMINI_USAGE_EXECUTABLE` | Optional absolute `agy` executable (overrides `usage_command`) | `""` |
| `app-usage-reset.toml` | `[gemini].usage_command` | `GEMINI_USAGE_COMMAND` | Antigravity CLI `/usage` command | `agy --settings '{"modelProvider":""}' -p /usage --output-format json --print-timeout 15s` |
| `app-usage-reset.toml` | `[gemini].usage_group` | `GEMINI_USAGE_GROUP` | Quota group name in `/usage` output | `Gemini Models` |
| `app-usage-reset.toml` | `[gemini].poll_seconds` | `GEMINI_RATE_LIMIT_POLL_SECONDS` | Gemini usage polling interval | `900` |
| `app-usage-reset.toml` | `[gemini].state_path` | `GEMINI_NOTIFICATION_STATE` | Gemini monitor state | `data/gemini-rate-limit.json` |
| `x-announcement-ai-reset.toml` | `[x_announcement_ai_reset].accounts` | `X_ANNOUNCEMENT_AI_RESET_ACCOUNTS` | X handles to watch (TOML list / comma-separated env) | `["thsottiaux", "_mohansolo", "antigravity", "OpenAIDevs", "ChatGPTapp", "GeminiApp"]` |
| `x-announcement-ai-reset.toml` | `[x_announcement_ai_reset].poll_minutes` | `X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES` | Interval in whole minutes for the systemd timer (`:30`) | `5` |
| `x-announcement-ai-reset.toml` | `[x_announcement_ai_reset].state_path` | `X_ANNOUNCEMENT_AI_RESET_STATE` | `x-announcement-ai-reset` state | `data/x-announcement-ai-reset.json` |
| `x-announcement-ai-reset.toml` | `[x_announcement_ai_reset].rss_url_template` | `X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE` | Optional RSS/Atom URL template containing `{handle}` | `""` |

Treat the bot token and Telegram session as passwords. Do not commit `.env` or
runtime data.

## Execution

```powershell
# Voice forwarding
tg-forwarder run

# Reset all state, or only a time period/source
tg-forwarder reset
tg-forwarder reset=1W --source=-1001234567890

# General Telegram messages
tg-notification send-test
tg-notification send "Custom notification"

# Local Codex/Work and Gemini Models usage monitors (Windows)
tg-notification run

# Standalone X reset-announcement check (run via systemd timer on Raspberry Pi OS)
tg-notification x-announcement-ai-reset
```

The usage monitor saves each active local Codex login as a private profile in
`data/codex-accounts/<account_id>/`, then starts a fresh local `codex app-server`
for the currently signed-in profile per poll. It sends reminders 15 minutes
before each used 5-hour reset, 20 minutes before each used weekly reset, and at
every predicted reset. To add another account, sign in to it in Codex; the next
monitor poll stores its profile. Only the currently signed-in account is polled;
the other accounts keep their stored reset timestamps and their scheduled
notifications continue.

### Continuous operation

#### Windows

Before installing the `tg-forwarder` service, complete its interactive
Telegram login with `tg-setup list-chats`. Install the automatic Windows
service with `shawl.exe` available in `tools`, on `PATH`, or through
`SHAWL_EXE`:

```powershell
.\scripts\windows\install-tg-forwarder-service.bat
```

The script requests administrator rights; if it cannot elevate the process,
install `gsudo` with `winget install gerardog.gsudo`. Remove the service with:

```powershell
.\scripts\windows\uninstall-tg-forwarder-service.bat
```

For `tg-notification`, install the per-user notification task (uses
`pythonw.exe` and no console window). The script restarts a running monitor
by default; pass `-NoStart` to only update the task definition:

```powershell
.\scripts\windows\Install-TgNotificationTask.ps1
```

On Raspberry Pi OS, install the forwarder and X reset-monitor services after configuring `.env`:

```bash
bash scripts/raspberry-pi/install-tg-forwarder-service.sh
bash scripts/raspberry-pi/install-x-announcement-ai-reset-service.sh
```

If you run a local RSS bridge (such as the `rsshub` module in `rasppi-scripts`), set `rss_url_template = "http://127.0.0.1:1200/twitter/user/{handle}"` in `config/x-announcement-ai-reset.toml` and redeploy.

Deploy updates from Windows using the manifest in `scripts/raspberry-pi/deploy-manifest.json` (compares one combined SHA-256 hash per module over code, its `config/*.toml`, and its relevant `.env` keys against the actual files on the Pi):

```powershell
.\scripts\raspberry-pi\deploy-to-raspberry-pi.ps1
.\scripts\raspberry-pi\deploy-to-raspberry-pi.ps1 -DryRun
.\scripts\raspberry-pi\deploy-to-raspberry-pi.ps1 -Component x-announcement-ai-reset -SkipEnv
```

See [docs/architecture.md](docs/architecture.md) for technical architecture and
runtime behavior.
