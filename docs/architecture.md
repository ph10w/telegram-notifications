# Architecture

## Package boundaries

`tg_api` is the Telegram integration library. It owns both client families:

- `TelegramGateway` owns the Telethon user-account connection, account dialog
  resolution, live handlers, account-side media operations, and reset helpers.
- `TelegramBotGateway` owns semantic Bot API operations: target-chat access,
  relay lifecycle, message copy/edit/delete, general text notifications, and
  interactive bot setup.
- The Bot API HTTP implementation is private to `tg_api`; neither application
  package imports it. `TelegramGateway` uses `TelegramBotGateway`, never the
  private transport directly.

`tg_forwarder` contains forwarder-specific policy, SQLite state, reset planning,
and runtime CLI orchestration. `tg_notification` contains general notification
sinks, the Codex and Gemini rate-limit monitors, and the X reset-announcement
monitor. `tg_setup` contains interactive account
login, dialog listing, and setup of the bot shared by both applications. The
application packages do not depend on each other's runtime code. Private
credentials and chat IDs live in `.env`, while non-sensitive runtime settings
are separated into gitignored local files `config/voice-forwarder.toml`,
`config/app-usage-reset.toml`, and `config/x-announcement-ai-reset.toml`
(generated with defaults by `tg-setup init-config`, synced to the Raspberry Pi
by `deploy-to-raspberry-pi.ps1` when present, and overridable via environment/`.env`).

## Runtime flows

Voice forwarding logs into the Telegram account, initializes the bot relay,
resolves the Bot API target and source chats, catches up from SQLite cursors,
then registers new-message and edited-message handlers. Voice media stays on
Telegram servers: the account sends the existing media reference to the private
bot chat; the bot copies that received message to the target and removes the
temporary relay message.

The Bot API transport retries transient connection failures twice, after one
and two seconds. It retries message creation only when the HTTPS connection
failed before the request could be sent. After a request might have reached
Telegram, only reads, edits, and bulk deletion can be retried immediately.

The forwarder keeps source-specific collection blocks and tracked target message
IDs in SQLite. A reset plans remote target deletion before changing local state;
when remote deletion fails, local state remains untouched.

Completed forwarding jobs store Telegram's document ID. When a forward lacks
an origin reference, the forwarder looks for a unique earlier, delivered
original with the same source chat, target chat, original timestamp, and
document ID. For older jobs with no stored document ID, it fetches only the
candidate messages' metadata. The author-and-duration fallback applies when
the incoming forward has no document ID.

Before upgrading an existing state database, run the standalone migration
with the configured `STATE_DB` path, for example
`python scripts/migrations/migrate_forwarder_document_ids.py data/forwarder.sqlite3 --backup data/forwarder-before-document-ids.sqlite3`.

The general notification monitor imports the currently active file-backed Codex
login into an account-specific `CODEX_HOME`, retaining a newer profile token
when its `last_refresh` is newer. It launches a short-lived local Codex app
server for the currently signed-in account profile per poll, reads both
observed usage windows, persists them with a per-poll `last_polled_at`
timestamp under the respective account ID in one JSON state file,
and schedules pre-reset, predicted-reset, and confirmation checks. Missed
reset notifications are sent for at most one hour after a five-hour reset or
eighteen hours after a weekly reset. A five-hour reset notification (pending,
pre-reset, predicted-reset, or confirmed) is suppressed while the weekly
window is fully used up, since the account cannot make use of the five-hour
reset in that case; the suppression is re-evaluated on every check (including a
stored-state fallback when a partial payload omits the weekly window, and
pausing scheduled five-hour confirmation polls while suppressed), so it
lifts automatically once weekly usage drops back below 100%. Before firing due
scheduled notifications when at least 30 seconds have passed since the previous
poll, the polling loop refreshes the active account first so recently
exhausted weekly limits suppress stale five-hour reminders. Monitor instances
for the other saved accounts are created as well, so their
notification timers keep running from the stored reset timestamps without
polling them. Unused
windows do not schedule reset work.

When `GEMINI_MONITOR_ENABLED` is enabled (the default), `tg-notification run`
concurrently runs a multi-account Gemini Models quota monitor alongside the
Codex monitor. Each poll invokes the local Antigravity CLI (`agy`)
non-interactively with `--log-file <temp>`,
`--settings '{"modelProvider":""}' -p /usage --output-format json` (and with
`GEMINI_API_KEY` / `GOOGLE_API_KEY` stripped from the subprocess environment so
the signed-in Antigravity backend is queried), extracts the active account email
from the temporary log file before deleting it, normalizes the `5h` and `weekly`
buckets for the configured model group into the same rate-limit snapshot model
(clearing `resetsAt` and normalizing usage to `0%` when the `5h` bucket is
marked `disabled`),
and persists them with a per-poll `last_polled_at` timestamp and `email` under
`accounts.<email>` in `GEMINI_NOTIFICATION_STATE`. It applies the same
pre-reset, predicted-reset, confirmation-poll, grace-period, and
weekly-exhaustion suppression rules; saved accounts keep their scheduled timers
running from their stored reset timestamps without polling them. Both monitors
run under independent supervision loops in `cli.py` and use a rotating log file
(`RotatingFileHandler`); transient `TelegramApiError` send failures are logged
and retried with a short cooldown without marking notifications as sent or
terminating the sibling monitor. Transient CLI errors are logged as warnings
without stopping the monitor loop; after repeated consecutive
`GeminiUsageError` failures, a single deduplicated Telegram alert
(`error_alert_notified_at`) is sent. If `agy` requires interactive
authentication (including a timeout while waiting on the OAuth prompt),
`MultiAccountGeminiRateLimitMonitor` logs a warning, sends one deduplicated
Telegram notification (`auth_required_notified_at`), and pauses scheduled reset
notifications from stale stored snapshots until a poll succeeds again. On
recovery, the error/auth markers are cleared and the fresh usage windows are
logged.

The `x-announcement-ai-reset` monitor (`XAnnouncementAiResetMonitor`) is kept
separate from `tg-notification run` (which runs only the local Codex and Gemini
monitors). It executes a single check via
`tg-notification x-announcement-ai-reset` (no scheduling loop in Python). On
Raspberry Pi OS,
`scripts/raspberry-pi/install-x-announcement-ai-reset-service.sh` installs it as
a `Type=oneshot` systemd service paired with `x-announcement-ai-reset.timer`
(`OnCalendar` derived from `[x_announcement_ai_reset].poll_minutes` /
`X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES`, aligned to second `:30`,
`AccuracySec=1s`, and synchronized on redeploy via `--update-timer`). Source
selection prefers the
official X API v2 when `X_API_BEARER_TOKEN` is configured, then an RSS/Atom
bridge when `X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE` is set (for example, a
local RSSHub instance managed via `rasppi-scripts`), and defaults to
X's public syndication timeline (`syndication.twitter.com`). All HTTP calls use
the Python standard library (`urllib.request`) with no extra runtime
dependencies; bearer tokens are never logged. Posts are filtered
deterministically in `x_posts.py` to exclude retweets, replies to other
accounts, and non-quota resets (such as password or factory resets), while also
inspecting quoted posts (`quoted_status`, X API v2 `includes.tweets`, and RSS
`<blockquote>` / `rsshub-quote` blocks) unless the outer commentary negates a
reset or the quoted account is already in the monitored handle list. The first
poll for each handle baselines existing posts without sending notifications;
subsequent polls process unseen posts oldest-first and stop advancing the handle
cursor if a Telegram send fails so the alert is retried on the next poll.
Bounded seen IDs (`MAX_SEEN_IDS_PER_ACCOUNT`), `last_seen_id`, and consecutive
all-handle fetch failure markers are persisted in
`X_ANNOUNCEMENT_AI_RESET_STATE`; repeated total failures emit one deduplicated
Telegram alert that clears automatically on recovery. Requests are spaced
between handles (`DEFAULT_REQUEST_SPACING_SECONDS`), response bodies are capped
at `MAX_RESPONSE_BYTES`, transient fetch errors (connection failures or HTTP
`5xx`) are retried once after `DEFAULT_RETRY_DELAY_SECONDS`, and an HTTP `429`
stops the current cycle immediately and persists `retry_not_before` from
`Retry-After` (capped at `MAX_RETRY_AFTER_SECONDS`) so subsequent timer runs
skip HTTP calls until the backoff expires.

## Design constraints

- Domain policy in `tg_forwarder.core` must remain deterministic and independent
  of Telegram, SQLite, files, environment variables, and the event loop.
- `bootstrap.py` is the composition root for concrete gateways and use cases.
- Telegram media must remain server-side; do not add media downloads or uploads.
- Preserve Telegram UTF-16 entity offsets when captions change.
- Source messages with Telegram content protection must not be bypassed.
- `tests/test_architecture.py` enforces the `tg_api`, forwarder, notification,
  and setup packages' dependency direction, package boundary, and call-cycle
  rules.
