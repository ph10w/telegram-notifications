#!/usr/bin/env bash
set -Eeuo pipefail

# shellcheck source=_systemd_helpers.sh
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/_systemd_helpers.sh"

SERVICE_NAME="telegram-voice-forwarder.service"
DISPLAY_NAME="Telegram Voice Forwarder"

prepare_raspberry_pi_environment "$SERVICE_NAME" "$DISPLAY_NAME"

mapfile -t runtime_paths < <(
    run_as_service_user "$PYTHON_EXE" -c '
from pathlib import Path
from tg_forwarder.config import ForwarderConfig

config = ForwarderConfig.from_env()
session = config.session_path
if session.suffix != ".session":
    session = Path(f"{session}.session")
print(session.resolve())
print(config.state_db.resolve().parent)
'
)
(( ${#runtime_paths[@]} == 2 )) || fail "Could not resolve runtime paths from .env."
SESSION_FILE="${runtime_paths[0]}"
STATE_DIR="${runtime_paths[1]}"

run_as_service_user mkdir -p -- "$(dirname -- "$SESSION_FILE")" "$STATE_DIR"
if [[ ! -f "$SESSION_FILE" ]]; then
    [[ -t 0 ]] || fail "Telegram session $SESSION_FILE is missing and interactive login is unavailable."
    printf '\nNo authorized Telegram session was found.\n'
    printf 'Starting interactive Telegram login and chat listing...\n\n'
    run_as_service_user "$PYTHON_EXE" -m tg_setup list-chats
fi
[[ -f "$SESSION_FILE" ]] || fail "Telegram login did not create $SESSION_FILE."
run_as_service_user test -r "$SESSION_FILE" || fail "$SERVICE_USER cannot read $SESSION_FILE."
run_as_service_user test -w "$SESSION_FILE" || fail "$SERVICE_USER cannot write $SESSION_FILE."
run_as_service_user test -w "$STATE_DIR" || fail "$SERVICE_USER cannot write $STATE_DIR."

install_and_start_systemd_service \
    "$SERVICE_NAME" \
    "$DISPLAY_NAME" \
    "telegram-voice-forwarder" \
    "5s" \
    "-m tg_forwarder run"
