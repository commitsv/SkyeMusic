"""Control-socket client: talk to the tune daemon, auto-starting it on demand."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from .paths import CTRL_SOCK, LOCK_FILE, LOG_FILE, MPV_SOCK

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# The daemon writes its pid next to the lock. Without it a daemon that grabbed
# the lock but stopped serving (socket swapped out from under it) is
# unreclaimable: every client sees "lock held" and refuses to ever recover.
PID_FILE = LOCK_FILE.with_suffix(".pid")


class TuneError(Exception):
    pass


_REPLY_TIMEOUT = 75.0   # cold yt-dlp lookups can take well over 30s
_CONNECT_TIMEOUT = 1.0  # nobody home should feel instant, not slow
_START_BUDGET = 8.0     # cold start (mpv + control socket)
_POLL = 0.05             # a warm daemon is reachable within a poll or two

# Commands that only read state. Auto-starting a whole daemon (mpv included)
# to answer "what's playing?" is the wrong trade, so these fail fast instead.
_READONLY_VERBS = frozenset({
    "status", "info", "history", "stats", "recents", "list", "queue",
    "lyrics", "art", "fav", "favs", "bookmark", "bookmarks", "wrapped",
    "share", "remote", "device", "downloads", "playlist", "mood-list",
})
_NEVER_START_VERBS = frozenset({"quit", "quit-daemon"})


def _connect(verb: str, arg: object, timeout: float = _CONNECT_TIMEOUT) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(str(CTRL_SOCK))
        s.settimeout(_REPLY_TIMEOUT)
        s.sendall((json.dumps({"verb": verb, "arg": arg}) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise ConnectionError("daemon closed the connection without a reply")
        return json.loads(buf.split(b"\n", 1)[0])
    except TimeoutError:
        raise TuneError(f"daemon timed out on '{verb}' (still working)") from None
    finally:
        s.close()


def _daemon_running() -> bool:
    """True if a daemon holds the single-instance lock."""
    try:
        # Make sure the config dir exists first: a missing dir used to look
        # like "lock busy", so the very first command on a fresh machine
        # would never auto-start the daemon.
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOCK_FILE, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False  # we acquired it, so no daemon holds it
    except OSError:
        return True


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def _recorded_pid() -> int | None:
    """Pid the current lock holder claims to be, if it is still alive."""
    try:
        pid = int(PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and _pid_alive(pid) else None


def _is_tune_daemon(pid: int) -> bool:
    """Guard before signalling anything: confirm the pid really is our daemon.

    Never signal a process we cannot positively identify, even if the pidfile
    claims it.
    """
    try:
        out = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True, text=True, timeout=3.0,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "tune" in out and "daemon" in out


def _unlink_socket() -> None:
    try:
        if os.path.exists(CTRL_SOCK):
            os.unlink(CTRL_SOCK)
    except OSError:
        pass


def _pid_holding(path) -> int | None:
    """Pid holding `path` open, via a single targeted lsof.

    `lsof -t <path>` is expensive (it walks the process table) but it is the
    authority on who owns a file. An earlier attempt to batch several paths into
    one call measured *slower*, because attributing bare pids back to paths
    needs a per-pid probe anyway -- so keep it one path, one call.
    """
    try:
        out = subprocess.run(["lsof", "-t", str(path)],
                             capture_output=True, text=True, timeout=5.0).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.split():
        try:
            pid = int(line)
        except ValueError:
            continue
        if pid != os.getpid():
            return pid
    return None


def _lock_holder_pid() -> int | None:
    """Pid holding the single-instance lock.

    The pidfile is the cheap path, but it only exists for daemons started after
    it was introduced -- and a daemon can lose it. lsof is what makes an
    already-wedged daemon recoverable instead of permanently unreclaimable.
    """
    return _recorded_pid() or _pid_holding(LOCK_FILE)


def _terminate(pid: int) -> None:
    """SIGTERM then SIGKILL a pid we have already positively identified as ours."""
    for sig, grace in ((signal.SIGTERM, 1.5), (signal.SIGKILL, 1.0)):
        try:
            os.kill(pid, sig)
        except OSError:
            return
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.05)


def _clear_dead_socket() -> None:
    """Reclaim a control socket that nothing is listening on.

    A bound-and-listening Unix socket never refuses a connection, so a refused
    connect is proof the path is stale. Crucially we only unlink *after* that
    proof -- the old code unlinked on a failed connect while a live daemon could
    still be listening, which silently orphaned a healthy daemon and wedged the
    lock for good.
    """
    _unlink_socket()
    pid = _lock_holder_pid()
    if not (pid and _is_tune_daemon(pid)):
        return
    # The lock holder is alive but not serving: it can never be reached, so
    # release it rather than leaving every future command to time out.
    _terminate(pid)
    try:
        PID_FILE.unlink()
    except OSError:
        pass
    _unlink_socket()
    # A daemon we had to SIGKILL never got to quit its player, so mpv is
    # orphaned and keeps the audio device (and the mpv socket) held open.
    mpv_pid = _pid_holding(MPV_SOCK)
    if mpv_pid and _pid_alive(mpv_pid):
        _terminate(mpv_pid)


def start_daemon() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    log_out = open(LOG_FILE, "a")
    env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT)}
    subprocess.Popen(
        [sys.executable, "-m", "tune", "daemon"],
        stdin=subprocess.DEVNULL,
        stdout=log_out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=env,
    )


def _wait_for_daemon(verb: str, arg: object) -> dict | None:
    """Poll for a daemon to come up, then run the command. None if it never does."""
    deadline = time.monotonic() + _START_BUDGET
    while time.monotonic() < deadline:
        try:
            return _connect(verb, arg)
        except TuneError:
            raise  # it has the command; retrying would duplicate it
        except (OSError, ValueError):
            time.sleep(_POLL)
    return None


def send_cmd(verb: str, arg: object = "") -> dict:
    """Send one command and return the daemon's JSON response.

    Fast path: connect straight to a healthy daemon. Otherwise recover once --
    clear a provably-dead socket, reclaim a wedged lock holder -- and then start
    a fresh daemon if this verb actually needs one. Read-only verbs report
    "daemon not running" immediately instead of paying a startup.
    """
    try:
        return _connect(verb, arg)
    except TuneError:
        raise  # the daemon has the command; don't duplicate it
    except (OSError, ValueError) as first_err:
        last = first_err

    if verb in _NEVER_START_VERBS:
        return {"ok": True, "data": {"quit": True}}

    # A refused connect means the path is stale, so reclaiming is safe.
    _clear_dead_socket()

    if verb in _READONLY_VERBS and not _daemon_running():
        return {"ok": False, "error": "daemon not running"}

    start_daemon()
    res = _wait_for_daemon(verb, arg)
    if res is not None:
        return res
    raise TuneError(f"could not reach tune daemon: {last}")


def ensure_daemon() -> None:
    """Ensure the daemon is reachable. Auto-starts it if needed."""
    try:
        if _connect("ping", "").get("ok"):
            return
    except TuneError:
        raise
    except (OSError, ValueError):
        pass

    _clear_dead_socket()
    if _daemon_running():
        # Someone holds the lock. If it is serving, a ping will now succeed;
        # if it is wedged we already tried to reclaim it above.
        res = _wait_for_daemon("ping", "")
        if res is not None and res.get("ok"):
            return
    start_daemon()
    _wait_for_daemon("ping", "")

