#!/bin/bash
# Automatic feature updates: run daily by cyberbeest-feature-update.timer, and with the argument
# "instant" by security-update-check.sh after each real check; does something only
# when the user turned it on in Cyberbeest Settings (Feature updates tab). Installs the pending
# non-security upgrades through the same root helper the "Run feature updates" dialog uses, so
# the same validation, lock and log apply.
# Installed to /usr/local/lib/cyberbeest/ by 12-xfce-panel-layout.sh.
set -uo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin

HELPER=/usr/local/lib/cyberbeest/cyberbeest-feature-upgrade-helper.sh
LOG=/var/log/cyberbeest-feature-upgrade.log
MIN_UPTIME=600

# The on/off + daily/weekly choice is a plain user-space setting (Cyberbeest Settings, "Feature
# updates" tab: ~/.config/cyberbeest/feature-updates.conf) -- flipping it only makes updates
# that are already pending install on their own, so no root-owned config. The timer fires
# daily regardless; this script decides whether this run is due. Parsed with a strict grep,
# never sourced, since the file is user-writable.
USER_NAME="$(getent passwd 1000 | cut -d: -f1)"
USER_HOME="$(getent passwd 1000 | cut -d: -f6)"
mode=off
if [ -n "$USER_HOME" ] && [ -f "$USER_HOME/.config/cyberbeest/feature-updates.conf" ]; then
	mode="$(grep -m1 -xE 'AUTO_FEATURE_UPDATES=(off|instant|daily|weekly)' "$USER_HOME/.config/cyberbeest/feature-updates.conf" | cut -d= -f2)"
fi
# "instant" runs only when called as "instant" by security-update-check.sh right after a real
# check; daily/weekly only from the timer (no argument).
trigger="${1:-timer}"
case "$mode:$trigger" in
	instant:instant) min_gap=0 ;;
	daily:timer) min_gap=$(( 20 * 3600 )) ;;
	weekly:timer) min_gap=$(( 156 * 3600 )) ;;
	*) exit 0 ;;
esac

STAMP=/var/lib/cyberbeest-feature-update.last
last="$(cat "$STAMP" 2>/dev/null || echo 0)"
case "$last" in ''|*[!0-9]*) last=0 ;; esac
[ $(( $(date +%s) - last )) -ge "$min_gap" ] || exit 0

note() { echo "=== $(date) : automatic feature updates: $* ===" | tee -a "$LOG"; }

# A timer catching up after boot must not install while the machine is still starting up
# (same reasoning as the security pass's startup delay).
up="$(cut -d. -f1 /proc/uptime)"
# (The instant trigger comes after a security check, which has its own startup delay.)
[ "$trigger" = instant ] || [ "$up" -ge "$MIN_UPTIME" ] || sleep $(( MIN_UPTIME - up ))

# Metered connection (e.g. a tethered phone): skip, the next run retries.
if command -v nmcli >/dev/null 2>&1; then
	if nmcli -t -g GENERAL.METERED device show 2>/dev/null | grep -qx 'yes\|guess-yes'; then
		note "skipped, metered connection"
		exit 0
	fi
fi

pkgs="$(apt list --upgradable 2>/dev/null | awk -F/ 'NF>1 {split($2,a," "); if (a[1] !~ /-security/) print $1}')"
if [ -z "$pkgs" ]; then
	date +%s > "$STAMP"
	exit 0
fi

note "starting"
printf '%s\n' "$pkgs" | "$HELPER" install >/dev/null
status=$?
if [ "$status" -eq 0 ]; then
	date +%s > "$STAMP"
	note "done"
else
	note "failed (exit $status)"
fi
exit "$status"
