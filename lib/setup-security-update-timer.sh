#!/bin/bash
# Replaces the default apt-daily/apt-daily-upgrade timers with a dedicated
# systemd timer that checks for and installs Debian security updates every
# 120 minutes, and records status (timestamp, duration, phase, failure
# reason) to /var/lib/security-update-status for the panel's genmon widget
# (see lib/update-genmon.sh).
set -euo pipefail

echo "--- Writing wrapper script /usr/local/sbin/security-update-check.sh ---"
cat > /usr/local/sbin/security-update-check.sh <<'EOF'
#!/bin/bash
# Runs Debian security updates (always, even on a metered connection -- see
# 51unattended-upgrades-local) and vendor messenger-app updates (Signal,
# Element -- skipped on metered unless the last successful pass was over 30
# days ago, so mobile-only users still don't go stale indefinitely) as two
# separate unattended-upgrades passes, scoped by temporarily toggling which
# apt.conf.d Origins-Pattern fragment is active. Records status for the
# panel's genmon widget (~/.local/bin/update-genmon.sh) to
# /var/lib/security-update-status (security pass) and
# /var/lib/security-update-apps-status (messenger-apps pass).
# Invoked by security-update-check.timer.
set -uo pipefail

STATUS_FILE=/var/lib/security-update-status
APPS_STATUS_FILE=/var/lib/security-update-apps-status
SETTINGS_FILE=/etc/cyberbeest/security-update.conf
PHASE_FILE=/run/security-update-check.phase
LOCK_FILE=/run/security-update-check.lock
# Output of the run in progress, appended as it happens, so the panel icon's
# log dialog (update-genmon-view-log.py) can follow it live. Only exists
# while a real (non-throttled) run is going; the finished run's log is
# LOG_FILE further down.
LIVE_LOG=/run/security-update-check.live.log
UU_LOG_DIR=/var/log/unattended-upgrades
TAIL_PID=""
CHECK_INTERVAL_SECONDS=$(( 120 * 60 ))
# The timer fires on quarter-hour slots with up to a minute of AccuracySec
# jitter, so a check that started a few seconds past 20:00 is only 119.x
# minutes old at 22:00 -- without slack that slot would skip and the real
# interval would stretch to 135 minutes. update-genmon.sh mirrors this.
THROTTLE_SLACK_SECONDS=$(( 5 * 60 ))
APPS_FORCE_INTERVAL_SECONDS=$(( 30 * 24 * 60 * 60 ))

# Guard against the timer-triggered run and a user-triggered "run updates
# now" (security-update-check-force.service, see the panel icon's log
# dialog) overlapping and racing on the apt/dpkg lock.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "Another security-update-check run is already in progress -- skipping."
    exit 0
fi

CONF_DIR=/etc/apt/apt.conf.d
SECURITY_CONF=51unattended-upgrades-local
VENDOR_CONF=52unattended-upgrades-vendor-messengers
FORCE_CONF=53unattended-upgrades-force-apps

set_phase() {
    echo "$1" > "$PHASE_FILE"
    chmod 644 "$PHASE_FILE"
}

disable_conf() { [ -f "$CONF_DIR/$1" ] && mv "$CONF_DIR/$1" "$CONF_DIR/$1.disabled"; }
enable_conf()  { [ -f "$CONF_DIR/$1.disabled" ] && mv "$CONF_DIR/$1.disabled" "$CONF_DIR/$1"; }
# unattended-upgrades sends its progress to its own log files (root-only
# directory) rather than stdout, so mirror those into LIVE_LOG while a pass
# runs. -n0: only lines from this pass, not the files' history.
start_live_tail() {
    tail -q -n0 -F "$UU_LOG_DIR/unattended-upgrades.log" "$UU_LOG_DIR/unattended-upgrades-dpkg.log" \
        >> "$LIVE_LOG" 2>/dev/null &
    TAIL_PID=$!
}
stop_live_tail() {
    [ -n "$TAIL_PID" ] || return 0
    # Give tail's 1s poll a moment to pick up the pass's last lines.
    sleep 1
    kill "$TAIL_PID" 2>/dev/null
    wait "$TAIL_PID" 2>/dev/null
    TAIL_PID=""
}
cleanup() {
    stop_live_tail
    rm -f "$LIVE_LOG"
    enable_conf "$SECURITY_CONF"
    enable_conf "$VENDOR_CONF"
    rm -f "$CONF_DIR/$FORCE_CONF"
    rm -f "$PHASE_FILE"
}
trap cleanup EXIT

# Another package manager (the panel menu's "Run feature updates...", a manual
# apt, the desktop's updater) holding the dpkg/apt locks is routine and short-lived,
# so wait for it instead of reporting an error until the next scheduled run. fuser is
# from psmisc; without it there's nothing to wait on and apt's own lock timeout applies.
APT_LOCKS="/var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock /var/cache/apt/archives/lock"
APT_LOCK_WAIT_SECONDS=900
apt_locked() {
    command -v fuser >/dev/null 2>&1 || return 1
    # shellcheck disable=SC2086
    fuser -s $APT_LOCKS 2>/dev/null
}
wait_for_apt_lock() {
    local deadline=$(( $(date +%s) + APT_LOCK_WAIT_SECONDS )) announced=false
    while apt_locked; do
        if [ "$(date +%s)" -ge "$deadline" ]; then
            echo "Package manager still busy after $(( APT_LOCK_WAIT_SECONDS / 60 )) min, giving up waiting." | tee -a "$LIVE_LOG"
            return 1
        fi
        if [ "$announced" = false ]; then
            echo "Another package manager is running, waiting for it to finish..." | tee -a "$LIVE_LOG"
            announced=true
        fi
        sleep 5
    done
    return 0
}

# Runs one unattended-upgrades pass (whichever Origins-Pattern fragment is
# currently enabled) and classifies the result into PASS_RESULT/PASS_REASON/
# PASS_OUTPUT globals.
run_uu_pass() {
    local pass_start="$1" out status journal combined attempt
    # A lock grabbed between wait_for_apt_lock and unattended-upgrades starting
    # makes it fail with "Lock could not be acquired"; wait again and retry.
    for attempt in 1 2 3; do
        wait_for_apt_lock
        start_live_tail
        # pipefail (set above) keeps unattended-upgrades' own exit status.
        out="$(unattended-upgrades 2>&1 | tee -a "$LIVE_LOG")"
        status=$?
        stop_live_tail
        [ "$status" -ne 0 ] || break
        journal="$(journalctl -t unattended-upgrade --since "@$pass_start" --no-pager -o cat 2>/dev/null)"
        echo "$out
$journal" | grep -qi "lock could not be acquired\|could not get lock" || break
        echo "Package manager lock was taken, retrying (attempt $attempt of 3)..." | tee -a "$LIVE_LOG"
        pass_start="$(date +%s)"
    done
    if [ "$status" -eq 0 ]; then
        PASS_RESULT=ok
        PASS_REASON=""
        PASS_OUTPUT="$out"
        return
    fi
    # unattended-upgrades logs via syslog rather than to its own
    # stdout/stderr, so out is typically empty here -- pull its actual log
    # lines from the journal instead. Filtered by syslog identifier (not
    # -u security-update-check.service) so this also works when the script
    # is run manually/outside the systemd unit.
    journal="$(journalctl -t unattended-upgrade --since "@$pass_start" --no-pager -o cat 2>/dev/null)"
    combined="$out"
    [ -n "$journal" ] && combined="${combined}
${journal}"
    PASS_OUTPUT="$combined"
    if echo "$combined" | grep -qi "metered connection"; then
        # Not a real failure -- unattended-upgrades deliberately skips when
        # NetworkManager reports the active connection as metered (e.g. a
        # phone tethered over mobile data), so don't alarm the user with an
        # "error" icon for working-as-intended behavior.
        PASS_RESULT=skipped-metered
        PASS_REASON="Skipped: on a metered connection."
    elif echo "$combined" | grep -qi "SIGTERM received\|SIGNAL received, stopping"; then
        # The process got killed mid-run -- almost always a shutdown/reboot
        # landing while it was still applying updates (e.g. during a
        # reimage). It then reports whatever packages it hadn't gotten to
        # yet as "kept back due to local apt_preferences", which reads like
        # a real dependency/pinning problem but isn't -- it'll just pick up
        # cleanly on the next run. Surface that plainly instead.
        PASS_RESULT=interrupted
        PASS_REASON="Interrupted mid-run (system shut down or rebooted) -- will retry automatically."
    else
        PASS_RESULT=upgrade-error
        PASS_REASON="$(echo "$combined" | sed '/^$/d' | tail -1)"
    fi
}

start_epoch="$(date +%s)"

# The timer fires every 15 minutes (plus a Persistent=true catch-up run right
# after boot), regardless of when the last real check ran. Skip without touching the network if we already checked
# recently, so frequent reboots don't hammer Debian's mirrors more often
# than the intended 120-minute cadence. Gated on the security status file --
# both passes always run together on this cadence.
if [ "${FORCE_CHECK:-0}" != 1 ] && [ -r "$STATUS_FILE" ]; then
    # shellcheck disable=SC1090
    . "$STATUS_FILE"
    if [ -n "${LAST_CHECK_EPOCH:-}" ] \
       && [ $(( start_epoch - LAST_CHECK_EPOCH )) -lt $(( CHECK_INTERVAL_SECONDS - THROTTLE_SLACK_SECONDS )) ]; then
        echo "Last check was $(( (start_epoch - LAST_CHECK_EPOCH) / 60 )) min ago, under the ${CHECK_INTERVAL_SECONDS}s interval -- skipping."
        exit 0
    fi
fi

# "Wait after startup", at least 2 minutes (panel icon -> log dialog -> Settings). A
# machine with a marginal PSU can reset in the first minutes after a cold
# boot; if that lands mid-dpkg it leaves half-configured packages and empty apt
# list files. Counted from when the timer unit started, not kernel start, so a
# long LUKS prompt doesn't eat the delay. Skipped silently: the timer fires every
# 15 minutes, so the first slot after the delay does the real check.
if [ "${FORCE_CHECK:-0}" != 1 ]; then
    # Never less than 2 minutes, whatever the file says (or if it's missing).
    STARTUP_DELAY_MINUTES=2
    # shellcheck disable=SC1090
    [ -r "$SETTINGS_FILE" ] && . "$SETTINGS_FILE"
    case "$STARTUP_DELAY_MINUTES" in ''|*[!0-9]*) STARTUP_DELAY_MINUTES=2 ;; esac
    [ "$STARTUP_DELAY_MINUTES" -ge 2 ] || STARTUP_DELAY_MINUTES=2
    uptime_s="$(cut -d. -f1 /proc/uptime)"
    timer_mono_us="$(systemctl show -p ActiveEnterTimestampMonotonic --value security-update-check.timer 2>/dev/null)"
    case "$timer_mono_us" in ''|*[!0-9]*) timer_mono_us=0 ;; esac
    since_start=$(( uptime_s - timer_mono_us / 1000000 ))
    if [ "$since_start" -lt $(( STARTUP_DELAY_MINUTES * 60 )) ]; then
        echo "Only $(( since_start / 60 )) min since startup, waiting ${STARTUP_DELAY_MINUTES} min first -- skipping."
        exit 0
    fi
fi

set_phase checking
: > "$LIVE_LOG"
chmod 644 "$LIVE_LOG"
echo "=== security-update-check.sh run: $(date -d "@$start_epoch") ===" >> "$LIVE_LOG"
echo "--- apt-get update ---" >> "$LIVE_LOG"
wait_for_apt_lock
update_out="$(apt-get -o DPkg::Lock::Timeout=120 update -qq 2>&1 | tee -a "$LIVE_LOG")"
update_status=$?

security_result=ok
security_reason=""
security_output=""
apps_result=""
apps_reason=""
apps_output=""
apps_overdue=false

if [ "$update_status" -ne 0 ]; then
    security_result=network-error
    # Last non-empty line is usually the actionable bit, e.g. "Could not
    # connect" / "Temporary failure in name resolution".
    security_reason="$(echo "$update_out" | sed '/^$/d' | tail -1)"
else
    set_phase installing

    echo "--- Security pass (Debian-Security, always -- even on metered) ---" | tee -a "$LIVE_LOG"
    disable_conf "$VENDOR_CONF"
    phase1_start="$(date +%s)"
    run_uu_pass "$phase1_start"
    security_result="$PASS_RESULT"
    security_reason="$PASS_REASON"
    security_output="$PASS_OUTPUT"
    enable_conf "$VENDOR_CONF"

    echo "--- Messenger-apps pass (Signal/Element) ---" | tee -a "$LIVE_LOG"
    apps_last_success_epoch=""
    if [ -r "$APPS_STATUS_FILE" ]; then
        # shellcheck disable=SC1090
        . "$APPS_STATUS_FILE"
        apps_last_success_epoch="${LAST_SUCCESS_EPOCH:-}"
    fi
    if [ -z "$apps_last_success_epoch" ] \
       || [ $(( start_epoch - apps_last_success_epoch )) -ge "$APPS_FORCE_INTERVAL_SECONDS" ]; then
        apps_overdue=true
    fi

    disable_conf "$SECURITY_CONF"
    if [ "$apps_overdue" = true ]; then
        # It's been over 30 days since messenger apps last actually
        # updated -- force this pass through even on a metered connection,
        # so mobile-only users don't stay stale indefinitely.
        echo 'Unattended-Upgrade::Skip-Updates-On-Metered-Connections "false";' > "$CONF_DIR/$FORCE_CONF"
    fi
    phase2_start="$(date +%s)"
    run_uu_pass "$phase2_start"
    apps_result="$PASS_RESULT"
    apps_reason="$PASS_REASON"
    apps_output="$PASS_OUTPUT"
    rm -f "$CONF_DIR/$FORCE_CONF"
    enable_conf "$SECURITY_CONF"
fi

end_epoch="$(date +%s)"
duration=$(( end_epoch - start_epoch ))

# Keep reasons to one line each, status files are sourced with `.` by the
# genmon script so they must stay shell-safe.
security_reason="${security_reason//\"/\'}"
apps_reason="${apps_reason//\"/\'}"

# Full run log for the panel icon's "view log" action -- overwritten each
# run, world-readable so it can be opened without sudo.
LOG_FILE=/var/log/security-update-check-last.log
{
    echo "=== security-update-check.sh run: $(date -d "@$start_epoch") ==="
    echo "--- apt-get update ---"
    echo "$update_out"
    if [ -n "$security_output" ]; then
        echo
        echo "--- security pass (Debian-Security) ---"
        echo "$security_output"
    fi
    if [ -n "$apps_output" ]; then
        echo
        if [ "$apps_overdue" = true ]; then
            echo "--- messenger-apps pass (Signal/Element) [forced: 30+ days since last success] ---"
        else
            echo "--- messenger-apps pass (Signal/Element) ---"
        fi
        echo "$apps_output"
    fi
} > "$LOG_FILE"
chmod 644 "$LOG_FILE"

cat > "${STATUS_FILE}.tmp.$$" <<STATUS
LAST_CHECK_EPOCH=$start_epoch
LAST_CHECK_DURATION_SECONDS=$duration
LAST_CHECK_RESULT=$security_result
LAST_CHECK_REASON="$security_reason"
STATUS
mv "${STATUS_FILE}.tmp.$$" "$STATUS_FILE"
chmod 644 "$STATUS_FILE"

if [ -n "$apps_result" ]; then
    apps_success_epoch="$apps_last_success_epoch"
    [ "$apps_result" = ok ] && apps_success_epoch="$start_epoch"
    cat > "${APPS_STATUS_FILE}.tmp.$$" <<STATUS
LAST_CHECK_EPOCH=$start_epoch
LAST_CHECK_RESULT=$apps_result
LAST_CHECK_REASON="$apps_reason"
LAST_SUCCESS_EPOCH=${apps_success_epoch:-}
FORCED=$apps_overdue
STATUS
    mv "${APPS_STATUS_FILE}.tmp.$$" "$APPS_STATUS_FILE"
    chmod 644 "$APPS_STATUS_FILE"
fi

final_status=0
[ "$security_result" = ok ] || [ "$security_result" = skipped-metered ] || [ "$security_result" = interrupted ] || final_status=1

# Automatic feature updates (Cyberbeest Settings > Feature updates): right after a real check
# that went fine, install the pending feature updates too if the user's schedule (instant, or
# daily/weekly since the last run) says so. The script exits at once otherwise, and does its own
# metered/lock handling. Its failure never changes this
# run's status.
if [ "$security_result" = ok ] && [ -x /usr/local/lib/cyberbeest/cyberbeest-feature-update-auto.sh ]; then
    set_phase installing
    /usr/local/lib/cyberbeest/cyberbeest-feature-update-auto.sh || true
fi
exit "$final_status"
EOF
chmod 755 /usr/local/sbin/security-update-check.sh

echo "--- Writing systemd service/timer ---"
cat > /etc/systemd/system/security-update-check.service <<'EOF'
[Unit]
Description=Debian security update check (unattended-upgrades)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/security-update-check.sh
EOF

cat > /etc/systemd/system/security-update-check.timer <<'EOF'
[Unit]
Description=Run Debian security update check (every 120 minutes, throttled in the script)

[Timer]
# Wall clock, not monotonic: OnBootSec counts from kernel start, so a LUKS
# prompt that sat for more than 5 minutes left it already in the past when
# timers.target came up, and systemd never fired it -- no checks for that
# whole boot. OnActiveSec avoids that but re-arms on every daemon-reload
# (any package install), resetting the schedule. A quarter-hourly calendar
# timer has neither problem; security-update-check.sh's own 120-minute
# throttle (below) turns all but one slot per interval into a cheap skip.
OnCalendar=*:0/15
AccuracySec=1min
Persistent=true

[Install]
WantedBy=timers.target
EOF

echo "--- Writing security-update-check-force.service (for the panel icon's 'Run updates now' button) ---"
cat > /etc/systemd/system/security-update-check-force.service <<'EOF'
[Unit]
Description=Debian security update check (manually triggered, bypasses the 120-minute throttle)

[Service]
Type=oneshot
Environment=FORCE_CHECK=1
ExecStart=/usr/local/sbin/security-update-check.sh
EOF

echo "--- Writing settings helper /usr/local/sbin/security-update-set-startup-delay ---"
install -d -m 755 /etc/cyberbeest
# Created only if missing, so a re-run keeps the user's choice (the wrapper
# treats anything below 2 as 2).
if [ ! -f /etc/cyberbeest/security-update.conf ]; then
    echo "STARTUP_DELAY_MINUTES=2" > /etc/cyberbeest/security-update.conf
    chmod 644 /etc/cyberbeest/security-update.conf
fi
# Earlier versions allowed 0 ("don't wait"); the minimum is 2 now.
sed -i -E 's/^STARTUP_DELAY_MINUTES=[01]$/STARTUP_DELAY_MINUTES=2/' /etc/cyberbeest/security-update.conf
cat > /usr/local/sbin/security-update-set-startup-delay <<'EOF'
#!/bin/bash
# Sets STARTUP_DELAY_MINUTES in /etc/cyberbeest/security-update.conf. Run via
# sudo from the update panel icon's Settings dialog; the argument is
# validated here because sudoers only scopes the command, not its argument.
set -euo pipefail
case "${1:-}" in
    2|5|10|30|60) ;;
    *) echo "usage: $0 {2|5|10|30|60}" >&2; exit 2 ;;
esac
tmp="$(mktemp /etc/cyberbeest/.security-update.conf.XXXXXX)"
echo "STARTUP_DELAY_MINUTES=$1" > "$tmp"
chmod 644 "$tmp"
mv "$tmp" /etc/cyberbeest/security-update.conf
EOF
chmod 755 /usr/local/sbin/security-update-set-startup-delay

echo "--- Installing scoped NOPASSWD sudoers rule for the 'Run updates now' button ---"
SUDOERS_FILE=/etc/sudoers.d/security-update-check-force
SUDOERS_TMP="$(mktemp)"
cat > "$SUDOERS_TMP" <<'EOF'
# Allow cyberbeest to trigger an immediate security-update check without a
# password, for the update panel icon's "Run updates now" button. Scoped to
# exactly this one unit -- no wildcard/general systemctl access. Written by
# lib/setup-security-update-timer.sh.
cyberbeest ALL=(root) NOPASSWD: /usr/bin/systemctl start security-update-check-force.service
# ...and to change the post-startup delay from the same dialog's Settings.
cyberbeest ALL=(root) NOPASSWD: /usr/local/sbin/security-update-set-startup-delay *
EOF
if visudo -c -f "$SUDOERS_TMP"; then
    install -m 0440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_FILE"
    echo "Installed $SUDOERS_FILE"
else
    echo "visudo syntax check FAILED, not installing $SUDOERS_FILE"
    rm -f "$SUDOERS_TMP"
    exit 1
fi
rm -f "$SUDOERS_TMP"

echo "--- Disabling the default daily apt timers (replaced by security-update-check.timer) ---"
systemctl disable --now apt-daily.timer apt-daily-upgrade.timer

echo "--- Turning off APT's own periodic scheduling (we schedule it ourselves now) ---"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Unattended-Upgrade "0";
EOF

echo "--- Enabling security-update-check.timer ---"
systemctl daemon-reload
systemctl enable security-update-check.timer
# restart, not just --now: an already-running timer keeps its old trigger
# schedule, and a re-run here is how timer changes reach existing machines.
systemctl restart security-update-check.timer

echo "--- Running an initial check now so the panel icon has data immediately ---"
FORCE_CHECK=1 /usr/local/sbin/security-update-check.sh || echo "(non-zero exit is fine if this first run itself hit an error -- status file is still written)"
cat /var/lib/security-update-status 2>/dev/null || true

echo "--- Status ---"
systemctl list-timers security-update-check.timer --no-pager
