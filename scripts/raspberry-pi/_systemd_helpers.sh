#!/usr/bin/env bash
# Shared helper library for Raspberry Pi OS systemd service installers.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
ENV_FILE="$PROJECT_DIR/.env"
VENV_DIR="$PROJECT_DIR/.venv"
PYTHON_EXE="$VENV_DIR/bin/python"
SERVICE_USER="${SERVICE_USER:-${SUDO_USER:-$(id -un)}}"
SERVICE_GROUP=""
ROOT=()
UNIT_TEMP=""
TIMER_TEMP=""

systemd_cleanup() {
    if [[ -n "$UNIT_TEMP" && -f "$UNIT_TEMP" ]]; then
        rm -f -- "$UNIT_TEMP"
    fi
    if [[ -n "$TIMER_TEMP" && -f "$TIMER_TEMP" ]]; then
        rm -f -- "$TIMER_TEMP"
    fi
}
trap systemd_cleanup EXIT

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

run_as_service_user() {
    if [[ "$(id -un)" == "$SERVICE_USER" ]]; then
        "$@"
    elif command -v sudo >/dev/null; then
        sudo -H -u "$SERVICE_USER" -- "$@"
    elif (( EUID == 0 )) && command -v runuser >/dev/null; then
        runuser -u "$SERVICE_USER" -- "$@"
    else
        fail "Cannot run commands as service user $SERVICE_USER."
    fi
}

systemd_quote() {
    local value="$1"
    value="${value//%/%%}"
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    printf '"%s"' "$value"
}

prepare_raspberry_pi_environment() {
    local service_name="$1"
    local display_name="$2"
    shift 2
    local extra_packages=("$@")
    local unit_file="/etc/systemd/system/$service_name"

    cd -- "$PROJECT_DIR" || fail "Could not change to $PROJECT_DIR."

    if [[ "$SERVICE_USER" == "root" ]]; then
        fail "Refusing to run $display_name as root. Set SERVICE_USER to a regular user."
    fi
    if ! getent passwd "$SERVICE_USER" >/dev/null; then
        fail "Service user '$SERVICE_USER' does not exist."
    fi
    SERVICE_GROUP="$(id -gn "$SERVICE_USER")"

    if (( EUID == 0 )); then
        ROOT=()
    else
        command -v sudo >/dev/null || fail "sudo is required for package and service installation."
        ROOT=(sudo)
    fi

    printf 'Installing %s from:\n  %s\n' "$display_name" "$PROJECT_DIR"
    printf 'Service account:\n  %s:%s\n\n' "$SERVICE_USER" "$SERVICE_GROUP"

    command -v apt-get >/dev/null || fail "apt-get was not found; this installer requires Raspberry Pi OS or Debian."
    command -v dpkg-query >/dev/null || fail "dpkg-query was not found; this installer requires Raspberry Pi OS or Debian."
    command -v systemctl >/dev/null || fail "systemctl was not found; Raspberry Pi OS must use systemd."

    if [[ -e "$unit_file" ]] || systemctl cat "$service_name" >/dev/null 2>&1; then
        fail "Service $service_name already exists. Remove it before running this installer again."
    fi
    if [[ ! -f "$ENV_FILE" ]]; then
        fail "Configuration file $ENV_FILE was not found. Copy .env.example to .env and configure it first."
    fi
    run_as_service_user test -r "$ENV_FILE" || fail "$SERVICE_USER cannot read $ENV_FILE."

    local packages=()
    if ! command -v python3 >/dev/null; then
        packages+=(python3)
    fi
    local pkg
    for pkg in python3-venv "${extra_packages[@]}"; do
        if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null \
            | grep -qx 'install ok installed'; then
            packages+=("$pkg")
        fi
    done

    if (( ${#packages[@]} > 0 )); then
        printf 'Installing missing packages: %s\n' "${packages[*]}"
        "${ROOT[@]}" apt-get update
        "${ROOT[@]}" apt-get install -y --no-install-recommends "${packages[@]}"
    fi

    python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 13))' \
        || fail "Python 3.13 or newer is required. Upgrade Raspberry Pi OS before continuing."

    if [[ ! -x "$PYTHON_EXE" ]]; then
        if [[ -e "$VENV_DIR" ]]; then
            fail "$VENV_DIR exists but does not contain a working Python environment."
        fi
        printf 'Creating virtual environment...\n'
        run_as_service_user python3 -m venv "$VENV_DIR"
    fi

    printf 'Installing the project and Python dependencies...\n'
    if run_as_service_user "$PYTHON_EXE" -m pip show telegram-voice-forwarder >/dev/null 2>&1; then
        run_as_service_user "$PYTHON_EXE" -m pip uninstall -y telegram-voice-forwarder >/dev/null
    fi
    run_as_service_user "$PYTHON_EXE" -m pip install --disable-pip-version-check -e "$PROJECT_DIR"
}

install_and_start_systemd_service() {
    local service_name="$1"
    local display_name="$2"
    local syslog_id="$3"
    local restart_sec="$4"
    local exec_args="$5"
    local unit_file="/etc/systemd/system/$service_name"

    UNIT_TEMP="$(mktemp)"
    cat >"$UNIT_TEMP" <<EOF
[Unit]
Description=$display_name
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_GROUP
WorkingDirectory=$PROJECT_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$(systemd_quote "$PYTHON_EXE") $exec_args
Restart=always
RestartSec=$restart_sec
TimeoutStopSec=15s
KillMode=control-group
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=$syslog_id

[Install]
WantedBy=multi-user.target
EOF

    printf 'Installing systemd service...\n'
    "${ROOT[@]}" install -o root -g root -m 0644 "$UNIT_TEMP" "$unit_file"
    "${ROOT[@]}" systemctl daemon-reload
    "${ROOT[@]}" systemctl enable "$service_name"

    printf 'Starting service...\n'
    if ! "${ROOT[@]}" systemctl start "$service_name"; then
        "${ROOT[@]}" journalctl -u "$service_name" -n 50 --no-pager || true
        fail "The service could not be started."
    fi
    sleep 2
    if ! "${ROOT[@]}" systemctl is-active --quiet "$service_name"; then
        "${ROOT[@]}" systemctl status "$service_name" --no-pager || true
        "${ROOT[@]}" journalctl -u "$service_name" -n 50 --no-pager || true
        fail "The service stopped immediately after startup."
    fi

    printf '\n%s was installed and started successfully.\n' "$display_name"
    printf 'Service: %s\n' "$service_name"
    printf 'Status:  sudo systemctl status %s\n' "$service_name"
    printf 'Logs:    sudo journalctl -u %s -f\n' "$service_name"
}

install_and_start_systemd_timer() {
    local service_name="$1"
    local timer_name="$2"
    local display_name="$3"
    local syslog_id="$4"
    local on_calendar="$5"
    local exec_args="$6"
    local unit_file="/etc/systemd/system/$service_name"
    local timer_file="/etc/systemd/system/$timer_name"

    if [[ -e "$timer_file" ]] || systemctl cat "$timer_name" >/dev/null 2>&1; then
        fail "Timer $timer_name already exists. Remove it before running this installer again."
    fi

    UNIT_TEMP="$(mktemp)"
    cat >"$UNIT_TEMP" <<EOF
[Unit]
Description=$display_name
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$SERVICE_USER
Group=$SERVICE_GROUP
WorkingDirectory=$PROJECT_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$(systemd_quote "$PYTHON_EXE") $exec_args
TimeoutStartSec=120s
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=$syslog_id
EOF

    TIMER_TEMP="$(mktemp)"
    cat >"$TIMER_TEMP" <<EOF
[Unit]
Description=$display_name Timer

[Timer]
OnCalendar=$on_calendar
AccuracySec=1s
Persistent=false
Unit=$service_name

[Install]
WantedBy=timers.target
EOF

    printf 'Installing systemd service and timer...\n'
    "${ROOT[@]}" install -o root -g root -m 0644 "$UNIT_TEMP" "$unit_file"
    "${ROOT[@]}" install -o root -g root -m 0644 "$TIMER_TEMP" "$timer_file"
    "${ROOT[@]}" systemctl daemon-reload
    "${ROOT[@]}" systemctl enable "$timer_name"

    printf 'Starting timer...\n'
    if ! "${ROOT[@]}" systemctl start "$timer_name"; then
        "${ROOT[@]}" journalctl -u "$timer_name" -n 50 --no-pager || true
        fail "The timer could not be started."
    fi
    if ! "${ROOT[@]}" systemctl is-active --quiet "$timer_name"; then
        "${ROOT[@]}" systemctl status "$timer_name" --no-pager || true
        fail "The timer is not active after startup."
    fi

    printf '\n%s timer was installed and started successfully.\n' "$display_name"
    printf 'Service: %s (Type=oneshot)\n' "$service_name"
    printf 'Timer:   %s (OnCalendar=%s)\n' "$timer_name" "$on_calendar"
    printf 'Timers:  systemctl list-timers %s\n' "$timer_name"
    printf 'Logs:    sudo journalctl -u %s -f\n' "$service_name"
}

update_and_restart_systemd_timer() {
    local service_name="$1"
    local timer_name="$2"
    local display_name="$3"
    local on_calendar="$4"
    local timer_file="/etc/systemd/system/$timer_name"

    if (( EUID == 0 )); then
        ROOT=()
    else
        command -v sudo >/dev/null || fail "sudo is required to update $timer_name."
        ROOT=(sudo)
    fi

    if ! systemctl cat "$timer_name" >/dev/null 2>&1; then
        fail "Timer $timer_name is not installed yet."
    fi

    TIMER_TEMP="$(mktemp)"
    cat >"$TIMER_TEMP" <<EOF
[Unit]
Description=$display_name Timer

[Timer]
OnCalendar=$on_calendar
AccuracySec=1s
Persistent=false
Unit=$service_name

[Install]
WantedBy=timers.target
EOF

    if [[ ! -f "$timer_file" ]] || ! cmp -s "$TIMER_TEMP" "$timer_file"; then
        printf 'Updating %s schedule to OnCalendar=%s...\n' "$timer_name" "$on_calendar"
        "${ROOT[@]}" install -o root -g root -m 0644 "$TIMER_TEMP" "$timer_file"
        "${ROOT[@]}" systemctl daemon-reload
    fi

    "${ROOT[@]}" systemctl restart "$timer_name"
}
