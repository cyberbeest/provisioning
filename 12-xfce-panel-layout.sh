#!/bin/bash
# Lays out the xfce4 panel to match the dev machine, plugins grouped left
# to right: Whisker menu, tasklist -- Programs (file manager launcher; no
# terminal launcher -- the typical user isn't expected to use one, and it's
# still reachable from the Whisker menu for anyone who does) --
# Hardware (systray, pulseaudio volume plugin, its icon overridden with a
# padded version so it doesn't dominate the panel visually -- see the
# icons-adwaita-symbolic-status install below) -- Status (the custom
# monitoring plugins built by 11-xfce-panel-plugins.sh: kitt-scanner,
# mem-liquid, wattage-panel) -- Power (the power manager plugin, then a
# single genmon widget (genmon-211), kept close to the clock rather than
# grouped with Status so it reads as the last thing before the clock: it
# merges security-status (fed by 07-security-update-timer.sh; icon-click
# opens the log) and the shutdown-timer (showing the current
# auto-shutdown-while-locked time; text-click opens a quick preset menu via
# shutdown-timer-menu.py) -- panel-status-genmon.sh sources
# update-genmon.sh and shutdown-timer-genmon.sh rather than running each as
# its own genmon process; shutdown-timer-menu.py also has the Lock/Restart/
# Shut Down actions from 09-cyberbeest-logout-dialog.sh's cyberbeest-logout,
# so there's no separate standalone Power launcher pinned to the panel) --
# Clipboard status (genmon-219: shows what type of content is currently in
# the X11 clipboard, with a click-menu to view/edit/clear it -- installed
# by 11a-clipboard-status.sh, which runs before this script for the same
# reason 11-xfce-panel-plugins.sh does: this script just wires an
# already-installed widget into the panel and reloads it, rather than the
# other way around) -- clock, last so any dynamically-added icons (e.g. the
# optional i2pd toggle from 22-i2p-package-manager.sh) can always insert
# themselves right before it.
#
# Bumped 2026-09-20: reserves plugin-19 (genmon) for 11a-clipboard-status.sh.
# Also installs Cyberbeest Settings (lib/cyberbeest-settings.py; its Extended power options tab):
# a small Whisker-menu app (Cyberbeest category) for the window-minimize-delay
# and browser-CPU-throttle settings lock-shutdown-watcher.sh applies while
# locked. shutdown-timer-menu.py's "Power saving while locked..." item opens
# the same script as a shortcut.
#
# Bumped 2026-10-13: reserves plugin-220 (genmon) for 11b-mic-recording-
# indicator.sh, placed between the systray (where Dictate sits) and the
# volume plugin: a red dot that flashes while an app records the microphone.
# Bumped 2026-10-13: reserves plugin-221 (genmon) for 11c-network-
# connections.sh, right after the clipboard icon: a globe whose tooltip lists
# which apps hold network connections.
# Bumped 2026-11-28: reserves plugin-222 (genmon) for 10a-jail-mode.sh: lock icon
# showing the app-protection (jail) mode, right after the connections globe.
# Depends on: 07-security-update-timer.sh, 09-cyberbeest-logout-dialog.sh,
# 10-browser-sandbox.sh, 10a-jail-mode.sh, 11-xfce-panel-plugins.sh, 11a-clipboard-status.sh,
# 11b-mic-recording-indicator.sh, 11c-network-connections.sh.
# Idempotent: safe to re-run (overwrites its own config files; backs up any
# pre-existing xfce4-panel.xml the first time). Also removes any other panel
# (e.g. Debian's stock second panel) so only this one is left, since a live
# xfconfd won't drop a panel it already has in memory just because the file
# on disk changed underneath it. Any plugin id this script doesn't itself
# manage (a hand-added launcher, or one of the optional toggle scripts'
# icons) is preserved across re-runs -- see the "Writing xfce4-panel.xml"
# step and lib/merge-xfce-panel-plugins.py below.
#
# Bumped 2026-09-16: lib/xfce-panel-reload.sh's generic xfce_panel_kill no
# longer SIGKILLs xfconfd during reload -- that raced xfconfd's async disk
# flush and could revert a just-written xfconf change (zombie panel icon
# seen on tower).
# Bumped 2026-09-20: this script's own xfce4-panel.xml write goes around
# xfconfd entirely (a direct file overwrite, not xfconf-query), so it calls
# the dedicated xfce_panel_kill_xfconfd too -- a live xfconfd can otherwise
# flush its own stale in-memory cache back over this write a few seconds
# later, reverting it in a way that looks identical to a clean write (see
# lib/xfce-panel-reload.sh's xfce_panel_kill_xfconfd for the full story;
# this is the fix for the missing-plugin-ids incident already noted in
# xfce_panel_kill's own history).
# Bumped 2026-09-23: plugin id scheme -- provisioning now owns ids 200 and
# up (this template at 201-219, the optional toggle icons at 227-229), and
# everything below 200 is left to the user. xfce4-panel gives a plugin added
# by hand the lowest free id, so it can no longer collide with (and later be
# clobbered by) an id a future provisioning icon claims. A layout from
# before this is migrated in place on the first re-run -- see
# lib/migrate-legacy-panel-ids.py.
#
# Bumped 2026-09-25: stops xfce4-panel right at the start now, before any
# config file is written, instead of only reloading it at the very end.
# xfce4-panel's launcher plugin sporadically segfaults (a null-pointer read
# in launcher_plugin_file_changed, its GFileMonitor callback for the
# .desktop files it's watching -- liblauncher.so, same offset every time,
# see lib/xfce-panel-reload.sh's xfce_panel_launch) when one of those files
# changes while the plugin is still settling in after a restart. Reproduced
# live on .76 2026-09-25: 11- restarted the panel, then this script
# rewrote launcher-218's file-manager.desktop (line ~174 below) while that
# panel was already running and watching it -- and it crashed on the spot,
# well before this script ever reached its own reload step. Killing the
# panel before any of these writes means there's no live watcher left to
# race.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/12-xfce-panel-layout.log"
exec > >(tee -a "$LOG") 2>&1

echo "=== $(date) : applying xfce4 panel layout ==="

TARGET_USER="${SUDO_USER:?SUDO_USER not set -- run this via sudo, not as a raw root shell}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
LAYOUT="$DIR/lib/xfce-panel-layout"

echo "--- Stopping xfce4-panel first, if one is running, so the config writes below can't race a live launcher-plugin file-monitor callback (see the 2026-09-25 note above) ---"
. "$DIR/lib/xfce-panel-reload.sh"
PANEL_WAS_RUNNING=0
if xfce_panel_dbus_addr; then
	xfce_panel_kill
	PANEL_WAS_RUNNING=1
fi

echo "--- Installing whiskermenu, genmon, power-manager and pulseaudio panel plugins ---"
apt-get -o DPkg::Lock::Timeout=60 update -qq
apt-get -o DPkg::Lock::Timeout=60 install -y xfce4-whiskermenu-plugin xfce4-genmon-plugin \
	xfce4-power-manager xfce4-power-manager-plugins xfce4-pulseaudio-plugin

echo "--- Installing genmon script + icons ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.local/bin"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 755 \
	"$DIR/lib/update-genmon.sh" "$TARGET_HOME/.local/bin/update-genmon.sh"
# The genmon icon's click action opens the last run's log via a small GTK
# dialog. Needs i18n.py (installed below) next to it, same as
# shutdown-timer-menu.py.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 755 \
	"$DIR/lib/update-genmon-view-log.py" "$TARGET_HOME/.local/bin/update-genmon-view-log.py"
# Opened from that dialog's Settings... button.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 755 \
	"$DIR/lib/update-genmon-settings.py" "$TARGET_HOME/.local/bin/update-genmon-settings.py"
# update-genmon.sh sources i18n.sh relative to its own location, so that (and
# its strings.*.sh catalogs) need to live next to it too -- see lib/i18n.sh.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$DIR/lib/i18n.sh" "$TARGET_HOME/.local/bin/i18n.sh"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.local/bin/i18n"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$DIR"/lib/i18n/strings.*.sh "$TARGET_HOME/.local/bin/i18n/"
# "Run feature updates..." in the same menu: the GUI, the module both it and the menu
# use, and the pkexec helper + polkit policy that do the privileged install.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 755 \
	"$DIR/lib/cyberbeest-feature-upgrade.py" "$TARGET_HOME/.local/bin/cyberbeest-feature-upgrade.py"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 \
	"$DIR/lib/feature_upgrades.py" "$TARGET_HOME/.local/bin/feature_upgrades.py"
install -d /usr/local/lib/cyberbeest
install -m 755 "$DIR/lib/cyberbeest-feature-upgrade-helper.sh" /usr/local/lib/cyberbeest/cyberbeest-feature-upgrade-helper.sh
# Automatic feature updates (Cyberbeest Settings > Feature updates): the root script the timer
# calls. security-update-check.sh runs it after each real check; it does nothing unless the
# user picked a schedule in Cyberbeest Settings (a user-space flag).
install -m 755 "$DIR/lib/cyberbeest-feature-update-auto.sh" /usr/local/lib/cyberbeest/cyberbeest-feature-update-auto.sh
# (It briefly had its own daily timer; machines that got that lose it here.)
systemctl disable --now cyberbeest-feature-update.timer >/dev/null 2>&1 || true
rm -f /etc/systemd/system/cyberbeest-feature-update.timer /etc/systemd/system/cyberbeest-feature-update.service
rm -rf /etc/systemd/system/cyberbeest-feature-update.timer.d
systemctl daemon-reload
install -m 644 "$DIR/lib/com.cyberbeest.featureupgrade.policy" /usr/share/polkit-1/actions/com.cyberbeest.featureupgrade.policy
install -o "$TARGET_USER" -g "$TARGET_USER" -m 755 \
	"$DIR/lib/shutdown-timer-genmon.sh" "$TARGET_HOME/.local/bin/shutdown-timer-genmon.sh"
# panel-status-genmon.sh sources update-genmon.sh and shutdown-timer-genmon.sh
# to combine both into the single genmon-211 widget (see xfce4-panel.xml.template),
# instead of running each as its own genmon process.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 755 \
	"$DIR/lib/panel-status-genmon.sh" "$TARGET_HOME/.local/bin/panel-status-genmon.sh"
# GENMON_WIDGET_NAME must match this template's plugin-211 (see
# xfce4-panel.xml.template) so the "refresh the panel icon now" call after
# picking a preset targets the right widget.
sed "s|__GENMON_WIDGET__|genmon-211|g" "$DIR/lib/shutdown-timer-menu.py" \
	> "$TARGET_HOME/.local/bin/shutdown-timer-menu.py"
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.local/bin/shutdown-timer-menu.py"
chmod 755 "$TARGET_HOME/.local/bin/shutdown-timer-menu.py"
# The menu's "Extended power options..." item launches this as a separate
# process (see shutdown-timer-menu.py's open_power_saving_dialog). It replaced
# the standalone cyberbeest-extended-power-options.py, removed here.
sed "s|__GENMON_WIDGET__|genmon-211|g" "$DIR/lib/cyberbeest-settings.py" \
	> "$TARGET_HOME/.local/bin/cyberbeest-settings.py"
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.local/bin/cyberbeest-settings.py"
chmod 755 "$TARGET_HOME/.local/bin/cyberbeest-settings.py"
rm -f "$TARGET_HOME/.local/bin/cyberbeest-extended-power-options.py" \
	"$TARGET_HOME/.local/share/applications/cyberbeest-extended-power-options.desktop"
# i18n.py does `from i18n import t`, which only resolves if i18n.py (and its
# strings_*.py catalogs) sit next to the installed script -- see lib/i18n.py.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$DIR/lib/i18n.py" "$TARGET_HOME/.local/bin/i18n.py"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.local/bin/i18n"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$DIR"/lib/i18n/strings_*.py "$TARGET_HOME/.local/bin/i18n/"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.local/share/update-genmon-icons"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 \
	"$DIR/lib/assets/ok-check.png" "$TARGET_HOME/.local/share/update-genmon-icons/ok-check.png"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 \
	"$DIR/lib/assets/ok-check-feature.png" "$TARGET_HOME/.local/share/update-genmon-icons/ok-check-feature.png"
# Not Pictures/Bilder: that's user-visible and locale-renamed (English
# "Pictures" vs. German "Bilder"), so a hardcoded/stale reference to it can
# silently break this app-UI icon (the whisker menu button itself did,
# exactly this way, before this comment existed). .local/share/cyberbeest/
# icons is a fixed, non-user-facing location no XDG-dirs translation or user
# reorganization touches.
ICONS_DIR="$TARGET_HOME/.local/share/cyberbeest/icons"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$ICONS_DIR"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 \
	"$DIR/lib/assets/Cyberbeest-panel-icon.png" "$ICONS_DIR/Cyberbeest-panel-icon.png"
# Also installed by 21-/48- -- duplicated here (idempotent, same file) since
# this script doesn't depend on those running first.
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 \
	"$DIR/lib/assets/Cyberbeest-black.png" "$ICONS_DIR/Cyberbeest-black.png"

echo "--- Installing app menu entry for Cyberbeest Settings (Whisker menu, Cyberbeest category) ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.local/share/applications"
cat > "$TARGET_HOME/.local/share/applications/cyberbeest-settings.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Cyberbeest Settings
Name[de]=Cyberbeest Einstellungen
Comment=Extended power options and more
Comment[de]=Erweiterte Energieoptionen und mehr
Exec=$TARGET_HOME/.local/bin/cyberbeest-settings.py
Icon=$ICONS_DIR/Cyberbeest-black.png
Terminal=false
Categories=Cyberbeest;Settings;
StartupNotify=true
EOF
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.local/share/applications/cyberbeest-settings.desktop"

# "Weather" opens the same Settings window on its Weather tab (optional menu-header readout).
cat > "$TARGET_HOME/.local/share/applications/cyberbeest-weather.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Weather
Name[de]=Wetter
Comment=Show the weather in the menu
Comment[de]=Wetter im Menü anzeigen
Exec=$TARGET_HOME/.local/bin/cyberbeest-settings.py --tab=weather
Icon=weather-few-clouds
Terminal=false
Categories=Cyberbeest;Settings;
StartupNotify=true
EOF
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.local/share/applications/cyberbeest-weather.desktop"

# The pulseaudio plugin's volume icon comes from Adwaita (not hicolor --
# Tango, the active GTK icon theme, inherits from Adwaita before falling
# back to hicolor), and at full size it's a solid, bold glyph that draws
# the eye far more than the rest of the panel. These are the same Adwaita
# SVGs padded into a larger canvas so the artwork renders smaller with a
# visible margin, at any requested icon size.
echo "--- Installing padded volume/mic icon overrides ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.local/share/icons/Adwaita/symbolic/status"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 \
	"$DIR"/lib/assets/icons-adwaita-symbolic-status/*.svg \
	"$TARGET_HOME/.local/share/icons/Adwaita/symbolic/status/"

# The pulseaudio plugin flashes a red microphone next to the volume icon
# while any program records through the sound server (Dictate does on every
# hotkey press). It does not cover programs that open the ALSA hardware
# directly (Audacity), so it is no reliable mic-in-use warning, only noise.
# The plugin has no setting to turn it off; zero-size CSS removes it without
# leaving a gap. Kept in a marked block so a user's own gtk.css survives.
echo "--- Hiding the panel's recording indicator (gtk.css) ---"
GTK_CSS="$TARGET_HOME/.config/gtk-3.0/gtk.css"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.config/gtk-3.0"
touch "$GTK_CSS"
sed -i '/^\/\* BEGIN cyberbeest-recording-indicator \*\/$/,/^\/\* END cyberbeest-recording-indicator \*\/$/d' "$GTK_CSS"
cat >> "$GTK_CSS" <<'CSS'
/* BEGIN cyberbeest-recording-indicator */
.recording-indicator {
	opacity: 0;
	-gtk-icon-source: none;
	min-width: 0;
	min-height: 0;
	margin: 0 -28px 0 0;
	padding: 0;
}
/* END cyberbeest-recording-indicator */
CSS
chown "$TARGET_USER:$TARGET_USER" "$GTK_CSS"

echo "--- Writing genmon-211.rc, kitt-scanner-214.rc, mem-liquid-215.rc ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.config/xfce4/panel"
sed "s|__HOME__|$TARGET_HOME|g" "$LAYOUT/genmon.rc.template" > "$TARGET_HOME/.config/xfce4/panel/genmon-211.rc"
install -m 644 "$LAYOUT/kitt-scanner.rc" "$TARGET_HOME/.config/xfce4/panel/kitt-scanner-214.rc"
install -m 644 "$LAYOUT/mem-liquid.rc" "$TARGET_HOME/.config/xfce4/panel/mem-liquid-215.rc"

echo "--- Writing launcher-218 (file manager) ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.config/xfce4/panel/launcher-218"
install -m 644 "$LAYOUT/file-manager.desktop" \
	"$TARGET_HOME/.config/xfce4/panel/launcher-218/file-manager.desktop"

echo "--- Writing xfce4-panel.xml ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.config/xfce4/xfconf/xfce-perchannel-xml"
PANEL_XML="$TARGET_HOME/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-panel.xml"
if [ -e "$PANEL_XML" ] && [ ! -e "$PANEL_XML.pre-cyberbeest" ]; then
	cp "$PANEL_XML" "$PANEL_XML.pre-cyberbeest"
fi
# Rendered to a temp file first, then merged with whatever panel-1 already
# has on disk -- any plugin id outside the fixed list below (a hand-added
# launcher, or one of the optional toggle scripts' own icon --
# lib/wireguard-vpn-toggle/vpn-panel-icon.sh, lib/setup_i2p_extras.py) is
# carried over instead of being wiped by a flat overwrite. Ids can't be
# matched by identity across runs beyond this, since xfce4-panel's own
# unique-id counter resets on every panel restart and hands freed ids back
# out -- see lib/merge-xfce-panel-plugins.py's docstring. The same merge
# also carries the whiskermenu's recently-used apps list over, on every run
# (before 2026-09-23 it was silently skipped whenever there were no extra
# ids to carry, i.e. on most machines).
#
# A layout from before the 200+ id scheme (see the 2026-09-23 note above)
# is first renumbered into a temp copy, so the merge below sees it the same
# as any re-run on a current layout. The panel config files that migration
# orphans are only deleted at the very end, once the old panel process
# (which still has them open) is gone.
PANEL_DIR="$TARGET_HOME/.config/xfce4/panel"
PANEL_XML_OLD="$(mktemp)"
PANEL_CLEANUP_LIST="$(mktemp)"
python3 "$DIR/lib/migrate-legacy-panel-ids.py" migrate \
	"$PANEL_XML" "$PANEL_XML_OLD" "$PANEL_DIR" "$PANEL_CLEANUP_LIST"
PANEL_XML_TMP="$(mktemp)"
sed -e "s|__HOME__|$TARGET_HOME|g" -e "s|__ICONS_DIR__|$ICONS_DIR|g" \
	"$LAYOUT/xfce4-panel.xml.template" > "$PANEL_XML_TMP"
python3 "$DIR/lib/merge-xfce-panel-plugins.py" "$PANEL_XML_OLD" "$PANEL_XML_TMP" \
	201 202 203 204 205 206 207 208 211 212 213 214 215 217 218 219 220 221 222
# Icons the user removed from the panel (lib/panel-icon.sh) stay removed.
python3 "$DIR/lib/drop-hidden-panel-plugins.py" "$PANEL_XML_TMP" "$TARGET_HOME/.config/cyberbeest/panel-hidden"
install -m 644 "$PANEL_XML_TMP" "$PANEL_XML"
rm -f "$PANEL_XML_TMP" "$PANEL_XML_OLD"

echo "--- Fixing ownership ---"
chown -R "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.config/xfce4"

echo "--- Relaunching xfce4-panel for the logged-in user, if one was running (already stopped above) ---"
if [ "$PANEL_WAS_RUNNING" -eq 1 ]; then
	# Debian's stock xfce4-panel default (or a first login that happened
	# before this script ran) may have created a second panel (its own
	# top/bottom bar, id != 1). Overwriting the file above doesn't remove
	# it from a *live* xfconfd's in-memory state -- kill xfconfd (not just
	# the panel client, already stopped above) so it comes back reading
	# only our file, before relaunching the panel. This script writes
	# xfce4-panel.xml directly rather than through xfconf-query, which
	# xfconfd's own in-memory cache (if it was already running, e.g. from
	# the very first pre-provisioning login) has no way to notice -- see
	# xfce_panel_kill_xfconfd's own comment.
	xfce_panel_kill_xfconfd

	# grep/while both legitimately exit non-zero when there are no stray
	# panels to remove (the normal case) -- under pipefail+set -e that
	# would otherwise kill the whole script right here, so guard the
	# entire pipeline with || true.
	su - "$TARGET_USER" -c "DISPLAY='${DISPLAY:-:0}' DBUS_SESSION_BUS_ADDRESS='$XFCE_PANEL_DBUS_ADDR' xfconf-query -c xfce4-panel -p /panels" \
		| tail -n +2 | sed '/^$/d' \
		| grep -v '^1$' | while read -r stray_id; do
		[ -n "$stray_id" ] || continue
		echo "removing stray panel-$stray_id"
		su - "$TARGET_USER" -c "DISPLAY='${DISPLAY:-:0}' DBUS_SESSION_BUS_ADDRESS='$XFCE_PANEL_DBUS_ADDR' xfconf-query -c xfce4-panel -p /panels/panel-$stray_id --reset -R" || true
	done || true
	su - "$TARGET_USER" -c "DISPLAY='${DISPLAY:-:0}' DBUS_SESSION_BUS_ADDRESS='$XFCE_PANEL_DBUS_ADDR' xfconf-query -c xfce4-panel -p /panels -t int -s 1 --force-array" || true

	xfce_panel_launch || echo "--- warning: panel reload didn't take live effect ---" >&2
fi

if [ -s "$PANEL_CLEANUP_LIST" ]; then
	echo "--- Removing panel config orphaned by the plugin id migration ---"
	python3 "$DIR/lib/migrate-legacy-panel-ids.py" cleanup "$PANEL_DIR" "$PANEL_CLEANUP_LIST"
fi
rm -f "$PANEL_CLEANUP_LIST"

echo "=== $(date) : done ==="
