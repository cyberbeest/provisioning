#!/bin/bash
# Root helper for the "Run feature updates..." dialog (lib/cyberbeest-feature-upgrade.py),
# run via pkexec -- see lib/com.cyberbeest.featureupgrade.policy. Installed to
# /usr/local/lib/cyberbeest/ by 12-xfce-panel-layout.sh.
#
# Usage: cyberbeest-feature-upgrade-helper.sh install   (package names on stdin, one per line)
#   (cyberbeest-feature-update-auto.sh, the automatic run, calls this too.)
#
# The caller is an unprivileged GUI, so every name is validated here: it has to look
# like a Debian package name AND be in apt's current list of upgradable
# packages that don't come from a security suite (the security pass owns those).
# Only already-installed packages are upgraded (--only-upgrade) -- nothing new is
# ever installed, and apt update is not run, so what the dialog showed is what happens.
# Output goes to stdout (the dialog follows it live) and to the log below.
set -euo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin DEBIAN_FRONTEND=noninteractive

LOG=/var/log/cyberbeest-feature-upgrade.log
MAX_PACKAGES=500

usage() { echo "usage: $0 install  (package names on stdin)" >&2; exit 2; }

[ "${1:-}" = install ] || usage

declare -A allowed=()
while IFS= read -r line; do
	case "$line" in */*) ;; *) continue ;; esac
	case "${line%% *}" in *-security*) continue ;; esac
	suites="${line#*/}"; suites="${suites%% *}"
	case "$suites" in *-security*) continue ;; esac
	allowed["${line%%/*}"]=1
done < <(apt list --upgradable 2>/dev/null)

pkgs=()
while IFS= read -r name; do
	[ -n "$name" ] || continue
	[[ "$name" =~ ^[a-z0-9][a-z0-9+.-]*$ ]] || { echo "refusing invalid package name" >&2; exit 2; }
	[ -n "${allowed[$name]+x}" ] || { echo "not a pending feature update: $name" >&2; exit 3; }
	pkgs+=("$name")
	[ "${#pkgs[@]}" -le "$MAX_PACKAGES" ] || { echo "too many packages" >&2; exit 2; }
done
[ "${#pkgs[@]}" -gt 0 ] || { echo "no packages given" >&2; exit 2; }

# One install at a time (dialog vs. the automatic run), and the panel icon shows "installing"
# while this lock is held (update-genmon.sh reads it).
LOCK=/run/cyberbeest-feature-upgrade.lock
exec 8>"$LOCK"
chmod 644 "$LOCK"
flock -w 1800 8 || { echo "another feature update is still running" >&2; exit 4; }

{
	echo "=== $(date) : feature updates: ${pkgs[*]} ==="
	apt-get -o DPkg::Lock::Timeout=900 install -y --only-upgrade \
		-o Dpkg::Options::=--force-confold -o Dpkg::Options::=--force-confdef "${pkgs[@]}"
	echo "=== $(date) : done ==="
} 2>&1 | tee -a "$LOG"
exit "${PIPESTATUS[0]}"
