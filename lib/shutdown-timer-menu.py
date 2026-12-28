#!/usr/bin/env python3
"""Quick popup menu for the shutdown-timer panel icon (shutdown-timer-genmon.sh).

Lets you pick a preset auto-shutdown-while-locked time (one time for AC and
battery), and opens the update log / feature-updates dialogs. Reads/writes the same config file as
lock-shutdown-watcher.sh and duplicates its small read/write helpers rather
than importing it, matching how the genmon script also keeps its own copy.
"""

import os
import shutil
import subprocess
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk

from feature_upgrades import pending_feature_upgrades
from i18n import t

CONFIG_DIR = os.path.expanduser("~/.config/cyberbeest")
CONFIG_PATH = os.path.join(CONFIG_DIR, "power-settings.conf")

# Must match this machine's live panel plugin id (~/.config/xfce4/panel/genmon-211.rc,
# the merged security-status/shutdown-timer widget -- see panel-status-genmon.sh).
GENMON_WIDGET_NAME = "__GENMON_WIDGET__"

def gopanel_exe():
    """The gopanel binary: installed link, PATH, or the dev checkout."""
    for p in (os.path.expanduser("~/.local/bin/gopanel"), shutil.which("gopanel") or "",
              os.path.expanduser("~/claude/provisioning/gopanel/gopanel"),
              os.path.expanduser("~/claude/gopanel/gopanel")):
        if p and os.access(p, os.X_OK):
            return p
    return None


def refresh_genmon():
    """Ask the running panel to re-run the status genmon now: gopanel's own refresh when it is
    the panel, else XFCE's plugin event, nothing when neither runs (xfce4-panel would pop up an
    error dialog instead)."""
    def running(name):
        return subprocess.run(["pgrep", "-x", name], capture_output=True).returncode == 0
    if running("gopanel"):
        exe = gopanel_exe()
        if exe:
            subprocess.Popen([exe, "refresh"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif running("xfce4-panel"):
        subprocess.Popen(["xfce4-panel", f"--plugin-event={GENMON_WIDGET_NAME}:refresh:bool:true"])


DEFAULTS = {
    "AC_SHUTDOWN_MINUTES": "60",
    "BATTERY_SHUTDOWN_MINUTES": "60",
    "LINK_AC_BATTERY": "true",
    # Not surfaced in this menu (see cyberbeest-settings.py's power tab instead) --
    # kept here anyway so this menu's own write_settings() calls don't drop
    # them from the config file when saving an unrelated setting.
    "MINIMIZE_MINUTES": "1",
    "BROWSER_THROTTLE_PERCENT": "10",
    "CURTAIN_ENABLED": "true",
    "WARN_BEFORE_LOCK_ENABLED": "true",
    "WARN_SECONDS_BEFORE_LOCK": "10",
    "NO_MERCY_LOCK_ENABLED": "true",
    "DEBUG_IDLE_RESET_NOTIFY": "false",
}
LEGACY_SHUTDOWN_KEY = "SHUTDOWN_MINUTES"

# 0 is the "Never" sentinel -- lock-shutdown-watcher.sh skips the shutdown
# check entirely for that power source when it reads 0. Listed last since
# it's conceptually the far end of the scale (infinity), not a short time.
PRESETS = [15, 30, 60, 120, 240, 480, 720, 1440, 0]

# The idle-to-lock delay isn't part of power-settings.conf -- xfce4-screensaver
# 4.18 reads it from gsettings directly (org.gnome.desktop.session idle-delay,
# in seconds), same as lock-countdown-genmon.sh already does. 0 is the same
# "Never" sentinel as PRESETS above -- gsettings' idle-delay=0 is the
# documented way to disable idle-triggered locking/blanking entirely.
LOCK_PRESETS = [1, 5, 15, 30, 60, 0]


def read_settings():
    settings = dict(DEFAULTS)
    seen = set()
    legacy_shutdown = None
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" not in line or line.startswith("#"):
                    continue
                key, value = line.split("=", 1)
                value = value.strip()
                if key in DEFAULTS:
                    settings[key] = value
                    seen.add(key)
                elif key == LEGACY_SHUTDOWN_KEY:
                    legacy_shutdown = value
    if legacy_shutdown is not None:
        if "AC_SHUTDOWN_MINUTES" not in seen:
            settings["AC_SHUTDOWN_MINUTES"] = legacy_shutdown
        if "BATTERY_SHUTDOWN_MINUTES" not in seen:
            settings["BATTERY_SHUTDOWN_MINUTES"] = legacy_shutdown
    return settings


def write_settings(updates):
    settings = read_settings()
    settings.update(updates)
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        for k in DEFAULTS:
            f.write(f"{k}={settings[k]}\n")
    # Otherwise the panel icon only catches up at its next 30s poll.
    refresh_genmon()


def fmt(mins):
    mins = int(mins)
    if mins == 0:
        return t("timer.never")
    if mins % 60 == 0:
        return f"{mins // 60}h"
    if mins >= 60:
        return f"{mins // 60}h{mins % 60}m"
    return f"{mins}m"


def presets_including(presets, current):
    """presets, plus `current` slotted in (before the trailing 0 "Never") if
    it isn't one of them, so a hand-edited value shows up as the selected
    entry. Without this no radio item matches, and GTK leaves the group's
    first item active, which reads as if that preset were the setting."""
    try:
        current = int(current)
    except (TypeError, ValueError):
        return list(presets)
    if current in presets:
        return list(presets)
    timed = sorted([m for m in presets if m != 0] + [current])
    return timed + ([0] if 0 in presets else [])


def get_idle_delay_minutes():
    # xfce4-screensaver 4.18 owns idle-lock timing through its own xfconf
    # channel (/saver/idle-activation/*), not through the GNOME
    # org.gnome.desktop.session idle-delay schema this used to read -- that
    # key doesn't appear anywhere in the xfce4-screensaver binary and has no
    # effect on it. The delay property has a 1-minute floor and no "Never"
    # value of its own; "Never" is idle-activation/enabled=false instead.
    try:
        enabled = subprocess.run(
            ["xfconf-query", "-c", "xfce4-screensaver", "-p", "/saver/idle-activation/enabled"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except Exception:
        enabled = "true"
    if enabled != "true":
        return 0  # Never
    try:
        minutes = int(subprocess.run(
            ["xfconf-query", "-c", "xfce4-screensaver", "-p", "/saver/idle-activation/delay"],
            capture_output=True, text=True, check=True,
        ).stdout.strip())
    except Exception:
        minutes = 5
    return max(1, minutes)


def set_idle_delay_minutes(mins):
    subprocess.run(
        ["xfconf-query", "-c", "xfce4-screensaver", "-p", "/saver/idle-activation/enabled",
         "-n", "-t", "bool", "-s", "true" if mins > 0 else "false"],
        check=False,
    )
    if mins > 0:
        subprocess.run(
            ["xfconf-query", "-c", "xfce4-screensaver", "-p", "/saver/idle-activation/delay",
             "-n", "-t", "int", "-s", str(mins)],
            check=False,
        )
    # Keep the display's DPMS sleep/off timing in step with the lock delay,
    # so the screen doesn't stay lit well past when it's already locked (or
    # blank long before). off is sleep+1 so there's still a brief dimmed
    # state instead of jumping straight to fully off. This can't track a
    # mid-lock wake-by-click-without-unlocking perfectly (DPMS then restarts
    # its own countdown from that click), but it keeps the common path --
    # idle straight through to lock -- in sync. mins=0 (Never) disables DPMS
    # auto-sleep/off too, rather than leaving "off" dangling at 1 minute
    # below a disabled "sleep".
    #
    # There's no separate AC/battery choice in this menu, so both power
    # sources must be set together -- otherwise xfce4-power-manager quietly
    # falls back to its own compiled-in battery defaults (5/6 min) for
    # whichever pair was never explicitly written, and the screen keeps
    # auto-locking/blanking on battery no matter what's picked here.
    dpms_off = mins + 1 if mins > 0 else 0
    for source in ("ac", "battery"):
        subprocess.run(
            ["xfconf-query", "-c", "xfce4-power-manager",
             "-p", f"/xfce4-power-manager/dpms-on-{source}-sleep",
             "-n", "-t", "int", "-s", str(mins)],
            check=False,
        )
        subprocess.run(
            ["xfconf-query", "-c", "xfce4-power-manager",
             "-p", f"/xfce4-power-manager/dpms-on-{source}-off",
             "-n", "-t", "int", "-s", str(dpms_off)],
            check=False,
        )
    restart_screensaver()
    # xfce4-screensaver applies its own X11 screensaver timeout (xset s) to
    # match idle-activation/delay*60 on every startup, unconditionally --
    # even while idle-activation/enabled is false. So "Never" alone doesn't
    # stop the plain X11 screensaver from blanking the display on its own
    # schedule; only overriding xset s ourselves afterward does. The
    # daemon applies its own value within ~0.3s of starting, so wait for
    # that race to finish before setting the value we actually want,
    # otherwise it clobbers ours instead of the other way around.
    time.sleep(1)
    xset_secs = mins * 60
    subprocess.run(["xset", "s", str(xset_secs), str(xset_secs)], check=False)


def restart_screensaver():
    # xfce4-screensaver reads its idle-activation settings once at startup
    # and doesn't pick up live xfconf changes -- a running daemon keeps
    # locking on whatever was active when it launched until it's restarted.
    # Match the full command line: the daemon usually runs as
    # /usr/bin/xfce4-screensaver, and its name is over 15 characters, so
    # pkill -x can't match it. If the old one survives, it keeps the D-Bus
    # name and the new one dies with a D-Bus error.
    pat = "^(/usr/bin/)?xfce4-screensaver$"
    subprocess.run(["pkill", "-f", pat], check=False)
    for _ in range(20):
        if subprocess.run(["pgrep", "-f", pat], capture_output=True).returncode != 0:
            break
        time.sleep(0.1)
    subprocess.Popen(
        ["xfce4-screensaver"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# Sentinel, not a real argv -- see cyberbeest-logout.py's copy of this for
# why the splash is launched here, before the real hibernate command,
# rather than from a systemd-sleep hook.
HIBERNATE_ACTION = object()


def run_logout_action(_item, cmd):
    Gtk.main_quit()
    if cmd is HIBERNATE_ACTION:
        subprocess.Popen([os.path.expanduser("~/.local/bin/cyberbeest-hibernate-splash.py")])
        time.sleep(0.5)
        subprocess.Popen(["xfce4-session-logout", "--hibernate"])
    else:
        subprocess.Popen(cmd)


def hibernate_available():
    # Same check cyberbeest-logout.py uses -- see its hibernate_available()
    # for why this only ever returns True on a machine that opted in via
    # experimental/enable-hibernation.sh.
    try:
        # loginctl has no manager-properties subcommand on this system
        # (systemd 257) -- see cyberbeest-logout.py's copy of this
        # function for why this goes straight to the D-Bus call instead.
        out = subprocess.run(
            ["busctl", "call", "org.freedesktop.login1", "/org/freedesktop/login1",
             "org.freedesktop.login1.Manager", "CanHibernate"],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()
        return out == 's "yes"'
    except Exception:
        return False


def open_power_saving_dialog(_item):
    # Launched as a separate process rather than opening a Gtk.Dialog here:
    # this menu's own "deactivate" handler calls Gtk.main_quit() the moment
    # the menu closes (which happens as soon as this item is clicked), and
    # that would tear down a nested dialog.run() loop started in the same
    # process before the user got to see it.
    Gtk.main_quit()
    subprocess.Popen([os.path.expanduser("~/.local/bin/cyberbeest-settings.py"), "--tab=power"])


def open_script(_item, name):
    # Separate process, same reason as open_power_saving_dialog.
    Gtk.main_quit()
    subprocess.Popen([os.path.expanduser(f"~/.local/bin/{name}")])


def add_preset_section(menu, label, key, current):
    header = Gtk.MenuItem(label=label)
    header.set_sensitive(False)
    menu.append(header)

    # Build every item and settle its active state *before* connecting any
    # "toggled" handler. GtkRadioMenuItem's group bookkeeping can flip an
    # earlier item's active state as a side effect of activating a later
    # one (e.g. the first item in a fresh group starts active by default),
    # so connecting handlers inline in the same loop that calls
    # set_active() let an already-wired earlier item's handler fire from
    # that internal deactivation -- which is what caused every selection to
    # actually persist whichever preset happened to be first (15m).
    items = []
    group = None
    for preset in presets_including(PRESETS, current):
        item = Gtk.RadioMenuItem.new_with_label_from_widget(group, fmt(preset))
        group = item
        item.set_active(preset == current)
        menu.append(item)
        items.append((item, preset))

    for item, preset in items:
        def on_toggled(item, preset=preset, key=key):
            if not item.get_active():
                return
            write_settings({
                "LINK_AC_BATTERY": "true",
                "AC_SHUTDOWN_MINUTES": str(preset),
                "BATTERY_SHUTDOWN_MINUTES": str(preset),
            })
            Gtk.main_quit()

        item.connect("toggled", on_toggled)


def add_lock_delay_section(menu):
    header = Gtk.MenuItem(label=t("timer.lock_screen_after"))
    header.set_sensitive(False)
    menu.append(header)

    current = get_idle_delay_minutes()

    # Same two-phase construction as add_preset_section, for the same reason.
    items = []
    group = None
    for preset in presets_including(LOCK_PRESETS, current):
        item = Gtk.RadioMenuItem.new_with_label_from_widget(group, fmt(preset))
        group = item
        item.set_active(preset == current)
        menu.append(item)
        items.append((item, preset))

    for item, preset in items:
        def on_toggled(item, preset=preset):
            if not item.get_active():
                return
            set_idle_delay_minutes(preset)
            # set_idle_delay_minutes doesn't touch power-settings.conf, so it
            # can't go through write_settings()'s refresh -- but the warning
            # icon depends on this value too, so it needs the same nudge.
            refresh_genmon()
            Gtk.main_quit()

        item.connect("toggled", on_toggled)


def build_menu():
    settings = read_settings()
    ac_min = int(settings["AC_SHUTDOWN_MINUTES"])
    # AC and battery always share one time. A config from when they could differ
    # gets folded onto the AC value the first time this menu opens.
    if settings["LINK_AC_BATTERY"] != "true" or int(settings["BATTERY_SHUTDOWN_MINUTES"]) != ac_min:
        write_settings({"LINK_AC_BATTERY": "true", "BATTERY_SHUTDOWN_MINUTES": str(ac_min)})

    menu = Gtk.Menu()

    # Same actions/commands as the Power launcher's cyberbeest-logout dialog.
    logout_actions = [
        (t("timer.lock_now"), ["xflock4"]),
        (t("timer.restart_now"), ["xfce4-session-logout", "--reboot"]),
        (t("timer.shutdown_now"), ["xfce4-session-logout", "--halt"]),
    ]
    if hibernate_available():
        logout_actions.append((t("timer.hibernate_now"), HIBERNATE_ACTION))
    for label, cmd in logout_actions:
        logout_item = Gtk.MenuItem(label=label)
        logout_item.connect("activate", run_logout_action, cmd)
        menu.append(logout_item)
    menu.append(Gtk.SeparatorMenuItem())

    add_lock_delay_section(menu)
    menu.append(Gtk.SeparatorMenuItem())

    title = Gtk.MenuItem(label=t("timer.auto_shutdown_while_locked"))
    title.set_sensitive(False)
    menu.append(title)

    if get_idle_delay_minutes() == 0:
        note_item = Gtk.MenuItem()
        note_label = Gtk.Label()
        note_label.set_markup(f"<b>{t('timer.important')}:</b> {t('timer.no_auto_lock_note')}")
        note_item.add(note_label)
        note_item.set_sensitive(False)
        menu.append(note_item)

    menu.append(Gtk.SeparatorMenuItem())

    add_preset_section(menu, t("timer.shutdown_after_both"), "AC_SHUTDOWN_MINUTES", ac_min)

    menu.append(Gtk.SeparatorMenuItem())
    power_saving_item = Gtk.MenuItem(label=t("timer.power_saving_while_locked"))
    power_saving_item.connect("activate", open_power_saving_dialog)
    menu.append(power_saving_item)

    menu.append(Gtk.SeparatorMenuItem())
    feature_count = len(pending_feature_upgrades())
    if feature_count:
        feature_item = Gtk.MenuItem(label=t("timer.feature_updates").replace("COUNT", str(feature_count)))
        feature_item.connect("activate", open_script, "cyberbeest-feature-upgrade.py")
        menu.append(feature_item)
    log_item = Gtk.MenuItem(label=t("timer.update_log"))
    log_item.connect("activate", open_script, "update-genmon-view-log.py")
    menu.append(log_item)

    menu.show_all()
    return menu


def main():
    menu = build_menu()
    menu.connect("deactivate", lambda _m: Gtk.main_quit())

    # Launched standalone by genmon's <click>, with no triggering GTK event
    # and no widget of our own realized yet, so popup_at_pointer(None) fails
    # (it needs a GdkWindow to anchor to). Anchor to the root window instead,
    # at the actual pointer position.
    display = Gdk.Display.get_default()
    seat = display.get_default_seat()
    pointer = seat.get_pointer()
    screen, px, py = pointer.get_position()
    rect = Gdk.Rectangle()
    rect.x, rect.y, rect.width, rect.height = px, py, 1, 1

    # popup_at_rect(..., None) makes GTK log "no trigger event for menu
    # popup" (gtkmenu.c wants an event to pick the grab device from) --
    # harmless, but noisy in whatever terminal happens to be focused.
    # Synthesizing a button-press event for the current pointer/device
    # gives it something to grab from instead.
    trigger_event = Gdk.Event.new(Gdk.EventType.BUTTON_PRESS)
    trigger_event.button.window = screen.get_root_window()
    trigger_event.button.device = seat.get_pointer()
    trigger_event.button.x = float(px)
    trigger_event.button.y = float(py)
    trigger_event.button.x_root = float(px)
    trigger_event.button.y_root = float(py)
    trigger_event.button.time = Gdk.CURRENT_TIME
    trigger_event.button.button = 1

    menu.popup_at_rect(
        screen.get_root_window(), rect, Gdk.Gravity.NORTH_WEST, Gdk.Gravity.NORTH_WEST, trigger_event
    )

    Gtk.main()


if __name__ == "__main__":
    main()
