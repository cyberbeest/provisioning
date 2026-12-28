"""Shared dictation core: config, recording, transcription, typing."""
import json
import re
import logging
import logging.handlers
import os
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
import sys
from pynput import keyboard

from i18n import _

SAMPLE_RATE = 16000
CHANNELS = 1


CONFIG_DIR = Path.home() / ".config" / "dictate"
CONFIG_PATH = CONFIG_DIR / "config.json"
LOG_PATH = Path.home() / ".local" / "state" / "dictate" / "dictate.log"

log = logging.getLogger("dictate")


def setup_logging():
    """Every recording leaves one line in LOG_PATH, so a dictation that went
    nowhere can be traced afterwards. Never logs transcribed text."""
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)

KEY_MAP = {f"f{i}": {getattr(keyboard.Key, f"f{i}")} for i in range(1, 13)}
KEY_MAP.update({
    "pause":       {keyboard.Key.pause},
    "scroll_lock": {keyboard.Key.scroll_lock},
    "insert":      {keyboard.Key.insert},
    "home":        {keyboard.Key.home},
    "end":         {keyboard.Key.end},
    "page_up":     {keyboard.Key.page_up},
    "page_down":   {keyboard.Key.page_down},
    "caps_lock":   {keyboard.Key.caps_lock},
    "ctrl":        {keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r},
    "ctrl_l":      {keyboard.Key.ctrl_l},
    "ctrl_r":      {keyboard.Key.ctrl_r},
    "alt":         {keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r},
    "alt_l":       {keyboard.Key.alt_l},
    "alt_r":       {keyboard.Key.alt_r, keyboard.Key.alt_gr},
    "shift":       {keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r},
    "super":       {keyboard.Key.cmd, keyboard.Key.cmd_l, keyboard.Key.cmd_r},
    # Mouse-side buttons. Sentinels are tuples emitted by evdev_listener;
    # pynput won't see these (mouse events go through a separate listener) —
    # so these hotkeys only work when the evdev backend is active.
    "mouse_back":    {("mouse", "back")},
    "mouse_forward": {("mouse", "forward")},
    "mouse_side":    {("mouse", "side")},
    "mouse_extra":   {("mouse", "extra")},
    "mouse_task":    {("mouse", "task")},
})

# A hotkey press shorter than this is an accidental tap, not a dictation (push-to-talk).
MIN_HOLD_S = 0.5
# Holding the Windows key this long starts a dictation (a shorter press just opens the menu).
SUPER_HOLD_S = 0.3

DEFAULT_CONFIG = {
    "mode":                  "ptt",
    "key":                   "f9",
    "model":                 "nemo-de-fastconformer-int8",  # local_stt.MODELS key
    "local_stt_num_threads": 4,    # sherpa-onnx CPU thread count
    "hotkey_enabled":        True,    # tray menu switch for the dictation hotkey
    "dictation_notifications": True,   # notification while dictating: Speak now / Transcribing
    "language":              "auto",  # UI language: auto (desktop locale), en, de; no Settings field, provisioning sets the locale
    "input_source":          "",     # PulseAudio source name; empty = automatic
    "trim_silence":          True,   # cut pauses before decoding (local_stt silence trimming); no Settings field
    "duck_audio":            True,   # fade other audio down while dictating, back up afterwards
    "recording_meter":       True,   # small level meter while recording (replaces the "Speak now" notification)
    "vad_highpass":          True,   # speech detection ignores hum below 150 Hz (mains buzz hides quiet speech from it)
    "save_clips":            False,  # keep every take with its transcript in CLIP_ARCHIVE (voice recordings: off unless set by hand; no Settings field)
    "hotword_lab":           False,  # experimental: after each dictation, compare decodes with the learned terms boosted by different amounts
    "corrections":           "learn",  # off | apply (replace words by the learned corrections) | learn (apply, and learn from copied fixes)
    "local_stt_idle_minutes": 5,   # unload the model after this long idle when RAM is short (0 = keep loaded)
}


AUTOSTART_PATH = Path.home() / ".config" / "autostart" / "dictate.desktop"


def autostart_enabled():
    return AUTOSTART_PATH.exists()


def set_autostart(on):
    """Start Dictate at login (XDG autostart entry)."""
    if not on:
        AUTOSTART_PATH.unlink(missing_ok=True)
        return
    gui = Path(__file__).resolve().with_name("gui.py")
    AUTOSTART_PATH.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART_PATH.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Dictate\n"
        "Comment=Voice dictation to keyboard\n"
        f"Exec={sys.executable} {gui}\n"
        "Icon=audio-input-microphone\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def model_ready():
    """True once the selected speech model has been downloaded."""
    try:
        import local_stt
        return local_stt.model_installed()
    except ImportError:
        return False


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text())
            if "corrections" not in saved and saved.get("apply_corrections") is False:
                saved["corrections"] = "off"   # from before there were three levels
            cfg.update(saved)
        except Exception:
            pass
    cfg.pop("apply_corrections", None)
    if cfg.get("corrections") not in ("off", "apply", "learn"):
        cfg["corrections"] = "learn"
    # Settings from versions that also offered cloud providers are dropped.
    for k in ("provider", "api_key", "openai_api_key", "yorik_url", "yorik_token", "threshold", "start_hidden"):
        cfg.pop(k, None)
    try:
        import local_stt
        cfg["model"] = local_stt.select_model(cfg.get("model"))
        local_stt.set_trim(cfg.get("trim_silence", True))
        local_stt.set_vad_highpass(cfg.get("vad_highpass", True))
    except ImportError:
        pass
    set_input_source(cfg.get("input_source", ""))
    return cfg


def save_config(cfg):
    set_input_source(cfg.get("input_source", ""))
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    try:
        CONFIG_PATH.chmod(0o600)
    except Exception:
        pass


def notify(msg, urgency="normal", timeout_ms=1500):
    try:
        subprocess.run(
            ["notify-send", "-u", urgency, "-t", str(timeout_ms), "Dictate", msg],
            check=False,
        )
    except FileNotFoundError:
        pass


def _gv_str(s):
    """A Python string as a GVariant text-format string literal."""
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def notify_sticky(msg, replace_id=None, body=None, action=None, progress=None):
    """Show a notification that stays until close_notification(); returns its
    id, or None if it could not be shown. With replace_id, that notification
    changes its text in place. With action, clicking the notification sends
    the daemon's ActionInvoked signal for this id with the key "default".
    With progress (0..100), the daemon's own progress bar is shown (it hides the text on xfce4-notifyd).
    (notify-send -A would do that too, but it implies --wait and blocks until
    the notification is gone, which would stall the caller.)"""
    if action:
        try:
            r = subprocess.run(
                ["gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
                 "--object-path", "/org/freedesktop/Notifications",
                 "--method", "org.freedesktop.Notifications.Notify",
                 "Dictate", str(replace_id or 0), "", _gv_str(msg), _gv_str(body or ""),
                 "[" + _gv_str("default") + "," + _gv_str(action) + "]",
                 "{'value': <int32 %d>}" % progress if progress is not None else "@a{sv} {}", "0"],
                check=False, capture_output=True, text=True, timeout=5)
            return int(r.stdout.split()[1].rstrip(",)"))
        except (FileNotFoundError, ValueError, IndexError, subprocess.TimeoutExpired):
            return None
    # The text is the summary; without a body there is no "Dictate" heading above it.
    cmd = ["notify-send", "-a", "Dictate", "-p", "-t", "0"]
    if replace_id is not None:
        cmd += ["-r", str(replace_id)]
    if progress is not None:
        cmd += ["-h", "int:value:%d" % progress]
    cmd.append(msg)
    if body:
        cmd.append(body)
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True)
        return int(r.stdout.strip())
    except (FileNotFoundError, ValueError):
        return None


def close_notification(nid):
    if nid is None:
        return
    try:
        subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
             "--object-path", "/org/freedesktop/Notifications",
             "--method", "org.freedesktop.Notifications.CloseNotification", str(nid)],
            check=False, capture_output=True)
    except FileNotFoundError:
        pass


def _xdotool_segments(text):
    """Split text into (segment, is_special) pieces for xdotool.

    Non-ASCII characters (é, ç, ü, ...) need xdotool to remap a spare key or
    use a modifier; typed with no delay, apps read the key before that lands
    and drop or mangle the character. So plain runs go out at
    full speed and each such character is typed on its own, slowly.
    """
    segs, run = [], ""
    for c in text:
        if ord(c) < 128:
            run += c
            continue
        if run:
            segs.append((run, False))
            run = ""
        segs.append((c, True))
    if run:
        segs.append((run, False))
    return segs


def _xdotool_type(text):
    import time
    r = None
    for seg, special in _xdotool_segments(text):
        if not special:
            r = subprocess.run(["xdotool", "type", "--delay", "0", "--", seg], check=False)
        else:
            time.sleep(0.05)  # let clients settle before the keymap changes
            if seg.isupper():
                # A remapped key carries a single keysym, which clients read as
                # its lowercase form unless Shift is held (É would come out é).
                r = subprocess.run(["xdotool", "keydown", "shift"], check=False)
                time.sleep(0.03)
                r = subprocess.run(["xdotool", "key", "--delay", "25", f"U{ord(seg):04X}"], check=False)
                time.sleep(0.03)
                subprocess.run(["xdotool", "keyup", "shift"], check=False)
            else:
                r = subprocess.run(["xdotool", "type", "--delay", "25", "--", seg], check=False)
            time.sleep(0.05)  # let clients pick up the restored keymap
        if r.returncode != 0:
            return r
    return r


def _on_x11():
    import os
    return os.environ.get("XDG_SESSION_TYPE") == "x11"


def active_window():
    """ID of the focused top-level window, "" if there is none, None if it
    cannot be asked (not X11, xdotool missing)."""
    if not _on_x11():
        return None
    try:
        r = subprocess.run(["xdotool", "getactivewindow"], capture_output=True, text=True, timeout=2)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else ""


def active_window_center():
    """(x, y) of the centre of the Go menu while it is open, else of the focused window; None if it cannot be told."""
    try:
        x, y = _gopanel_ask("whisker-pos").split()
        return int(x), int(y)
    except ValueError:
        pass
    wid = active_window()
    if not wid:
        return None
    try:
        out = subprocess.run(["xdotool", "getwindowgeometry", "--shell", wid],
                             capture_output=True, text=True, timeout=2).stdout
        v = dict(l.split("=", 1) for l in out.split() if "=" in l)
        return int(v["X"]) + int(v["WIDTH"]) // 2, int(v["Y"]) + int(v["HEIGHT"]) // 2
    except (FileNotFoundError, subprocess.TimeoutExpired, KeyError, ValueError):
        return None


WHISKER = "gowhisker"   # paste target: the Go panel's menu, whose search box takes the text


def _gopanel_ask(cmd):
    """Reply of the Go panel's control socket, "" if it does not run."""
    import socket
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "gopanel.sock")
    if not os.path.exists(path):
        return ""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.5)
            s.connect(path)
            s.sendall(cmd.encode() + b"\n")
            return s.recv(64).decode().strip()
    except OSError:
        return ""


def whisker_open():
    return _gopanel_ask("whisker?") == "open"


def open_whisker_for_hold():
    """Hold-Windows-key dictation: open the Go panel's menu now, so the text lands in its
    search box, and tell cyberbeest-whisker-key.sh to skip the shortcut that fires on release
    (it would toggle the menu shut again)."""
    if whisker_open():
        return
    marker = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "dictate-super-hold")
    try:
        open(marker, "w").close()
    except OSError:
        pass
    _gopanel_ask("menu")
    for _ in range(20):
        if whisker_open():
            return
        time.sleep(0.05)


def paste_target():
    """Where a dictation started now should be typed. Returns the focused
    window's ID, WHISKER when the Go panel's menu is open, or "" when that is nowhere to type (no window has focus, or
    the focus is on the desktop or a panel). None means it cannot tell, and
    typing then goes to whatever has focus, as before."""
    if whisker_open():
        return WHISKER
    wid = active_window()
    if not wid:
        return wid
    try:
        p = subprocess.run(["xprop", "-id", wid, "_NET_WM_WINDOW_TYPE", "WM_CLASS"],
                           capture_output=True, text=True, timeout=2).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return wid
    if any(t in p for t in ("_NET_WM_WINDOW_TYPE_DESKTOP", "_NET_WM_WINDOW_TYPE_DOCK")):
        return ""
    if any(c in p.lower() for c in ('"xfdesktop"', '"xfce4-panel"')):
        return ""
    return wid


DUCK_STATE_PATH = CONFIG_DIR / "ducked.json"


class Ducker:
    """Fades every playing audio stream down while a dictation is recorded and back up
    afterwards (PulseAudio/PipeWire per-stream volume through pactl, so the speaker
    or headphone volume and other users of the sink are untouched). Streams that
    start during the dictation are ducked too. duck() and restore() return at once;
    a worker thread does the fading."""

    GAIN = 0.25         # loudness while dictating (-12 dB), relative to the stream's own;
                        # the sound server's volume is the cube root of the loudness, hence _scale
    DOWN_S = 0.06       # fade-down time (two steps)
    UP_S = 0.15         # fade-up time
    STEP_S = 0.03
    DELAY_S = 0.25      # a shorter key press does not duck at all (a tap, e.g. to stop a voice reply)

    def __init__(self):
        self._lock = threading.Lock()
        self._want = False
        self._start_at = 0.0
        self._thread = None
        self._dmap = {}   # ducked volumes -> the full volumes they came from (see _apply)
        self._orig = {}   # sink-input id -> its volumes (raw values per channel) before ducking

    def duck(self):
        with self._lock:
            self._want = True
            self._start_at = time.monotonic() + self.DELAY_S
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()

    def restore(self):
        with self._lock:
            self._want = False

    def restore_now(self):
        """Synchronous: volumes back at full right away (program exit, or a crash left them down)."""
        with self._lock:
            self._want = False
        t = self._thread
        if t is not None:
            t.join(2)
        self._recover()

    @staticmethod
    def _streams():
        """{sink-input id: raw volume per channel}; empty without pactl."""
        try:
            out = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"], capture_output=True,
                                 text=True, timeout=3, env=dict(os.environ, LC_ALL="C")).stdout
            return {int(s["index"]): [int(v["value"]) for v in s["volume"].values()]
                    for s in json.loads(out) if s.get("volume")}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return {}

    @staticmethod
    def _set(sid, vols):
        try:
            subprocess.run(["pactl", "set-sink-input-volume", str(sid)] + [str(v) for v in vols],
                           capture_output=True, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            pass

    def _save_state(self):
        try:
            if self._orig:
                CONFIG_DIR.mkdir(parents=True, exist_ok=True)
                DUCK_STATE_PATH.write_text(json.dumps({str(k): v for k, v in self._orig.items()}))
            else:
                DUCK_STATE_PATH.unlink(missing_ok=True)
        except OSError:
            pass

    def _recover(self):
        """Put back the volumes saved in DUCK_STATE_PATH (left over if Dictate died mid-dictation)."""
        try:
            saved = json.loads(DUCK_STATE_PATH.read_text())
        except (OSError, ValueError):
            return
        live = self._streams()
        for sid, vols in saved.items():
            if int(sid) in live:
                self._set(int(sid), vols)
        DUCK_STATE_PATH.unlink(missing_ok=True)

    @staticmethod
    def _scale(gain):
        """Server volume factor that gives `gain` times the loudness (volumes are cubic)."""
        return gain ** (1 / 3)

    def _apply(self, level, rescan=True):
        """Set every stream to `level` (loudness gain). The stream list is read only when
        `rescan` is set (not on each fade step: listing costs a process per call)."""
        if rescan:
            live = self._streams()
            for sid in [s for s in self._orig if s not in live]:
                del self._orig[sid]
        else:
            live = {}
        for sid, vols in live.items():
            if sid not in self._orig:
                # A new stream normally starts at its own full volume, but the sound server
                # restores the last volume it knew for the app, which may be our ducked one.
                full = self._dmap.get(tuple(vols), vols)
                self._orig[sid] = list(full)
                self._dmap[tuple(int(v * self._scale(self.GAIN)) for v in full)] = tuple(full)
                self._save_state()
        for sid, vols in self._orig.items():
            self._set(sid, [int(v * self._scale(level)) for v in vols])

    def _run(self):
        level = 1.0
        try:
            while True:
                with self._lock:
                    want = self._want
                    if not want and level >= 1.0:
                        self._thread = None
                        break
                if want and level >= 1.0 and time.monotonic() < self._start_at:
                    time.sleep(0.02)   # not yet: the key may be released again as a tap
                    continue
                at_end = level in (self.GAIN, 1.0)
                if want:
                    nxt = max(self.GAIN, level - (1 - self.GAIN) * self.STEP_S / self.DOWN_S)
                else:
                    nxt = min(1.0, level + (1 - self.GAIN) * self.STEP_S / self.UP_S)
                if nxt != level or want:
                    level = nxt
                    self._apply(level, rescan=at_end)   # the first step of a fade, or a tick while held
                time.sleep(self.STEP_S if level not in (self.GAIN, 1.0) else 0.4)
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
            if level >= 1.0:
                self._orig.clear()
                self._save_state()


ducker = Ducker()


def spoken_reply_playing():
    """True while Claude Code's spoken reply (speak-replies mod) is being played."""
    try:
        pid = int(open(os.path.expanduser("~/.local/share/claude-tts/speaking.pid")).read())
        os.killpg(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def stop_spoken_reply():
    """Silence Claude Code's spoken reply (speak-replies mod), if it is installed, the moment
    the hotkey goes down rather than when the microphone opens."""
    path = os.path.expanduser("~/.local/share/claude-tts/speak.py")
    if os.path.exists(path):
        try:
            subprocess.Popen(["python3", path, "--stop"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


def focus_window(wid):
    """Bring a remembered window back into focus. False if it is gone or
    refuses, in which case nothing may be typed."""
    if active_window() == wid:
        return True
    try:
        r = subprocess.run(["xdotool", "windowactivate", "--sync", wid],
                           capture_output=True, timeout=3)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and active_window() == wid


def dismiss_panel_popups():
    """Ask the Go panel (if it runs) to close any open menu or popup. Its popups hold a
    keyboard grab that swallows XTEST keystrokes, so text meant for the window the
    dictation started in would be typed into the popup's search box instead."""
    import os
    import socket
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "gopanel.sock")
    if not os.path.exists(path):
        return
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.5)
            s.connect(path)
            s.sendall(b"dismiss\n")
            s.recv(16)
        time.sleep(0.15)  # let the panel release its grab before we type
    except OSError:
        pass


def type_text(text, target=None):
    """Type into the focused window. With a target window ID, first bring that
    window back to the front and type only if it really has focus; returns
    False when it could not be reached, so the caller can keep the text."""
    if not text:
        return True
    if target == WHISKER:
        # The menu holds the keyboard grab, so XTEST keys land in its search box. If it was
        # closed meanwhile (a window opened), reopen it so the text always lands there.
        if not whisker_open():
            _gopanel_ask("menu")
            for _ in range(20):
                if whisker_open():
                    break
                time.sleep(0.05)
            else:
                log.warning("the menu would not reopen, text not typed")
                return False
            time.sleep(0.15)  # let the search box take focus
        target = None
    else:
        dismiss_panel_popups()
    if target and not focus_window(target):
        log.warning("window %s is gone or would not take focus, text not typed", target)
        return False
    # xdotool respects the active XKB layout (correct German umlauts, no y/z
    # swap on QWERTZ). Prefer it on X11 where it actually works. On Wayland,
    # native windows ignore XTEST so we must fall back to ydotool, which
    # writes raw US-QWERTY scancodes via /dev/uinput — layout-agnostic and
    # therefore wrong for non-US keyboards, but there is no better option
    # for global typing into native Wayland windows today.
    import os
    # A launcher without XDG_SESSION_TYPE (sudo env, autostart) still has DISPLAY on X11.
    on_x11 = (os.environ.get("XDG_SESSION_TYPE") == "x11"
              or (os.environ.get("XDG_SESSION_TYPE") in (None, "", "tty")
                  and bool(os.environ.get("DISPLAY")) and not os.environ.get("WAYLAND_DISPLAY")))
    tools = ["xdotool", "ydotool"] if on_x11 else ["ydotool", "xdotool"]
    for tool in tools:
        try:
            if tool == "xdotool":
                r = _xdotool_type(text)
            else:
                r = subprocess.run(
                    ["ydotool", "type", "--key-delay", "0", "--", text],
                    check=False,
                    stderr=subprocess.DEVNULL,
                )
            if r.returncode == 0:
                return True
            log.error("%s exited with %s — text not typed", tool, r.returncode)
            if tool != tools[-1]:
                continue   # try the other tool
            notify(_("Typing failed ({tool} exit {code})").format(tool=tool, code=r.returncode), urgency="normal", timeout_ms=5000)   # critical never expires
            return False
        except FileNotFoundError:
            continue
    return False


_input_source = ""


def set_input_source(name):
    """The microphone chosen in Settings; empty means automatic."""
    global _input_source
    _input_source = name or ""


def list_input_sources():
    """Real microphones PulseAudio knows, as [(source name, description)].
    Monitors (what the speakers play) are left out. Empty without pactl."""
    import os
    try:
        out = subprocess.run(["pactl", "list", "sources"], capture_output=True, text=True,
                             timeout=3, env={**os.environ, "LC_ALL": "C"}).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    sources, name = [], None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Name:"):
            name = line[5:].strip()
        elif line.startswith("Description:") and name:
            if not name.endswith(".monitor"):
                sources.append((name, line[12:].strip()))
            name = None
    return sources


# The last take, kept as a WAV to judge the microphone by ear (menu "Replay last
# recording", `gui.py --replay`). It lives in the runtime directory: tmpfs, private
# to the user, gone at logout or reboot, and only ever the latest one.
LAST_CLIP = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "dictate-last-clip.wav"
_STAMPS = ("enter", "mic_selected", "opened", "started", "first_block", "last_block", "release")
_replay = None   # the running paplay, if any


LAST_CLIP_INFO = LAST_CLIP.with_suffix(".json")


def save_last_clip(audio, timing=None, speech=None):
    """Keep `audio` (int16 mono, SAMPLE_RATE) as the last clip, replacing the previous one.
    Next to it goes a small JSON file for the clip viewer: the take's timing stamps
    (seconds since the key press / click) and the streamed speech mask, if there was one."""
    import wave
    tmp = LAST_CLIP.with_suffix(".tmp")
    try:
        info = {"sample_rate": SAMPLE_RATE, "samples": int(len(audio))}
        if timing:
            t0 = timing.get("requested", timing.get("enter", 0.0))
            info["timing"] = {k: (round(v - t0, 4) if k in _STAMPS else v) for k, v in timing.items() if k != "requested"}
        if speech is not None:
            edges = np.diff(np.concatenate(([0], np.asarray(speech).astype(np.int8), [0])))
            info["streamed_mask_runs"] = [[int(a), int(b)] for a, b in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1))]
        itmp = LAST_CLIP_INFO.with_suffix(".tmp")
        fd = os.open(itmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(info, f)
        os.replace(itmp, LAST_CLIP_INFO)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
            w.setnchannels(CHANNELS)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(np.ascontiguousarray(audio, dtype="<i2").tobytes())
        os.replace(tmp, LAST_CLIP)
    except OSError:
        log.exception("could not keep the last clip")


# Opt-in archive of every take (config key save_clips), to build test sets from real speech:
# <id>.wav plus a line in index.jsonl (what the model heard) and, once the user copies a fixed
# text, a line in labels.jsonl (the corrected text for that id).
CLIP_ARCHIVE = Path.home() / ".local" / "share" / "dictate" / "clip-archive"


def archive_clip(audio, heard, model=""):
    """Keep this take for good. Returns its id, or None when it could not be written."""
    import wave
    now = time.time()
    cid = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "-%03d" % int(now % 1 * 1000)
    try:
        CLIP_ARCHIVE.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(CLIP_ARCHIVE / (cid + ".wav"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
            w.setnchannels(CHANNELS)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(np.ascontiguousarray(audio, dtype="<i2").tobytes())
        _append_jsonl("index.jsonl", {"id": cid, "seconds": round(len(audio) / SAMPLE_RATE, 2),
                                      "model": model, "heard": heard})
        return cid
    except OSError:
        log.exception("could not archive the clip")
        return None


def label_clip(cid, corrected):
    """The user's corrected text for an archived clip."""
    if cid:
        try:
            _append_jsonl("labels.jsonl", {"id": cid, "time": time.strftime("%Y-%m-%dT%H:%M:%S"), "corrected": corrected})
        except OSError:
            log.exception("could not label the archived clip")


def _append_jsonl(name, entry):
    fd = os.open(CLIP_ARCHIVE / name, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def replay_last_clip(wait=False):
    """Play the last clip through PulseAudio, replacing a replay still running.
    Returns False when there is no clip (or no paplay)."""
    global _replay
    if not LAST_CLIP.exists():
        return False
    if _replay is not None and _replay.poll() is None:
        _replay.terminate()
    try:
        _replay = subprocess.Popen(["paplay", str(LAST_CLIP)])
    except FileNotFoundError:
        return False
    if wait:
        _replay.wait()
    return True


def _select_microphone():
    """Point PulseAudio clients in this process at the right microphone: the
    one chosen in Settings, else (automatic) the first real input when the
    default source is a monitor. PulseAudio makes the speaker monitor the
    default when the only microphone port is flagged unplugged (laptop jack
    detection), and a monitor records silence. Does nothing on a healthy
    automatic setup, or without pactl."""
    import os
    os.environ.pop("PULSE_SOURCE", None)
    try:
        sources = [n for n, _d in list_input_sources()]
        if _input_source:
            if _input_source in sources:
                os.environ["PULSE_SOURCE"] = _input_source
                return
            log.info("chosen microphone %s is not available, using automatic", _input_source)
        default = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True,
                                 timeout=2, env={**os.environ, "LC_ALL": "C"}).stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return
    if default.endswith(".monitor") and sources:
        os.environ["PULSE_SOURCE"] = sources[0]
        log.info("default source %s is a monitor, recording from %s", default, sources[0])


STREAM_CLOSE_TIMEOUT_S = 3.0   # a healthy stop()+close() takes hundreds of ms
FIRST_FRAME_TIMEOUT_S = 0.5    # a healthy stream delivers a block every ~5-30 ms; this long without one is a stall
WATCHDOG_MAX_S = 600.0         # a take is never watched longer than this


def _stall_snapshot():
    """One line of machine state for the log when the microphone stalls, to find out what the stalls have in common."""
    def read(path, default="?"):
        try:
            return Path(path).read_text().strip()
        except OSError:
            return default
    def pcm_status():
        st = {}
        for line in read("/proc/asound/card0/pcm0c/sub0/status", "").splitlines():
            k, _sep, v = line.partition(":")
            st[k.strip()] = v.strip()
        return st
    status = pcm_status()
    time.sleep(0.25)
    # frozen = the driver/codec stopped capturing; moving = the hardware runs and PulseAudio/ALSA reading is stuck
    moving = "?" if "hw_ptr" not in status else ("yes" if pcm_status().get("hw_ptr") != status["hw_ptr"] else "NO (frozen)")
    temps = []
    for z in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        t = read(z / "temp", "")
        if t.isdigit():
            temps.append("%s=%d" % (read(z / "type"), int(t) // 1000))
    meminfo = {l.split(":")[0]: l.split()[1] for l in read("/proc/meminfo", "").splitlines() if ":" in l}
    return ("pcm %s hw_ptr=%s avail=%s hw_ptr moving: %s | audio device runtime pm: %s/%s | load %s | avail mem %s MB | %s" % (
        status.get("state", "closed"), status.get("hw_ptr", "?"), status.get("avail", "?"), moving,
        read("/sys/bus/pci/devices/0000:00:0e.0/power/control"), read("/sys/bus/pci/devices/0000:00:0e.0/power/runtime_status"),
        read("/proc/loadavg").split(" ")[0], int(meminfo.get("MemAvailable", "0")) // 1024, " ".join(temps)))


def _heal_silent_microphone(frames, source):
    """Watchdog for one take. The laptop's SOF/es8336 capture can stall (the PCM
    stays RUNNING but its pointer freezes, the source latency grows by the
    second), at the start of a take or in the middle of one. Then no more audio
    arrives and PortAudio's stop() hangs (seen 2026-10-13: one take got 3.9 s of
    a 10 s dictation). Suspending and resuming the source makes PulseAudio
    reopen the device, and the stream already attached to it carries on, so a
    nudge a second after the audio stops usually saves the rest of the take.
    `source` is the chosen source name, or None for the default."""
    tm = frames.timing
    nudges = 0
    deadline = time.monotonic() + WATCHDOG_MAX_S
    time.sleep(FIRST_FRAME_TIMEOUT_S)
    while not frames.closed and nudges < 3 and time.monotonic() < deadline:
        last = tm.get("last_block")
        stalled = (not frames) if last is None else time.monotonic() - last > FIRST_FRAME_TIMEOUT_S
        if not stalled:
            time.sleep(0.3)
            continue
        nudges += 1
        try:
            name = source or subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True,
                                            timeout=2, env={**os.environ, "LC_ALL": "C"}).stdout.strip()
            if not name:
                return
            log.warning("microphone %s delivered no audio for %.1fs (%d blocks, %.1fs into the take), restarting it",
                        name, FIRST_FRAME_TIMEOUT_S, len(frames), time.monotonic() - tm.get("started", time.monotonic()))
            log.warning("stall state: %s", _stall_snapshot())
            seen = tm["blocks"]
            subprocess.run(["pactl", "suspend-source", name, "1"], timeout=3, check=False)
            # How long the source stays suspended matters: with 0.2 s the restart failed three times
            # in a row (2026-10-13), 0.5 s worked before. Each retry waits longer.
            time.sleep((0.5, 1.0, 2.0)[min(nudges, 3) - 1])
            subprocess.run(["pactl", "suspend-source", name, "0"], timeout=3, check=False)
            time.sleep(1.0)
            if tm["blocks"] > seen:
                log.info("microphone is delivering audio again (%d blocks)", len(frames))
            else:
                log.warning("microphone still delivers nothing after the restart")
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return


class _Frames(list):
    """The audio blocks of one take. `closed` tells the callback of an abandoned stream to stop touching them.
    `timing` (time.monotonic() stamps and counters) is what the clip viewer uses to show where a take lost its start."""
    closed = False

    def __init__(self):
        super().__init__()
        self.timing = {"blocks": 0, "overflows": 0, "max_gap": 0.0, "gaps": [], "samples": 0}


class Recorder:
    """Each recording is a "take" (stream + its frames). detach() hands the
    current take to the caller without touching PipeWire, so a new start()
    can never collide with a take that is still being finished on a worker
    thread (trailing buffer + slow PipeWire close)."""

    def __init__(self):
        self._take = None
        self.lock = threading.Lock()

    @property
    def recording(self):
        return self._take is not None

    def start(self, tap=None, requested=None):
        """tap: optional callable that gets every audio block (int16), from the audio thread.
        requested: time.monotonic() of the key press / click that asked for this take."""
        with self.lock:
            if self._take is not None:
                return
            frames = _Frames()
            tm = frames.timing
            tm["requested"] = requested if requested is not None else time.monotonic()
            tm["enter"] = time.monotonic()
            _select_microphone()
            tm["mic_selected"] = time.monotonic()
            vad = None
            try:
                import local_stt
                vad = local_stt.StreamingVad() if local_stt.trim_active() else None
            except Exception:
                log.exception("could not start the streaming voice detector")

            def callback(indata, n, time_info, status):
                if frames.closed:
                    return
                now = time.monotonic()
                if tm["blocks"] == 0:
                    tm["first_block"] = now
                else:
                    tm["max_gap"] = max(tm["max_gap"], now - tm["last_block"])
                    if now - tm["last_block"] > 0.25:   # [samples recorded before the gap, its length in s]
                        tm["gaps"].append([tm["samples"], round(now - tm["last_block"], 3)])
                tm["samples"] += len(indata)
                tm["last_block"] = now
                tm["blocks"] += 1
                if status:
                    tm["overflows"] += 1
                block = indata.copy()
                frames.append(block)
                if vad is not None:
                    vad.feed(block)
                if tap is not None:
                    tap(block)

            stream = sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                callback=callback,
            )
            tm["opened"] = time.monotonic()
            stream.start()
            tm["started"] = time.monotonic()
            self._take = (stream, frames, vad)
            threading.Thread(target=_heal_silent_microphone,
                             args=(frames, os.environ.get("PULSE_SOURCE")), daemon=True).start()

    def detach(self):
        """Non-blocking: give up the current take (or None). Safe on the GUI thread."""
        with self.lock:
            take, self._take = self._take, None
            return take

    @staticmethod
    def finish(take):
        """Close a detached take and return its audio, or None if it has none.
        Blocks for hundreds of ms on PipeWire close — call from a worker."""
        return Recorder.finish_take(take)[0]

    @staticmethod
    def finish_take(take):
        """Like finish(), but returns (audio, speech mask). The mask is what the
        streaming voice detector found while recording, or None when the
        transcription has to find the speech itself."""
        if take is None:
            return None, None
        stream, frames, vad = take

        def close():
            try:
                stream.stop()
                stream.close()
            except Exception:
                # A vanished mic must not lose what was already captured.
                log.exception("closing input stream failed")

        # PortAudio's stop() can hang for good when its capture thread gets stuck
        # polling a broken Pulse stream (seen 2026-10-13: the take stayed in
        # "Transcribing" forever). The audio is already in memory, so give the
        # close a few seconds and go on without it; the stream is abandoned.
        closer = threading.Thread(target=close, daemon=True)
        closer.start()
        closer.join(STREAM_CLOSE_TIMEOUT_S)
        if closer.is_alive():
            log.warning("closing the input stream hung for %.0fs; going on with the %d blocks already captured",
                        STREAM_CLOSE_TIMEOUT_S, len(frames))
        frames.closed = True
        frames = list(frames)
        audio = np.concatenate(frames, axis=0) if frames else None
        mask = vad.finish(len(audio) if audio is not None else 0) if vad is not None else None
        return audio, mask

    def stop(self):
        return self.finish(self.detach())


# -- learned word corrections -------------------------------------------------
# "cloud code" -> "Claude Code". The source of truth is CORRECTION_LOG_PATH: every hand
# correction (what the model heard, what the user made of it). The rules are rebuilt from
# that log after each new entry. A candidate replacement (a phrase of 1..MAX_RULE_WORDS words)
# is scored on how often the phrase was changed against how often it appeared at all; the
# sentences where it stayed untouched count against it. It becomes a rule when it was changed
# at least MIN_SUPPORT times and in at least MIN_PRECISION of its appearances. A changed word
# is also tried together with the word before or after it, so "cloud" can stay alone-safe
# while "cloud code" is a rule.
CORRECTIONS_PATH = CONFIG_DIR / "corrections.json"
CORRECTION_LOG_PATH = CONFIG_DIR / "correction-log.jsonl"
MIN_SUPPORT = 1   # one fix is enough; a rule that later misfires on untouched text drops out by precision
MIN_PRECISION = 0.8
MAX_CHANGE_WORDS = 3   # a changed span of up to this many words on each side
MAX_RULE_WORDS = 4


def _load_corrections():
    try:
        d = json.loads(CORRECTIONS_PATH.read_text())
        if d.get("version") == 2:
            return d
    except Exception:
        pass
    return {"version": 2, "rules": {}, "stats": {}, "blocked": []}


def _save_corrections(d):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CORRECTIONS_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False))
    try:
        CORRECTIONS_PATH.chmod(0o600)
    except Exception:
        pass


def log_correction(raw, edited, model=""):
    """Append one hand correction (what the model heard, what the user made of it) to a
    local log. Never written when nothing was changed."""
    if raw == edited or not raw.strip():
        return
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    new = not CORRECTION_LOG_PATH.exists()
    with open(CORRECTION_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": model,
                            "heard": raw, "corrected": edited}, ensure_ascii=False) + "\n")
    if new:
        try:
            CORRECTION_LOG_PATH.chmod(0o600)
        except Exception:
            pass


def _read_log():
    out = []
    try:
        with open(CORRECTION_LOG_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    out.append((e["heard"], e["corrected"]))
                except Exception:
                    pass
    except OSError:
        pass
    return out


def _rule_regex(src):
    return re.compile(r"(?<!\w)" + r"\s+".join(re.escape(w) for w in src.split()) + r"(?!\w)", re.IGNORECASE)


def _apply(text, rules):
    for src in sorted(rules, key=lambda k: -len(k)):
        dst = rules[src]

        def sub(m, dst=dst):
            return dst[:1].upper() + dst[1:] if m.group(0)[:1].isupper() else dst
        text = _rule_regex(src).sub(sub, text)
    return text


def apply_corrections(text):
    """Text with the learned replacements applied (longest phrases first)."""
    return _apply(text, _load_corrections()["rules"])


def _words(text):
    """(display word, comparison word) pairs: punctuation stripped from the ends."""
    out = []
    for w in text.split():
        core_w = w.strip(".,;:!?\"'()[]{}„“”‚‘’»«")
        if core_w:
            out.append((core_w, core_w.lower()))
    return out


def _candidates(a, b):
    """Yield (src words, dst words, is_core) for every span the user replaced in a -> b:
    the span itself (is_core), and the span with the neighbouring word on either side."""
    import difflib
    if a and b and a[0][1] == b[0][1]:
        b = [a[0]] + b[1:]   # a capital letter at the start of the sentence is not a correction
    sm = difflib.SequenceMatcher(None, [w for w, _ in a], [w for w, _ in b], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "replace" or not (1 <= i2 - i1 <= MAX_CHANGE_WORDS and 1 <= j2 - j1 <= MAX_CHANGE_WORDS):
            continue
        if i2 - i1 == 1 and j2 - j1 == 1 and a[i1][1] == b[j1][1]:
            continue   # a lone capital letter (sentence start) is not a recognition error
        for left in (0, 1):
            for right in (0, 1):
                if left and (i1 == 0 or j1 == 0 or a[i1 - 1][0] != b[j1 - 1][0]):
                    continue
                if right and (i2 >= len(a) or j2 >= len(b) or a[i2][0] != b[j2][0]):
                    continue
                src = ([a[i1 - 1][1]] if left else []) + [w for _, w in a[i1:i2]] + ([a[i2][1]] if right else [])
                dst = ([b[j1 - 1][0]] if left else []) + [w for w, _ in b[j1:j2]] + ([b[j2][0]] if right else [])
                if len(src) <= MAX_RULE_WORDS:
                    yield tuple(src), tuple(dst), not (left or right)


_LINE_MARKER = re.compile(r"^[ \t]*[❯›>»$#•*·│|▌▎\-–—]+(?=\s|$)[ \t]*")


def clean_copied(text):
    """Copied text without what a terminal or mail client puts in front of lines (a prompt
    sign, a quote mark, a bullet), with all white space collapsed to single spaces."""
    return " ".join(" ".join(_LINE_MARKER.sub("", line) for line in text.splitlines()).split())


def is_edited_version(text, candidate):
    """Is candidate (e.g. a text just copied) the user's corrected version of text? Three
    independent checks, any one of which accepts it:
      characters: nearly the same letters, a rougher match for a short text ("kit scanner" -> "KittScanner" shares no word);
      words:      nearly the same words, wherever the edit is;
      phrases:    a long shared phrase or an untouched start or end with enough overlap, so a
                  term at either edge may change while the middle stays."""
    import difflib
    a, b = [w for _, w in _words(text)], [w for _, w in _words(candidate)]
    if not a or not b or a == b:
        return False
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    words = sm.ratio()
    letters = difflib.SequenceMatcher(None, "".join(a), "".join(b), autojunk=False).ratio()
    run = max((m.size for m in sm.get_matching_blocks()), default=0)
    anchored = a[0] == b[0] or a[-1] == b[-1]
    # A short text is the changed term itself, so a rougher letter match will do ("kid scammer").
    short = len(a) <= MAX_CHANGE_WORDS and len(b) <= MAX_CHANGE_WORDS
    return (letters >= (0.6 if short else 0.8)
            or words >= 0.85
            or (anchored and words >= 0.5)
            or (run >= 3 and run >= min(len(a), len(b)) / 2))


def rebuild_corrections():
    """Rebuild the rules from the correction log. Returns (added, removed) rule pairs."""
    from collections import Counter
    d = _load_corrections()
    old = dict(d["rules"])
    blocked = {tuple(x) for x in d["blocked"]}
    changed, core, appeared = Counter(), set(), Counter()
    for heard, corrected in _read_log():
        a, b = _words(heard), _words(corrected)
        low = [w for _, w in a]
        for n in range(1, MAX_RULE_WORDS + 1):
            appeared.update(tuple(low[i:i + n]) for i in range(len(low) - n + 1))
        for src, dst, is_core in _candidates(a, b):
            changed[(src, dst)] += 1
            if is_core:
                core.add((src, dst))
    rules, stats = {}, {}
    ranked = sorted(changed.items(), key=lambda kv: (len(kv[0][0]), -kv[1]))
    for (src, dst), n in ranked:
        s_txt, d_txt = " ".join(src), " ".join(dst)
        seen = appeared[src]
        if (src, dst) in core:
            stats[s_txt + "\t" + d_txt] = [n, seen]
        if n < MIN_SUPPORT or n / seen < MIN_PRECISION or [s_txt, d_txt] in d["blocked"]:
            continue
        if s_txt in rules or _apply(s_txt, rules) == d_txt:
            continue   # the src already has a better rule, or shorter rules already do this
        rules[s_txt] = d_txt
        stats[s_txt + "\t" + d_txt] = [n, seen]
    d["rules"], d["stats"] = rules, stats
    _save_corrections(d)
    return ([(k, v) for k, v in rules.items() if old.get(k) != v],
            [(k, v) for k, v in old.items() if rules.get(k) != v])


def hotword_terms(limit=40):
    """The terms to boost in the hotword lab: the right-hand sides of the learned corrections."""
    terms = []
    for dst in _load_corrections()["rules"].values():
        if len(dst) > 2 and dst not in terms:
            terms.append(dst)
    return terms[:limit]


def list_corrections():
    """(rules, pending): lists of (src, dst, times changed, times the phrase appeared).
    Pending ones were changed but do not (yet) qualify as a rule."""
    d = _load_corrections()
    rules, pending = [], []
    for key, (n, seen) in d["stats"].items():
        src, dst = key.split("\t", 1)
        if d["rules"].get(src) == dst:
            rules.append((src, dst, n, seen))
        elif [src, dst] not in d["blocked"] and _apply(src, d["rules"]) != dst:
            pending.append((src, dst, n, seen))
    return sorted(rules), sorted(pending, key=lambda r: (-r[2], r[0]))


def remove_correction(src, dst):
    """Take a pair back for good: it is not learned again from the log."""
    d = _load_corrections()
    if [src, dst] not in d["blocked"]:
        d["blocked"].append([src, dst])
    _save_corrections(d)
    rebuild_corrections()


# Transcribing has no real progress to report (one piece is decoded in one go), so the
# progress bar is an estimate: a fixed start-up cost plus a per-second-of-audio cost
# learned from earlier dictations.
SPEED_PATH = CONFIG_DIR / "transcribe-speed.json"
DEFAULT_S_PER_AUDIO_S = 0.4
TRANSCRIBE_OVERHEAD_S = 0.5


def _s_per_audio_s():
    try:
        v = float(json.loads(SPEED_PATH.read_text())["s_per_audio_s"])
        if 0.02 < v < 10:
            return v
    except Exception:
        pass
    return DEFAULT_S_PER_AUDIO_S


def expected_transcribe_s(audio_s):
    return TRANSCRIBE_OVERHEAD_S + audio_s * _s_per_audio_s()


def record_transcribe_speed(audio_s, took_s):
    if audio_s < 3:
        return   # dominated by the fixed cost
    rate = max(0.0, took_s - TRANSCRIBE_OVERHEAD_S) / audio_s
    new = 0.7 * _s_per_audio_s() + 0.3 * rate
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SPEED_PATH.write_text(json.dumps({"s_per_audio_s": round(new, 4)}))
    except OSError:
        pass


def transcribe(audio, cfg, speech=None, cancel=None):
    import local_stt
    threads = int(cfg.get("local_stt_num_threads", local_stt.DEFAULT_THREADS))
    idle_s = 60 * float(cfg.get("local_stt_idle_minutes", 5))
    text = local_stt.get_recognizer(num_threads=threads, idle_s=idle_s).transcribe(audio, speech, cancel)
    # The model ends every piece with a full stop, even a lone word or number.
    if text.endswith(".") and len(text.split()) == 1:
        text = text[:-1]
    return text
