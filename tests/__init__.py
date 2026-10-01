"""Test package bootstrap — establishes runtime isolation before anything else.

`XDG_CONFIG_HOME` and `TMPDIR` are process-global and are read by `tune.queue`
**at import time**. Whichever test module happens to import `tune` first
therefore decides whether the whole suite runs against an isolated temp root or
against the developer's real `~/.config/tune` and live control socket.

That is not hypothetical: with `tests` being a bare namespace package, running
`test_tui` (which imported `tune` without isolation) alongside `test_config` in
one process made the suite read the real user config, and made daemon-spawning
helpers bind the real control socket -- orphaning a live daemon and wedging the
real lock, after which every `skye`/`tune` command hung for 8s.

Importing this package runs this file first, so isolation is now guaranteed by
construction rather than by remembering to import `_env` in each module.
"""

import atexit
import os
import shutil
import signal
import subprocess
import tempfile
import time

ROOT = tempfile.mkdtemp(prefix="tune-test-")
XDG = os.path.join(ROOT, "xdg")
TMP = os.path.join(ROOT, "tmp")

os.environ["XDG_CONFIG_HOME"] = XDG
os.environ["TMPDIR"] = TMP
os.makedirs(XDG, exist_ok=True)
os.makedirs(TMP, exist_ok=True)


def _reap_processes() -> None:
    """Kill anything the suite left running inside our temp root.

    Daemons are spawned with start_new_session=True so they outlive the client
    that started them -- correct in production, wrong in tests. They used to
    accumulate (a daemon plus an mpv per run) until the machine was littered
    with orphans. ROOT is a unique mkdtemp path, so matching it identifies
    exactly this run's leftovers and nothing else.

    Two wrinkles worth keeping in mind:
      * a daemon's *command line* is only `python -m tune daemon`; the temp root
        reaches it through its environment, so we must inspect env, not argv;
      * `ps eww -e -o command=` does not append the environment when formatting
        a whole table -- it only does so for a single `-p` query. So we
        enumerate candidate pids first, then screen each one individually.
    """
    for pid in _leftover_pids():
        _kill(pid)
    # A daemon spawns its mpv as a child, so killing the daemon can reveal an
    # mpv that was not running yet on the first sweep. Re-enumerate once.
    for pid in _leftover_pids():
        _kill(pid)


def _leftover_pids() -> list:
    """Pids of tune daemons / mpv processes that belong to this run's temp root."""
    found = []
    probes = (["pgrep", "-f", "tune daemon"], ["pgrep", "-x", "mpv"])
    for cmd in probes:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0)
            found += [int(x) for x in r.stdout.split()]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    keep = []
    for pid in found:
        if pid == os.getpid():
            continue
        try:
            info = subprocess.run(["ps", "eww", "-p", str(pid)],
                                  capture_output=True, text=True, timeout=5.0).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if ROOT in info:
            keep.append(pid)
    return keep


def _kill(pid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except OSError:
            return
        for _ in range(20):
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.05)


def clean() -> None:
    """Reset isolated state between tests so no module leaks into another."""
    for d in (XDG, TMP):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)


atexit.register(_reap_processes)
atexit.register(shutil.rmtree, ROOT, True)
