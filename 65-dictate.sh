#!/bin/bash
# Installs Dictate (lib/dictate/, see PROVENANCE.md there): push-to-talk voice
# dictation that types into whatever window has focus. Runs entirely on this
# machine -- the speech model is downloaded once here (CPU-only, sherpa-onnx)
# and nothing is sent anywhere afterwards. Two models, picked in Dictate's
# Settings: "German only (faster)" (~140 MB) and "Multi-language (slower)"
# (parakeet-primeline, ~640 MB). A fresh install gets German-only on a German
# machine (LANG=de_*) and multi-language otherwise. Models come from
# cyberbeest.com/models (SHA-256-verified; Hugging Face / the sherpa-onnx
# release are the fallbacks). There are no cloud providers in the app.
#
# On by default: it autostarts at login as a panel icon with no window
# (Settings has a checkbox to turn that off). The model is not loaded at
# login: the first hotkey press loads it while the user speaks (~6 s of CPU on
# the N3350, so little is left to wait for). It then stays in RAM while plenty
# is free and is unloaded after 5 idle minutes only when memory gets short.
#
# Global hotkey (F9, hold to talk) is read through pynput/X11. The evdev
# backend would need the account in group `input`, i.e. read access to every
# keyboard -- not worth it on X11, so it is deliberately not set up.
#
# The app's Python packages go into a private venv (pinned to the versions
# it was tested with), the model into ~/.local/share/dictate/models.
#
# Idempotent: safe to re-run. Needs network (apt, PyPI, Hugging Face); if the
# model download fails the app still installs and offers a "Download model"
# button in its Settings.
# Bumped 2026-10-13: clip_viewer.py joins the installed files (tray "Replay last
# recording" opens it); core.py/gui.py gained the microphone-stall watchdog, the
# last-clip timing log and the thread cap. A running Dictate keeps the old code
# until it is quit and started again (or at next login) -- the script now
# reloads a running instance itself.
# Bumped 2026-10-14: learned word corrections ("Learn corrections" button in the
# last-transcript window, ~/.config/dictate/corrections.json); the meter pop-up
# follows the active window's screen. core.py/gui.py/i18n.py changed.
# Bumped 2026-12-31: TinyASR speech models, built here; tinyasr_engine.py.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/65-dictate.log"
exec > >(tee -a "$LOG") 2>&1

echo "=== $(date) : installing Dictate ==="

TARGET_USER="${SUDO_USER:?SUDO_USER not set -- run this via sudo, not as a raw root shell}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
APP_DIR="$TARGET_HOME/.local/share/dictate/app"
run_as_user() { sudo -u "$TARGET_USER" -H "$@"; }

echo "--- Installing system packages ---"
# xdotool types the result; libportaudio2 is sounddevice's runtime library;
# the xcb libraries are what Qt's X11 platform plugin loads. gcc, libc6-dev and
# python3-dev are for pip: pynput depends on evdev, which has no wheel and is
# compiled from source (needs Python.h).
apt-get -o DPkg::Lock::Timeout=60 update -qq
apt-get -o DPkg::Lock::Timeout=60 install -y \
    python3-venv python3-dev gcc libc6-dev xdotool x11-utils libnotify-bin libportaudio2 libxcb-cursor0 \
    libxkbcommon-x11-0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
    libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libxcb-xkb1

echo "--- Installing the app to $APP_DIR ---"
install -d -o "$TARGET_USER" -g "$TARGET_USER" \
    "$TARGET_HOME/.local/share/dictate" "$APP_DIR"
for f in core.py gui.py i18n.py local_stt.py tinyasr_engine.py evdev_listener.py clip_viewer.py silero_vad.onnx silero_vad.LICENSE LICENSE; do
    install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$DIR/lib/dictate/$f" "$APP_DIR/$f"
done
chmod 755 "$APP_DIR/gui.py"

echo "--- Creating the Python environment (large download: Qt + sherpa-onnx) ---"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    run_as_user python3 -m venv "$APP_DIR/.venv"
fi
run_as_user "$APP_DIR/.venv/bin/pip" install --quiet --disable-pip-version-check \
    PyQt6==6.11.0 sounddevice==0.5.6 pynput==1.8.2 requests numpy==2.5.3 \
    sherpa-onnx==1.13.8 soundfile==0.14.0 huggingface_hub==2.2.0

# The tinyasr engine (the "TinyASR" entries in Settings) is built
# here from the vendored source; rustc is removed again unless it was already
# installed. A failure only means the option is not offered.
echo "--- Building the tinyasr speech engine ---"
TINY_LIB="$TARGET_HOME/.local/share/dictate/lib/libtinyasr.so"
TINY_STAMP="$TINY_LIB.srchash"
TINY_HASH="$(cd "$DIR/lib/dictate/tinyasr" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)"
if [ -f "$TINY_LIB" ] && [ "$(cat "$TINY_STAMP" 2>/dev/null)" = "$TINY_HASH" ]; then
    echo "already built from this source"
else
    NEW_PKGS=""
    for p in rustc libstd-rust-dev; do
        dpkg -s "$p" >/dev/null 2>&1 || NEW_PKGS="$NEW_PKGS $p"
    done
    install -d -o "$TARGET_USER" -g "$TARGET_USER" "$(dirname "$TINY_LIB")"
    # shellcheck disable=SC2086
    if apt-get -o DPkg::Lock::Timeout=60 install -y --no-install-recommends rustc libstd-rust-dev \
        && run_as_user bash "$DIR/lib/dictate/tinyasr/build.sh" "$TINY_LIB.new"; then
        mv "$TINY_LIB.new" "$TINY_LIB"
        echo "$TINY_HASH" > "$TINY_STAMP"
        chown "$TARGET_USER:$TARGET_USER" "$TINY_STAMP"
    else
        echo "WARNING: could not build tinyasr -- that speech model is not offered"
    fi
    if [ -n "$NEW_PKGS" ]; then
        apt-get -o DPkg::Lock::Timeout=60 purge -y --auto-remove $NEW_PKGS >/dev/null 2>&1 \
            || echo "could not remove$NEW_PKGS (harmless)"
    fi
fi

echo "--- Writing default settings (only if there are none yet) ---"
CONF_DIR="$TARGET_HOME/.config/dictate"
CONF="$CONF_DIR/config.json"
if [ ! -f "$CONF" ]; then
    install -d -o "$TARGET_USER" -g "$TARGET_USER" "$CONF_DIR"
    THREADS="$(nproc)"; [ "$THREADS" -gt 4 ] && THREADS=4
    MODEL="parakeet-primeline-int8"
    # The machine's language (set by 00-locale-keyboard-timezone.sh) picks the model.
    case "$(sed -n 's/^LANG=//p' /etc/default/locale 2>/dev/null)" in
        de_*|de) MODEL="nemo-de-fastconformer-int8" ;;
    esac
    cat > "$CONF" <<EOF
{
  "mode": "ptt",
  "key": "f9",
  "model": "$MODEL",
  "local_stt_num_threads": $THREADS,
  "local_stt_idle_minutes": 5,
  "language": "auto"
}
EOF
    chown "$TARGET_USER:$TARGET_USER" "$CONF"
else
    echo "(kept existing $CONF)"
fi

# The profile dialog's "Dictation" checkbox (PROVISIONING_DICTATION_MODEL):
# unticked for e.g. VM test runs. A missing profile file or variable means
# "download", the behavior of a standalone run. Dictate fetches a missing
# model by itself on the first hotkey press, so skipping is harmless.
PROVISIONING_DICTATION_MODEL="yes"
if [ -f "$DIR/.provisioning-profile.env" ]; then
    # shellcheck disable=SC1091
    . "$DIR/.provisioning-profile.env"
fi

if [ "$PROVISIONING_DICTATION_MODEL" = "no" ]; then
    echo "--- Speech model download disabled in the provisioning profile -- skipping ---"
else
echo "--- Downloading the speech model (one-time) ---"
run_as_user bash -c "cd '$APP_DIR' && '$APP_DIR/.venv/bin/python' -c '
import core, local_stt
core.load_config()   # selects the model named in config.json
if local_stt.model_installed():
    print(\"model already installed\")
else:
    seen = []
    def log_progress(msg):  # one line per file, not one per progress tick
        key = msg.split(\" (\")[0]
        if key not in seen:
            seen.append(key)
            print(msg, flush=True)
    local_stt.download_model(progress_cb=log_progress)
'" || echo "WARNING: model download failed -- Dictate retries on the first hotkey press"
fi

echo "--- Installing menu entry and autostart ---"
DESKTOP_BODY="[Desktop Entry]
Type=Application
Name=Dictate
GenericName=Voice dictation
Comment=Voice dictation, entirely on this computer
Exec=$APP_DIR/.venv/bin/python $APP_DIR/gui.py
Icon=audio-input-microphone
Terminal=false
Categories=Utility;Audio;Accessibility;
StartupNotify=false"
install -d -o "$TARGET_USER" -g "$TARGET_USER" \
    "$TARGET_HOME/.local/share/applications" "$TARGET_HOME/.config/autostart"
# Autostart is switched on by the first install only; a re-run must not undo
# the user turning it off in Dictate's Settings.
FIRST_INSTALL=0
[ -f "$TARGET_HOME/.local/share/applications/dictate.desktop" ] || FIRST_INSTALL=1
printf '%s\n' "$DESKTOP_BODY" > "$TARGET_HOME/.local/share/applications/dictate.desktop"
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.local/share/applications/dictate.desktop"
if [ "$FIRST_INSTALL" = 1 ]; then
    printf '%s\nX-GNOME-Autostart-enabled=true\n' "$DESKTOP_BODY" > "$TARGET_HOME/.config/autostart/dictate.desktop"
    chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.config/autostart/dictate.desktop"
fi
run_as_user update-desktop-database "$TARGET_HOME/.local/share/applications" >/dev/null 2>&1 || true

# Reload a running Dictate so it picks up the new code. Only if it is running
# (a user who quit it or turned it off is left alone). The new instance gets the
# old one's session environment (DISPLAY, XAUTHORITY, DBus), which this root
# shell lacks.
echo "--- Reloading Dictate if it is running ---"
OLD_PID="$(pgrep -u "$TARGET_USER" -f '[d]ictate/.*gui\.py' | head -n1 || true)"
if [ -n "$OLD_PID" ] && [ -r "/proc/$OLD_PID/environ" ]; then
    SESSION_ENV="$(tr '\0' '\n' < "/proc/$OLD_PID/environ" | grep -E '^(DISPLAY|XAUTHORITY|DBUS_SESSION_BUS_ADDRESS|XDG_RUNTIME_DIR|LANG)=' || true)"
    OLD_CMD="$(tr '\0' ' ' < "/proc/$OLD_PID/cmdline")"
    kill "$OLD_PID" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$OLD_PID" 2>/dev/null || break; sleep 0.5; done
    # shellcheck disable=SC2086
    sudo -u "$TARGET_USER" -H env $(echo $SESSION_ENV) setsid nohup $OLD_CMD >/dev/null 2>&1 </dev/null &
    sleep 1
    echo "Dictate restarted (was pid $OLD_PID)"
else
    echo "Dictate not running -- nothing to reload"
fi

echo "=== $(date) : done (Dictate starts at next login, or launch it from the menu) ==="
