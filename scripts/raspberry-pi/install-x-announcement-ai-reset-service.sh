#!/usr/bin/env bash
set -Eeuo pipefail

SERVICE_USER_EXPLICIT="${SERVICE_USER:-}"

# shellcheck source=_systemd_helpers.sh
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/_systemd_helpers.sh"

SERVICE_NAME="x-announcement-ai-reset.service"
TIMER_NAME="x-announcement-ai-reset.timer"
DISPLAY_NAME="X Announcement AI Reset"
MODE="${1:-install}"

if [[ "$MODE" == "--update-timer" && -z "$SERVICE_USER_EXPLICIT" ]]; then
    configured_user="$(systemctl show -p User --value "$SERVICE_NAME" 2>/dev/null || true)"
    if [[ -n "$configured_user" && "$configured_user" != "root" ]]; then
        SERVICE_USER="$configured_user"
    fi
fi

if [[ "$MODE" != "install" && "$MODE" != "--update-timer" ]]; then
    fail "Unknown argument: $MODE (expected no arguments or --update-timer)."
fi

resolve_runtime_info() {
    cd -- "$PROJECT_DIR" || fail "Could not change to $PROJECT_DIR."
    [[ -x "$PYTHON_EXE" ]] || fail "Virtual environment Python not found: $PYTHON_EXE"
    mapfile -t runtime_info < <(
        run_as_service_user "$PYTHON_EXE" -c '
from tg_notification.config import (
    NotificationConfig,
    X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML,
)

config = NotificationConfig.from_env(config_file=X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML)
print(config.x_announcement_ai_reset_state_path.resolve().parent)
print(config.log_path.resolve().parent)
print(config.x_announcement_ai_reset_poll_minutes)
'
    )
    (( ${#runtime_info[@]} == 3 )) || fail "Could not resolve runtime settings from .env and config/x-announcement-ai-reset.toml."
    STATE_DIR="${runtime_info[0]}"
    LOG_DIR="${runtime_info[1]}"
    POLL_MINUTES="${runtime_info[2]}"

    if (( POLL_MINUTES == 1 )); then
        ON_CALENDAR="*-*-* *:*:30"
    elif (( POLL_MINUTES < 60 )); then
        ON_CALENDAR="*-*-* *:0/${POLL_MINUTES}:30"
    elif (( POLL_MINUTES % 60 == 0 )); then
        local hours=$(( POLL_MINUTES / 60 ))
        if (( hours == 1 )); then
            ON_CALENDAR="*-*-* *:00:30"
        else
            ON_CALENDAR="*-*-* 0/${hours}:00:30"
        fi
    else
        fail "X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES=$POLL_MINUTES is not supported for systemd OnCalendar. Use 1..59 or a multiple of 60."
    fi
}

if [[ "$MODE" == "--update-timer" ]]; then
    resolve_runtime_info
    run_as_service_user mkdir -p -- "$STATE_DIR" "$LOG_DIR"
    update_and_restart_systemd_timer \
        "$SERVICE_NAME" \
        "$TIMER_NAME" \
        "$DISPLAY_NAME" \
        "$ON_CALENDAR"
    exit 0
fi

prepare_raspberry_pi_environment "$SERVICE_NAME" "$DISPLAY_NAME" ca-certificates
resolve_runtime_info

run_as_service_user mkdir -p -- "$STATE_DIR" "$LOG_DIR"
run_as_service_user test -w "$STATE_DIR" || fail "$SERVICE_USER cannot write $STATE_DIR."
run_as_service_user test -w "$LOG_DIR" || fail "$SERVICE_USER cannot write $LOG_DIR."

install_and_start_systemd_timer \
    "$SERVICE_NAME" \
    "$TIMER_NAME" \
    "$DISPLAY_NAME" \
    "x-announcement-ai-reset" \
    "$ON_CALENDAR" \
    "-m tg_notification x-announcement-ai-reset"
