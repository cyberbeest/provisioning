#!/usr/bin/env python3
"""sanoTTS helper, run with sano-venv's python.

  synth_sano.py VOICE             one-shot: sentences on stdin
  synth_sano.py --serve SOCKET    resident server, started by speak.py on the first TTS call

Frames go to stdout / the connection: the sample rate (u32), then per sentence a frame: byte count
(u32), seconds spent synthesizing (f32), raw s16le PCM. A server request is the voice name on the
first line, then one sentence per line, then EOF (shutdown of the write side).

Unloading works like Dictate's: the server announces itself in $XDG_RUNTIME_DIR/cyberbeest/unloadable/
(the panel's memory tank lists it), exits after IDLE_S without a request when available RAM is below
the shared low-ram-mb threshold (rechecked every RECHECK_S), and exits at once on SIGTERM/SIGUSR1.
"""
import os, signal, socket, struct, sys, threading, time
from pathlib import Path

try:
    import ctypes
    ctypes.CDLL(None).prctl(15, b"claude-voice", 0, 0, 0)   # shows up as "claude-voice" in the panel's CPU list
except (OSError, AttributeError):
    pass

import numpy as np
from sanotts import Synthesizer

IDLE_S = float(os.environ.get("SANO_IDLE_S", 300))
RECHECK_S = float(os.environ.get("SANO_RECHECK_S", 60))
LOW_RAM_FILE = Path.home() / ".config" / "cyberbeest" / "low-ram-mb"   # shared by all Cyberbeest programs
KEEP_LOADED_MIN_AVAILABLE_MB = 2000
UNLOADABLE = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "cyberbeest" / "unloadable" / "speak-voice"


def synth_frames(synth, sentences, write):
    write(struct.pack("<I", synth.sample_rate))
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        started = time.time()
        audio = np.concatenate(list(synth.synthesize_stream(sentence)) or [np.zeros(0, np.float32)])
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
        write(struct.pack("<If", len(pcm), time.time() - started) + pcm)


def one_shot(voice):
    out = sys.stdout.buffer
    def write(b):
        out.write(b)
        out.flush()
    synth_frames(Synthesizer(voice), (l for l in sys.stdin), write)


def ram_comfortable():
    try:
        need = max(0, int(LOW_RAM_FILE.read_text().strip()))
    except (OSError, ValueError):
        need = KEEP_LOADED_MIN_AVAILABLE_MB
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024 >= need
    except (OSError, ValueError, IndexError):
        pass
    return False   # cannot tell: plain idle timeout


def rss_kib():
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def serve(path):
    baseline = rss_kib()   # numpy + sanotts imported, no voice loaded: what the panel subtracts
    if os.path.exists(path):
        os.remove(path)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    os.chmod(path, 0o600)
    srv.listen(4)
    srv.settimeout(5)
    try:
        UNLOADABLE.parent.mkdir(parents=True, exist_ok=True)
        tmp = UNLOADABLE.with_name(".speak-voice.tmp")
        tmp.write_text(f"{os.getpid()}\tSpoken-replies voice\t{baseline}\n")
        tmp.replace(UNLOADABLE)
    except OSError:
        pass

    def quit_now(*_):
        try:
            UNLOADABLE.unlink()
        except OSError:
            pass
        try:
            os.remove(path)
        except OSError:
            pass
        os._exit(0)
    signal.signal(signal.SIGTERM, quit_now)
    signal.signal(signal.SIGUSR1, quit_now)

    state = {"voices": {}, "last": time.monotonic(), "busy": 0}
    lock = threading.Lock()      # one synthesis at a time on the 2 cores
    count = threading.Lock()

    def handle(conn):
        with count:
            state["busy"] += 1
        try:
            f = conn.makefile("rb")
            voice = f.readline().decode().strip()
            sentences = [l.decode() for l in f]   # until the client shuts down its write side
            with lock:
                if voice not in state["voices"]:
                    state["voices"] = {voice: Synthesizer(voice)}   # keeps only the current voice
                synth = state["voices"][voice]
                synth_frames(synth, sentences, conn.sendall)
        except (OSError, ValueError):
            pass   # client gone: it was stopped (new prompt) or killed
        finally:
            conn.close()
            with count:
                state["busy"] -= 1
                state["last"] = time.monotonic()

    next_check = 0.0
    while True:
        try:
            conn, _ = srv.accept()
            threading.Thread(target=handle, args=(conn,), daemon=True).start()
            continue
        except socket.timeout:
            pass
        now = time.monotonic()
        if state["busy"] == 0 and now - state["last"] >= IDLE_S and now >= next_check:
            if not ram_comfortable():
                quit_now()
            next_check = now + RECHECK_S


if __name__ == "__main__":
    if sys.argv[1] == "--serve":
        serve(sys.argv[2])
    else:
        one_shot(sys.argv[1])
