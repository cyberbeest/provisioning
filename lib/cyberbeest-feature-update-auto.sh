#!/bin/bash
# Automatic feature updates: called by security-update-check.sh after each real check that went
# fine (so it inherits that check's schedule, startup delay and locking); does something only
# when the user turned it on in Cyberbeest Settings (Feature updates tab). Installs the pending
# non-security upgrades through the same root helper the "Run feature updates" dialog uses, so
# the same validation, lock and log apply.
# Installed to /usr/local/lib/cyberbeest/ by 12-xfce-panel-layout.sh.
set -uo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin

HELPER=/usr/local/lib/cyberbeest/cyberbeest-feature-upgrade-helper.sh
LOG=/var/log/cyberbeest-feature-upgrade.log

# The on/off + daily/weekly choice is a plain user-space setting (Cyberbeest Settings, "Feature
# updates" tab: ~/.config/cyberbeest/feature-updates.conf) -- flipping it only makes updates
# that are already pending install on their own, so no root-owned config. Parsed with a strict grep,
# never sourced, since the file is user-writable.
# Whose flag? Not necessarily uid 1000 (tower's is another account than the desktop user), so
# take the first normal user (uid 1000-59999) whose home has a valid setting.
mode=off
while IFS=: read -r _ _ uid _ _ home _; do
	[ "$uid" -ge 1000 ] && [ "$uid" -lt 60000 ] || continue
	[ -f "$home/.config/cyberbeest/feature-updates.conf" ] || continue
	found="$(grep -m1 -xE 'AUTO_FEATURE_UPDATES=(off|instant|daily|weekly)' "$home/.config/cyberbeest/feature-updates.conf" | cut -d= -f2)"
	if [ -n "$found" ]; then
		mode="$found"
		break
	fi
done < <(getent passwd)
# instant: every check. daily/weekly: only when that long has passed since the last automatic run,
# so the install lands on the first check after it is due (update-genmon.sh mirrors these gaps).
case "$mode" in
	instant) min_gap=0 ;;
	daily) min_gap=$(( 20 * 3600 )) ;;
	weekly) min_gap=$(( 156 * 3600 )) ;;
	*) exit 0 ;;
esac

STAMP=/var/lib/cyberbeest-feature-update.last
last="$(cat "$STAMP" 2>/dev/null || echo 0)"
case "$last" in ''|*[!0-9]*) last=0 ;; esac
[ $(( $(date +%s) - last )) -ge "$min_gap" ] || exit 0

note() { echo "=== $(date) : automatic feature updates: $* ===" | tee -a "$LOG"; }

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
