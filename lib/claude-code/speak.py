#!/usr/bin/env python3
"""Speak Claude's reply with Piper. Reads the full reply on stdin.

Speaks the <spoken>...</spoken> tag if present, else the first sentences.
Detaches itself so the caller returns at once; a new call stops the old one.
"""
import glob, os, re, signal, socket, struct, subprocess, sys, threading, time

HOME = os.path.expanduser("~/.local/share/claude-tts")
PIDFILE = os.path.join(HOME, "speaking.pid")
MUTE = os.path.join(HOME, "muted")
VOLFILE = os.path.join(HOME, "volume")  # percent, 100 = full
MAX_CHARS = 220
BEEP_PAUSE = 0.0  # default seconds of silence between the beep and the speech; /speak pause N overrides it
PAUSEFILE = os.path.join(HOME, "beep_pause")
LENGTH_SCALE = 0.81  # below 1.0 speaks faster

GERMAN_HINTS = {"der", "die", "das", "und", "ist", "nicht", "ich", "ein", "eine", "mit",
                "für", "auf", "zu", "den", "dem", "wir", "sie", "es", "aber", "auch", "wie"}


def volume_arg():
    try:
        pct = max(0, min(100, int(open(VOLFILE).read().strip())))
    except (OSError, ValueError):
        pct = 100
    return f"--volume={pct * 65536 // 100}"


def log(line):
    path = os.path.join(HOME, "speak.log")
    try:
        if os.path.getsize(path) > 20000:
            os.replace(path, path + ".1")
    except OSError:
        pass
    with open(path, "a") as f:
        f.write(time.strftime("%H:%M:%S ") + line + "\n")


def stop_previous():
    try:
        pid = int(open(PIDFILE).read())
        os.killpg(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass


def capturing():
    """True while a program records from a real microphone (dictation does only while
    recording). Monitor sources, i.e. recordings of speaker output, don't count."""
    try:
        run = lambda *a: subprocess.run(["pactl", *a], capture_output=True, text=True, timeout=2).stdout
        monitors = {l.split("\t")[0] for l in run("list", "short", "sources").splitlines()
                    if l.split("\t")[1].endswith(".monitor")}
        return any(l.split("\t")[1] not in monitors
                   for l in run("list", "short", "source-outputs").splitlines() if l.strip())
    except (OSError, subprocess.SubprocessError, IndexError):
        return False


def clean(text):
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " link ", text)
    text = re.sub(r"^\s*[#>*\-|]+\s*", "", text, flags=re.M)
    text = re.sub(r"[*_~#|]+", "", text)
    text = re.sub(r"(?:/[\w.\-~]+){2,}", " ", text)  # file paths
    return re.sub(r"\s+", " ", text).strip()


KINDS = ("yes", "no", "problem", "success", "uploaded", "downloaded", "question", "info", "collaborate")


def parse_reply(reply):
    """Returns (kind, text): the message type and what to say."""
    tag = re.findall(r"<spoken(?:\s+type=[\"']?(\w+)[\"']?)?\s*>(.*?)</spoken>", reply, flags=re.S)
    if tag:
        kind, spoken = tag[-1]
        return (kind if kind in KINDS else "info"), clean(spoken)
    return "info", pick_text(reply)


def pick_text(reply):
    body = clean(reply)
    out = ""
    for s in re.split(r"(?<=[.!?:])\s+", body):
        if out and len(out) + len(s) > MAX_CHARS:
            break
        out += (" " if out else "") + s
        if len(out) >= MAX_CHARS * 0.6:
            break
    return out[:MAX_CHARS].strip()


def voice_for(text):
    words = re.findall(r"[a-zäöüß]+", text.lower())
    de = sum(w in GERMAN_HINTS for w in words)
    if re.search(r"[äöüß]", text.lower()) and de >= 1 or de >= max(3, len(words) // 8):
        return chosen_voice("de", "de_DE-thorsten-medium")
    return chosen_voice("en", default_en())


def beep_pause():
    """Silence between the beep and the speech: gives the user time to start listening after a long think."""
    try:
        return max(0.0, min(10.0, float(open(PAUSEFILE).read().strip())))
    except (OSError, ValueError):
        return BEEP_PAUSE


SANO_PY = os.path.join(HOME, "sano-venv", "bin", "python")
SANO_SOCK = os.path.join(HOME, "sano.sock")


def sano_voices():
    """sanoTTS voices offered in /speak voice, stored as "sano-heart" etc.; empty unless sano-venv exists."""
    return ["sano-heart", "sano-amy"] if os.path.exists(SANO_PY) else []


def default_en():
    """English voice when none was picked: heart (fast, fits the machine); Piper's alan if sanoTTS is not installed."""
    return "sano-heart" if sano_voices() else "en_GB-alan-medium"


def sano_connect():
    """A connection to the resident sanoTTS server, starting it first if it is not running (first TTS
    call; it exits by itself when idle and RAM is short). None if it does not come up in time."""
    deadline = time.time() + 30
    started = False
    while time.time() < deadline:
        s = socket.socket(socket.AF_UNIX)
        try:
            s.connect(SANO_SOCK)
            return s
        except OSError:
            s.close()
        if not started:
            started = True
            flag = SANO_SOCK + ".starting"
            if not (os.path.exists(flag) and time.time() - os.path.getmtime(flag) < 60):
                open(flag, "w").close()
                subprocess.Popen([SANO_PY, os.path.join(HOME, "synth_sano.py"), "--serve", SANO_SOCK],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        time.sleep(0.15)
    log("sano server did not start; using Piper")
    return None


def installed_voices():
    return sorted(os.path.basename(f)[:-5] for f in glob.glob(os.path.join(HOME, "*.onnx")))


def chosen_voice(lang, default):
    """The voice picked with /speak voice for this language, if it is still installed."""
    try:
        name = open(os.path.join(HOME, "voice_" + lang)).read().strip()
    except OSError:
        return default
    return name if name in installed_voices() + sano_voices() else default


def set_voice(query):
    """Lists the installed voices, or picks one by short name (alan, ryan, thorsten...)."""
    voices = installed_voices() + ["en_SanoTTS-" + v[5:] for v in sano_voices()]
    lang_of = lambda v: v[:2]
    short = lambda v: v.split("-")[1]
    if not query:
        for lang, default in (("en", default_en()), ("de", "de_DE-thorsten-medium")):
            now = chosen_voice(lang, default).replace("sano-", "en_SanoTTS-")
            print(f"{lang}: " + ", ".join(short(v) + (" (current)" if v == now else "") for v in voices if lang_of(v) == lang))
        return
    hits = [v for v in voices if short(v) == query.lower()] or [v for v in voices if query.lower() in v.lower()]
    if len(hits) != 1:
        print(f"unknown voice '{query}'; try /speak voice"); return
    open(os.path.join(HOME, "voice_" + lang_of(hits[0])), "w").write("sano-" + short(hits[0]) if "SanoTTS" in hits[0] else hits[0])
    try:
        os.remove(MUTE)   # picking a voice means the user wants to hear it
    except OSError:
        pass
    print(f"{lang_of(hits[0])} voice {short(hits[0])}")


SENTENCE_SPLIT = re.compile(r"(?<=[.!?:])\s+")
SAFETY = 1.15  # assume synthesis may be this much slower than measured so far


def can_start(frames, chars, is_done):
    """True when playback can run through without a gap. frames: (pcm, audio_s, synth_s) received
    so far; chars: characters per sentence. Every pending sentence must be ready by the time
    the audio before it has played."""
    if is_done:
        return True
    n = len(frames)
    if n == 0:
        return False
    done_chars = max(1, sum(chars[:n]))
    buffered = sum(f[1] for f in frames)
    synth_per_char = sum(f[2] for f in frames) / done_chars * SAFETY
    audio_per_char = buffered / done_chars
    wait, playable = 0.0, buffered
    for c in chars[n:]:
        wait += c * synth_per_char
        if wait > playable:
            return False
        playable += c * audio_per_char
    return True


class Synth:
    """The synthesizer feeding play_reply: stdout to read frames from, kill() to give up."""
    def __init__(self, voice, sentences):
        payload = ("\n".join(sentences) + "\n").encode()
        self.sock = sano_connect() if voice.startswith("sano-") else None
        if self.sock:
            self.sock.sendall(voice[5:].encode() + b"\n" + payload)
            self.sock.shutdown(socket.SHUT_WR)
            self.stdout = self.sock.makefile("rb")
            log("synth: sanoTTS " + voice[5:] + " (resident)")
        else:
            model = os.path.join(HOME, ("en_GB-alan-medium" if voice.startswith("sano-") else voice) + ".onnx")
            self.proc = subprocess.Popen([os.path.join(HOME, "venv/bin/python"), os.path.join(HOME, "synth.py"),
                                          model, str(LENGTH_SCALE)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.proc.stdin.write(payload)
            self.proc.stdin.close()
            self.stdout = self.proc.stdout
            log("synth: Piper")

    def kill(self):
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.sock.close()
        elif self.proc.poll() is None:
            self.proc.kill()


def play_reply(kind, text):
    """Runs in the detached child: earcon at once, then speech, starting as soon as it can run unbroken."""
    t0 = time.time()
    sentences = [x for x in SENTENCE_SPLIT.split(text) if x.strip()]
    chars = [len(x) for x in sentences]
    synth = Synth(voice_for(text), sentences)

    frames, state, cond = [], {"rate": 22050, "done": False}, threading.Condition()

    def read_exact(n):
        buf = b""
        while len(buf) < n:
            piece = synth.stdout.read(n - len(buf))
            if not piece:
                return None
            buf += piece
        return buf

    def reader():
        head = read_exact(4)
        if head:
            state["rate"] = struct.unpack("<I", head)[0]
            while True:
                head = read_exact(8)
                if head is None:
                    break
                size, took = struct.unpack("<If", head)
                pcm = read_exact(size)
                if pcm is None:
                    break
                with cond:
                    frames.append((pcm, size / 2 / state["rate"], took))
                    cond.notify_all()
        with cond:
            state["done"] = True
            cond.notify_all()

    threading.Thread(target=reader, daemon=True).start()

    def abort():
        synth.kill()

    while time.time() - t0 < 90:  # the limit is only a safety net
        with cond:
            if can_start(frames, chars, state["done"]):
                break
            cond.wait(0.1)
        if capturing():
            abort()
            return
    path = os.path.join(HOME, "sounds", kind + ".wav")
    if os.path.exists(path):  # the beep comes just before the speech, not while Piper is still working
        done = subprocess.run(["paplay", volume_arg(), path], capture_output=True, text=True)
        log(f"earcon {kind}: rc={done.returncode} {done.stderr.strip()}")
        time.sleep(beep_pause())
    started = time.time() - t0

    play = subprocess.Popen(["paplay", volume_arg(), "--raw", "--format=s16le", f"--rate={state['rate']}", "--channels=1"],
                            stdin=subprocess.PIPE)

    def feeder():
        i = 0
        while True:
            with cond:
                while i >= len(frames) and not state["done"]:
                    log(f"starved: waiting for sentence {i + 1}")
                    cond.wait(0.2)
                if i >= len(frames):
                    break
                pcm = frames[i][0]
            i += 1
            try:
                play.stdin.write(pcm)
                play.stdin.flush()
            except (BrokenPipeError, ValueError):
                return
        try:
            play.stdin.close()
        except OSError:
            pass

    threading.Thread(target=feeder, daemon=True).start()
    with cond:
        log(f"speech starts after {started:.1f}s with {len(frames)}/{len(sentences)} sentences ready")
    while play.poll() is None:
        if capturing():
            play.kill()
            abort()
            break
        time.sleep(0.25)
    synth.kill()


def main():
    if "--stop" in sys.argv:
        stop_previous()
        return
    if "--volume" in sys.argv:
        i = sys.argv.index("--volume")
        try:
            pct = max(0, min(100, int(sys.argv[i + 1])))
        except (IndexError, ValueError):
            print("usage: --volume 0-100"); return
        open(VOLFILE, "w").write(str(pct)); print(f"volume {pct}%")
        return
    if "--pause" in sys.argv:
        i = sys.argv.index("--pause")
        if i + 1 >= len(sys.argv):
            print(f"pause {beep_pause():g} s (default {BEEP_PAUSE:g})"); return
        try:
            sec = max(0.0, min(10.0, float(sys.argv[i + 1].replace(",", ".").rstrip("s"))))
        except ValueError:
            print("usage: /speak pause 0-10 (seconds between the beep and the speech)"); return
        open(PAUSEFILE, "w").write(f"{sec:g}"); print(f"pause {sec:g} s")
        return
    if "--voice" in sys.argv:
        i = sys.argv.index("--voice")
        set_voice(" ".join(sys.argv[i + 1:]).strip())
        return
    if "--toggle" in sys.argv:
        if os.path.exists(MUTE):
            os.remove(MUTE); print("on")
        else:
            open(MUTE, "w").close(); stop_previous(); print("off")
        return
    if os.path.exists(MUTE):
        return
    kind, text = parse_reply(sys.stdin.read())
    if not text or capturing():
        return
    stop_previous()
    if os.fork():
        return
    os.setsid()
    # dup2, not close+open: Python's own fds are non-inheritable, which left paplay without stdio
    dn_r, dn_w = os.open(os.devnull, os.O_RDONLY), os.open(os.devnull, os.O_WRONLY)
    os.dup2(dn_r, 0); os.dup2(dn_w, 1); os.dup2(dn_w, 2)
    open(PIDFILE, "w").write(str(os.getpid()))
    play_reply(kind, text)


if __name__ == "__main__":
    main()
