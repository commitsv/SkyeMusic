"""Shared runtime paths for tune.

Split out of `queue.py` so that path lookups do not drag in the queue's data
model. `queue` needs `dataclasses`, which imports `inspect` -- together roughly
45ms of startup. The CLI and the control-socket client only ever wanted the
paths, so importing them from here keeps a `skye status` off that chain
entirely. `queue` re-exports everything here, so existing
`from .queue import CONFIG_DIR, ...` call sites keep working unchanged.
"""

from __future__ import annotations

import os
from pathlib import Path

_HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", _HOME / ".config")) / "tune"
QUEUE_FILE = CONFIG_DIR / "queue.json"
LOCK_FILE = CONFIG_DIR / "daemon.lock"
LOG_FILE = CONFIG_DIR / "tune.log"
PLAYLIST_DIR = CONFIG_DIR / "playlists"
FAVORITES_FILE = CONFIG_DIR / "favorites.json"
HISTORY_FILE = CONFIG_DIR / "history.json"
BOOKMARKS_FILE = CONFIG_DIR / "bookmarks.json"
DOWNLOADS_DIR = CONFIG_DIR / "downloads"
DOWNLOADS_INDEX = DOWNLOADS_DIR / "index.json"

# Sockets live in $TMPDIR, which is per-user on macOS.
_SOCK_DIR = Path(os.environ.get("TMPDIR", "/tmp"))
CTRL_SOCK = _SOCK_DIR / "tune-ctrl.sock"
MPV_SOCK = _SOCK_DIR / "tune-mpv.sock"
