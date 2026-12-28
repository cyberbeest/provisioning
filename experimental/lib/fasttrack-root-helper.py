#!/usr/bin/env python3
"""Fast Track's root helper: started once per login with sudo (by run-gui.py),
then runs provisioning scripts for Fast Track update runs without asking again.
No password is kept anywhere.

Anything running as the user who started it can ask it to run a provisioning
script of this checkout as root. It exits when Fast Track is stopped or that
login session ends (once no script is running).

Usage (as root): fasttrack-root-helper.py <login session id>
Returns as soon as the socket is ready, leaving the helper in the background.
"""
import json
import os
import pwd
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
SCRIPT_RE = re.compile(r"[0-9]{2}[a-z]?-[A-Za-z0-9._-]+\.sh")
# The override is for testing without root; a root helper ignores it.
TEST_DIR = os.environ.get("CYBERBEEST_FASTTRACK_TEST_DIR") if os.geteuid() else None
RUN_DIR = TEST_DIR or "/run/cyberbeest-fasttrack"


def socket_path(uid):
    return os.path.join(RUN_DIR, f"{uid}.sock")


def session_alive(session):
    if TEST_DIR:
        return True
    result = subprocess.run(["loginctl", "show-session", session, "-p", "State", "--value"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return result.returncode == 0 and result.stdout.strip() in ("online", "active")


def descendants(root):
    children = {}
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{entry}/stat") as f:
                line = f.read()
            end = line.rindex(")")
            children.setdefault(int(line[end + 2:].split()[1]), []).append(
                (int(entry), line[line.index("(") + 1:end]))
        except (OSError, ValueError, IndexError):
            continue
    stack = [root]
    while stack:
        for pid, comm in children.get(stack.pop(), []):
            stack.append(pid)
            yield pid, comm


class Helper:
    def __init__(self, uid, session):
        self.uid = uid
        self.session = session
        self.enabled = os.path.join(pwd.getpwuid(uid).pw_dir,
                                    ".local/state/cyberbeest-fasttrack/enabled")
        self.run_lock = threading.Lock()  # one script at a time

    def wanted(self):
        return os.path.exists(self.enabled) and session_alive(self.session)

    def handle(self, conn):
        with conn:
            creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            if struct.unpack("3i", creds)[1] != self.uid or not self.wanted():
                return
            try:
                request = json.loads(conn.makefile("r").readline())
            except ValueError:
                return
            if request.get("abort_download"):
                killed = 0
                for pid, comm in descendants(os.getpid()):
                    if comm in ("curl", "wget"):
                        try:
                            os.kill(pid, signal.SIGTERM)
                            killed += 1
                        except ProcessLookupError:
                            pass
                self.send(conn, {"killed": killed})
                return
            script = request.get("script", "")
            if not (isinstance(script, str) and SCRIPT_RE.fullmatch(script)
                    and os.path.isfile(os.path.join(REPO, script))):
                return
            with self.run_lock:
                self.run(conn, script)

    @staticmethod
    def send(conn, message):
        try:
            conn.sendall((json.dumps(message) + "\n").encode())
        except OSError:
            pass  # window closed; let the script finish anyway

    def run(self, conn, script):
        proc = subprocess.Popen(
            ["bash", script], cwd=REPO, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1,
            start_new_session=True,
        )
        for line in proc.stdout:
            self.send(conn, {"line": line})
        self.send(conn, {"exit": proc.wait()})


def serve(helper, server):
    server.settimeout(5)
    threads = []
    while True:
        threads = [t for t in threads if t.is_alive()]
        if not threads and not helper.wanted():
            break
        try:
            conn, _ = server.accept()
        except TimeoutError:
            continue
        conn.settimeout(None)
        thread = threading.Thread(target=helper.handle, args=(conn,))
        thread.start()
        threads.append(thread)
    os.remove(socket_path(helper.uid))


def main():
    uid = int(os.environ.get("SUDO_UID") or os.getuid())
    helper = Helper(uid, sys.argv[1])
    if not helper.wanted():
        sys.exit("fast track is off, or no such login session")
    os.makedirs(RUN_DIR, mode=0o755, exist_ok=True)
    path = socket_path(uid)
    if os.path.exists(path):
        os.remove(path)
    server = socket.socket(socket.AF_UNIX)
    old_umask = os.umask(0o177)
    server.bind(path)
    os.umask(old_umask)
    os.chown(path, uid, -1)
    server.listen()
    if os.fork():
        return
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    serve(helper, server)


if __name__ == "__main__":
    main()
