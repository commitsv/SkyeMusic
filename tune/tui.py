"""Full-screen TUI for tune (curses).

A thin client: polls `status` every ~0.25s and sends key commands. Modes:

- **NOW** — now-playing header, progress bar, queue, transport keys.
- **SEARCH** — press `/` to search YouTube from inside the UI; pick a result
  to play or add to the queue.
- **THEME** — press `t` to browse and apply color themes live.

Quitting the TUI (q / Esc in NOW mode) stops playback; the daemon stays alive
so re-opening tune is instant.
"""

from __future__ import annotations

import curses
import json
import math
import sys
import termios
import threading
import time
import tty
import unicodedata

from .client import send_cmd

_STATE_MARK = {"playing": "⚔", "paused": "🗡", "loading": "⚡", "idle": "·"}
_STATE_KAOMOJI = {
    "playing": "TOTAL FOCUS",
    "paused": "SHEATHED",
    "loading": "TRAINING",
    "idle": "STANDBY",
}
_BREATHING_TECHNIQUES = [
    "WATER BREATHING I",
    "SUN BREATHING XIII",
    "THUNDER BREATHING",
    "FLAME BREATHING I",
    "BEAST BREATHING I",
]


_REPEAT_ORDER = ["off", "all", "one"]
_AMP_BLOCKS   = "▁▂▃▄▅▆▇█"


# Glyph widths are a fixed, tiny set in practice, but the visualizer redraws
# tens of thousands of characters a second, and each `_char_width` call was
# doing two `unicodedata` lookups. Memoising turns the hot path into a dict
# hit; `_WIDTH_MEMO` is bounded so a hostile or unusual string cannot grow it
# without limit.
_WIDTH_MEMO: dict = {}


def _char_width(ch: str) -> int:
    """Return terminal column display width for a single unicode character."""
    w = _WIDTH_MEMO.get(ch)
    if w is not None:
        return w
    cp = ord(ch)
    if cp < 32 or (0x7F <= cp < 0xA0):
        w = 0
    else:
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me", "Cf"):
            w = 0
        else:
            w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    if len(_WIDTH_MEMO) < 4096:
        _WIDTH_MEMO[ch] = w
    return w


def _display_width(s: str) -> int:
    """Calculate exact visual terminal display width of a string in columns."""
    return sum(_char_width(ch) for ch in s)


def _truncate_to_width(s: str, max_w: int) -> str:
    """Truncate text so its visual terminal display width does not exceed max_w.

    The fast path matters: the visualizer pushes one string per attribute run
    per row, and re-measuring a string that provably fits used to cost more
    than drawing it.
    """
    if max_w <= 0:
        return ""
    if max_w >= len(s) and s.isascii():
        return s
    cur_w = 0
    res = []
    for ch in s:
        w = _char_width(ch)
        if cur_w + w > max_w:
            break
        cur_w += w
        res.append(ch)
    return "".join(res)


def _pad_to_width(text: str, target_w: int) -> str:
    """Truncate or right-pad text so its visual terminal display width equals target_w."""
    t = _truncate_to_width(text, target_w)
    tw = _display_width(t)
    return t + (" " * max(0, target_w - tw))
# ── Visualizer layout constants ──────────────────────────────────────────────
_VIZ_ROWS  = 5   # number of rows the spectrum occupies (rows 4 … 4+VIZ_ROWS-1)
_VIZ_ROW   = 4   # first row of the visualizer
_SEP_ROW   = _VIZ_ROW + _VIZ_ROWS      # QUEUE separator row  (= 9)
_QUEUE_ROW = _SEP_ROW + 1              # queue list starts here (= 10)
# Palette per theme: (header, current-track, accent, error, title, list).
# `list` colors body text (queue / search / lyrics / help). Error stays red in
# most themes because red is a semantic color.
_THEMES = {
    "default":        (curses.COLOR_GREEN, curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_CYAN),
    "tanjiro":       (curses.COLOR_GREEN, curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_CYAN),
    "rengoku":       (curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_WHITE),
    "zenitsu":       (curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_WHITE),
    "giyuu":         (curses.COLOR_BLUE, curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_BLUE, curses.COLOR_WHITE),
    "akaza":         (curses.COLOR_MAGENTA, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_WHITE),
    "mono":          (curses.COLOR_WHITE, curses.COLOR_WHITE, curses.COLOR_WHITE, curses.COLOR_WHITE, curses.COLOR_WHITE, curses.COLOR_WHITE),
    # A–Z
    "amber":       (curses.COLOR_YELLOW, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_YELLOW),
    "blue":        (curses.COLOR_BLUE, curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_WHITE),
    "candy":       (curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_YELLOW),
    "dracula":     (curses.COLOR_MAGENTA, curses.COLOR_GREEN, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_CYAN),
    "emerald":     (curses.COLOR_GREEN, curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_WHITE),
    "forest":      (curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_GREEN),
    "grape":       (curses.COLOR_MAGENTA, curses.COLOR_GREEN, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_CYAN),
    "honey":       (curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_YELLOW),
    "ice":         (curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_BLUE, curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_CYAN),
    "jungle":      (curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_GREEN),
    "krypton":     (curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_GREEN),
    "lavender":    (curses.COLOR_MAGENTA, curses.COLOR_WHITE, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_CYAN),
    "midnight":    (curses.COLOR_BLUE, curses.COLOR_WHITE, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_BLUE, curses.COLOR_CYAN),
    "ninja":       (curses.COLOR_WHITE, curses.COLOR_GREEN, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_WHITE),
    "ocean":       (curses.COLOR_BLUE, curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_WHITE),
    "plum":        (curses.COLOR_MAGENTA, curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_CYAN),
    "quantum":     (curses.COLOR_CYAN, curses.COLOR_MAGENTA, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_CYAN),
    "rose":        (curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_RED, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_WHITE),
    "sunset":      (curses.COLOR_MAGENTA, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_WHITE),
    "tokyo":       (curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_WHITE),
    "ultraviolet": (curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_WHITE),
    "violet":      (curses.COLOR_MAGENTA, curses.COLOR_YELLOW, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_CYAN),
    "watermelon":  (curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_MAGENTA, curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_GREEN),
    "xray":        (curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_MAGENTA, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_CYAN),
    "yellow":      (curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_YELLOW),
    "zen":         (curses.COLOR_GREEN, curses.COLOR_WHITE, curses.COLOR_CYAN, curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_GREEN),
}


def _load_theme() -> str:
    try:
        from .config import Config  # honors XDG_CONFIG_HOME like the rest of the app
        theme = Config().get("theme", "default")
        return theme if theme in _THEMES else "default"
    except Exception:
        return "default"


def _apply_theme(name: str, stdscr=None) -> None:
    """(Re)initialize the color pairs for a theme. Safe to call any time, so
    the whole screen re-themes live while the user browses the picker."""
    colors = _THEMES.get(name, _THEMES["default"])
    if not curses.has_colors():
        return
    header, current, accent, error, title, list_col = colors
    curses.init_pair(1, header, -1)   # header bar
    curses.init_pair(2, current, -1)  # current track in the queue
    curses.init_pair(3, accent, -1)   # progress / time / meta / equalizer / input
    curses.init_pair(4, error, -1)    # errors / unavailable
    curses.init_pair(5, title, -1)    # now-playing title
    curses.init_pair(6, list_col, -1) # body text (queue / search / lyrics / help)

    # Pre-initialize stable theme swatch accent pairs for theme picker list
    for idx, (tname, tcols) in enumerate(_THEMES.items()):
        p_num = 10 + (idx % 50)
        try:
            curses.init_pair(p_num, tcols[2], -1)
        except curses.error:
            pass

    if stdscr:
        try:
            stdscr.bkgd(" ", curses.color_pair(6))
        except curses.error:
            pass
_NOW_HELP = ("space pause · P party · J DJ · e eq · D download · M radio · tab layout · n/p next/prev · v viz · ↑/↓ select · enter jump · +/- vol · ←/→ seek · l lyrics · t theme · / search · h home · q quit")
_SEARCH_HELP = "enter play · tab add to queue · ↑/↓ move · backspace edit · esc back"
_SEARCH_LIMIT = 200
# _VIZ_MODES / _VIZ_DEFAULT / _VIZ_LEGACY live with the visualizer engine below.


def _visualizer() -> str:
    """Resolve the configured visualizer, upgrading retired mode names to their
    closest replacement so an existing config keeps rendering something sane."""
    try:
        from .config import Config
        v = str(Config().get("visualizer", _VIZ_DEFAULT)).strip().lower()
        v = _VIZ_LEGACY.get(v, v)
        return v if v in _VIZ_MODES else _VIZ_DEFAULT
    except Exception:
        return _VIZ_DEFAULT


def _fmt_time(sec: float | None) -> str:
    if sec is None:
        return "LIVE"
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def run(initial_mode: str | None = None) -> None:
    curses.wrapper(lambda scr: _main(scr, initial_mode=initial_mode))


def _main(stdscr, initial_mode: str | None = None) -> None:
    try:
        _loop(stdscr, initial_mode=initial_mode)
    except KeyboardInterrupt:
        pass


def _loop(stdscr, initial_mode: str | None = None) -> None:
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)  # translate escape sequences (arrows, etc.)
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        _apply_theme(_load_theme())

    status: dict = {"state": "idle"}
    init_status = {}
    try:
        resp = send_cmd("status")
        if resp.get("ok"):
            init_status = resp.get("data", {})
            status = init_status
    except Exception:
        pass

    # Background status poller: the UI never blocks on the daemon, even if it
    # is slow or down. The render loop only reads `status`.
    def _poller() -> None:
        nonlocal status
        while True:
            try:
                resp = send_cmd("status")
                if resp.get("ok"):
                    data = resp["data"]
                    data["_mono_t"] = time.monotonic()
                    data["_pos_base"] = float(data.get("position", 0.0) or 0.0)
                    status = data
                else:
                    status = {"state": "idle", "error": resp.get("error")}
            except Exception:
                status = {"state": "idle", "error": "daemon unreachable"}
            time.sleep(0.035 if status.get("state") == "playing" else 0.25)

    threading.Thread(target=_poller, daemon=True).start()

    # Determine initial mode: if active playback/queue exists, open now-playing; else open launchpad home
    if initial_mode:
        mode = initial_mode
    elif init_status.get("state") in ("playing", "paused", "loading") or init_status.get("queue_len", 0) > 0:
        mode = "now"
    else:
        mode = "home"

    # search-mode state
    sq, sresults, ssel = "", [], 0
    ssearching, smsg = False, ""
    sbucket: dict = {}
    cmdq, cmdmsg = "", ""
    qfilter = ""                      # queue filter (f key)

    # theme-picker state
    theme_names = list(_THEMES)
    theme_saved = _load_theme()
    theme_sel = theme_names.index(theme_saved) if theme_saved in theme_names else 0

    # UI state: queue selection, lyrics pane, layout, amplifier clock
    ui = {"qsel": 0, "qsel_follow": True, "layout": "studio",
          "lyr_on": False, "lyr_lines": [], "lyr_loading": False, "lyr_note": "",
          "lyr_url": "", "lyr_track_id": "", "lyr_fetched_track": "",
          "lyr_scroll": 0, "lyr_offset": 0.0, "lyr_req": 0}
    amp_t = 0.0
    last_tick = time.monotonic()

    while True:
        now_t = time.monotonic()
        dt = min(0.25, now_t - last_tick)
        last_tick = now_t
        st = status.get("state")
        if st in ("playing", "paused"):
            # 1v1 Sync: visualizer amplitude clock tracks exact song position.
            amp_t = _get_live_position(status, ui)
        elif st == "loading":
            amp_t += dt * 0.4  # slow crawl while buffering
        else:
            amp_t += dt * 0.1  # idle ambient movement

        # Party Mode: Dynamic RGB Light Show Theme Cycling
        if ui.get("party_mode") and status.get("state") == "playing" and mode != "theme":
            PARTY_THEMES = ["candy", "cyberpunk", "rengoku", "ultraviolet", "dracula", "zenitsu", "amber", "emerald", "tokyo"]
            theme_idx = int(amp_t / 1.5) % len(PARTY_THEMES)
            _apply_theme(PARTY_THEMES[theme_idx])

        # Real-time lyrics tracking: as soon as track changes, update lyrics instantly
        _lyrics_on_status(ui, status)

        # Safety guard: clear loading state if network or daemon worker takes > 12.0s
        if ui.get("lyr_loading") and (now_t - ui.get("lyr_loading_t", now_t)) > 12.0:
            ui["lyr_loading"] = False
            if not ui.get("lyr_lines") and not ui.get("lyr_note"):
                ui["lyr_note"] = "searching lyrics..."

        # queue selection follows the current track until the user moves it
        if (mode in ("now", "filter") and ui["qsel_follow"] and not qfilter
                and status.get("current_index", -1) >= 0):
            ui["qsel"] = status["current_index"]

        # collect a finished background search
        if sbucket.get("done"):
            ssearching = False
            sresults = sbucket.get("results", [])
            smsg = sbucket.get("msg", "")
            ssel = 0
            sbucket = {}

        # Auto-resize terminal window for mini player mode vs normal layout
        is_mini_layout = (ui.get("layout") == "mini")
        if is_mini_layout:
            if not ui.get("_is_mini_resized"):
                cur_h, cur_w = stdscr.getmaxyx()
                if not ui.get("_orig_size") and (cur_h > 13 or cur_w > 72):
                    ui["_orig_size"] = (cur_h, cur_w)
                ui["_is_mini_resized"] = True
                try:
                    sys.stdout.write("\x1b[8;12;72t")
                    sys.stdout.flush()
                except Exception:
                    pass
        else:
            if ui.get("_is_mini_resized"):
                ui["_is_mini_resized"] = False
                orig_size = ui.pop("_orig_size", None)
                if orig_size:
                    oh, ow = orig_size
                    try:
                        sys.stdout.write(f"\x1b[8;{oh};{ow}t")
                        sys.stdout.flush()
                    except Exception:
                        pass

        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h > 1 and w > 1:
            _draw(stdscr, status, h, w, mode, sq, sresults, ssel, ssearching, smsg,
                  amp_t, ui, cmdq, theme_sel, theme_names, qfilter, sbucket)
        stdscr.refresh()

        # Auto-switch from home to now as soon as audio begins streaming
        if mode == "home" and status.get("state") in ("playing", "loading"):
            mode = "now"

        ch = stdscr.getch()
        ch = _resolve_key(stdscr, ch)
        # In DJ mode, only 'now' key handler runs — filter/search/cmd are disabled
        if status.get("dj_mode") and mode not in ("now", "quit"):
            mode = "now"
        if mode == "cmd":
            mode, cmdq, cmdmsg = _cmd_key(ch, mode, cmdq, cmdmsg)
        elif mode == "search":
            mode, sq, sresults, ssel, ssearching, smsg, sbucket = _search_key(
                ch, mode, sq, sresults, ssel, ssearching, smsg, sbucket, ui=ui)
        elif mode == "theme":
            mode, theme_sel, theme_saved = _theme_key(
                ch, mode, theme_sel, theme_names, theme_saved)
        elif mode == "filter":
            mode, qfilter = _filter_key(ch, mode, qfilter)
        elif mode == "home":
            mode, sq, sresults, ssel, ssearching, smsg, sbucket = _home_key(
                ch, mode, status, ui, sq, sresults, ssel, ssearching, smsg, sbucket)
        else:
            mode = _now_key(ch, mode, status, ui, qfilter)

        if ui.pop("art", False):
            _show_art(stdscr)
        if mode == "quit":
            if ui.get("_orig_size"):
                oh, ow = ui["_orig_size"]
                try:
                    sys.stdout.write(f"\x1b[8;{oh};{ow}t")
                    sys.stdout.flush()
                except Exception:
                    pass
            _stop_on_quit()
            break

        curses.napms(35)


# --- key handling -----------------------------------------------------------

def _resolve_key(stdscr, ch: int) -> int:
    """Resolve an ESC-prefixed key under nodelay, where curses may not.

    Arrow keys arrive as escape sequences (e.g. ESC [ B for Down). With
    nodelay(True) curses can return just the ESC, so we peek briefly for the
    rest of the sequence and map it to a KEY_* code. A lone ESC passes through.
    """
    if ch != 27:
        return ch
    time.sleep(0.02)  # give any sequence bytes time to arrive
    nxt = stdscr.getch()
    if nxt == -1:
        return 27
    if nxt in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT):
        return nxt
    if nxt in (ord("["), ord("O")):
        fin = stdscr.getch()
        if fin in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT):
            return fin
        return {ord("A"): curses.KEY_UP, ord("B"): curses.KEY_DOWN,
                ord("C"): curses.KEY_RIGHT, ord("D"): curses.KEY_LEFT}.get(fin, 27)
    return nxt if nxt != -1 else 27


def _bg_send(verb: str, arg: object = "") -> None:
    """Fire a command without blocking the UI (results arrive via status poll).

    The daemon can vanish mid-session (killed, crashed, or mid-restart), and
    send_cmd raises TuneError once its retry budget runs out. These sends are
    fire-and-forget, so an escaping exception would print a traceback straight
    over the curses UI and take the worker thread with it. Swallow it instead:
    the status poller already reports "daemon unreachable" through the normal
    error channel, which the render loop draws as a clean ✖ line.
    """
    def _fire() -> None:
        try:
            send_cmd(verb, arg)
        except Exception:
            pass

    threading.Thread(target=_fire, daemon=True).start()


def _stop_on_quit() -> None:
    """Stop playback when the user quits the TUI. Synchronous (not _bg_send)
    so the command is delivered before this process exits."""
    try:
        send_cmd("stop")
    except Exception:
        pass  # daemon already gone / unreachable; nothing to stop


def _cycle_viz_mode(ui: dict) -> None:
    cur_m = ui.get("viz_mode") or _visualizer()
    if cur_m not in _VIZ_MODES:
        cur_m = _VIZ_DEFAULT
    nxt_m = _VIZ_MODES[(_VIZ_MODES.index(cur_m) + 1) % len(_VIZ_MODES)]
    ui["viz_mode"] = nxt_m
    ui["viz_toast"] = f"visualizer: {nxt_m.upper()}"
    ui["viz_toast_t"] = time.monotonic()
    # Drop every visualizer physics cache so the new mode starts clean.
    # `vizc_` is the current cache namespace; plain `viz_` is also cleared so
    # buffers left behind by any earlier suite cannot bleed into a live mode.
    # viz_mode / viz_toast / viz_toast_t are UI state, not caches, so they stay.
    for k in [k for k in ui
              if k.startswith(("vizc_", "viz_"))
              and k not in ("viz_mode", "viz_toast", "viz_toast_t")]:
        ui.pop(k, None)
    _bg_send("config", f"visualizer {nxt_m}")


def _now_key(ch: int, mode: str, status: dict, ui: dict, qfilter: str = "") -> str:
    if ch == -1:
        return mode

    # Tab key: cycle layouts (studio -> queue -> lyrics -> mini)
    if ch == 9:
        cur_l = ui.get("layout", "studio")
        order = ["studio", "queue", "lyrics", "mini"]
        nxt_l = order[(order.index(cur_l) + 1) % len(order)] if cur_l in order else "studio"
        ui["layout"] = nxt_l
        ui["lyr_on"] = (nxt_l == "lyrics")
        ui["viz_toast"] = f"LAYOUT: {nxt_l.upper()}"
        ui["viz_toast_t"] = time.monotonic()
        if nxt_l in ("studio", "lyrics", "mini"):
            cur_track_id = _track_identity(status)
            if (not ui.get("lyr_lines") and not ui.get("lyr_loading")) or cur_track_id != ui.get("lyr_fetched_track"):
                _update_lyrics(ui, status)
        return mode

    # Dedicated full-screen lyrics mode
    if ui.get("layout") == "lyrics" or (ui.get("lyr_on") and ui.get("layout") != "studio"):
        if ch in (ord("l"), 27):
            ui["layout"] = "studio"
            ui["lyr_on"] = False
        elif ch == ord("r"):
            ui["lyr_fetched_track"] = ""
            _update_lyrics(ui, status, force=True)
        elif ch == ord("q"):
            mode = "quit"
        elif ch == ord("v"):
            _cycle_viz_mode(ui)
        elif ch == ord(" "):
            _bg_send("toggle")
        elif ch in (ord("n"),):
            _bg_send("next")
        elif ch == ord("p"):
            _bg_send("prev")
        elif ch in (ord("+"), ord("=")):
            _bg_send("volume", "+5")
        elif ch == ord("-"):
            _bg_send("volume", "-5")
        elif ch == curses.KEY_LEFT:
            _bg_send("seek", "-5")
        elif ch == curses.KEY_RIGHT:
            _bg_send("seek", "+5")
        elif ch == ord(","):
            ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) - 0.05, 2)
            ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
            ui["viz_toast_t"] = time.monotonic()
        elif ch == ord("<"):
            ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) - 0.25, 2)
            ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
            ui["viz_toast_t"] = time.monotonic()
        elif ch == ord("."):
            ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) + 0.05, 2)
            ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
            ui["viz_toast_t"] = time.monotonic()
        elif ch == ord(">"):
            ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) + 0.25, 2)
            ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
            ui["viz_toast_t"] = time.monotonic()
        elif ch == ord("o"):
            ui["lyr_offset"] = 0.0
            ui["viz_toast"] = "LYRICS SYNC: RESET (0.00s)"
            ui["viz_toast_t"] = time.monotonic()
        elif ch in (curses.KEY_UP, ord("k")):
            ui["lyr_scroll"] = max(0, ui.get("lyr_scroll", 0) - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            ui["lyr_scroll"] = ui.get("lyr_scroll", 0) + 1
        return mode

    vis = _visible_queue(status, qfilter)
    is_dj = status.get("dj_mode", False)

    if ch in (ord("q"),):
        mode = "quit"  # sentinel: quit the TUI and stop playback
    elif ch == 27:
        if not vis:
            mode = "home"
        else:
            mode = "quit"
    elif ch in (ord("h"), getattr(curses, "KEY_HOME", -999)):
        mode = "home"
    elif ch == ord("l"):
        if ui.get("layout") == "studio":
            ui["layout"] = "lyrics"
            ui["lyr_on"] = True
        else:
            ui["layout"] = "studio"
            ui["lyr_on"] = False
        cur_url = status.get("url") or ""
        cur_track_id = cur_url or status.get("title") or ""
        if (not ui.get("lyr_lines") and not ui.get("lyr_loading")) or cur_track_id != ui.get("lyr_fetched_track"):
            _update_lyrics(ui, status)
    elif ch == ord("r"):
        ui["lyr_fetched_track"] = ""
        _update_lyrics(ui, status)
    elif ch == ord("{"):
        _bg_send("pitch", "-1")
        ui["viz_toast"] = "♭ PITCH -1 SEMITONE"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("}"):
        _bg_send("pitch", "+1")
        ui["viz_toast"] = "♯ PITCH +1 SEMITONE"
        ui["viz_toast_t"] = time.monotonic()
    elif ch in (ord("|"), ord("=")):
        _bg_send("pitch", "reset")
        ui["viz_toast"] = "♮ PITCH RESET"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord(","):
        ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) - 0.05, 2)
        ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("<"):
        ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) - 0.25, 2)
        ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("."):
        ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) + 0.05, 2)
        ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord(">"):
        ui["lyr_offset"] = round(ui.get("lyr_offset", 0.0) + 0.25, 2)
        ui["viz_toast"] = f"LYRICS SYNC: {ui['lyr_offset']:+.2f}s"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("o"):
        ui["lyr_offset"] = 0.0
        ui["viz_toast"] = "LYRICS SYNC: RESET (0.00s)"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("H"):
        ui["hide_header"] = not ui.get("hide_header")
        st = "HIDDEN" if ui["hide_header"] else "VISIBLE"
        ui["viz_toast"] = f"✦ HEADER SECTION: {st} ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("V"):
        ui["hide_viz"] = not ui.get("hide_viz")
        st = "HIDDEN" if ui["hide_viz"] else "VISIBLE"
        ui["viz_toast"] = f"✦ VISUALIZER SECTION: {st} ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("?"):
        ui["hide_footer"] = not ui.get("hide_footer")
        st = "HIDDEN" if ui["hide_footer"] else "VISIBLE"
        ui["viz_toast"] = f"✦ FOOTER SECTION: {st} ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("Z"):
        is_zen = not (ui.get("hide_header") and ui.get("hide_viz") and ui.get("hide_footer"))
        ui["hide_header"] = is_zen
        ui["hide_viz"] = is_zen
        ui["hide_footer"] = is_zen
        st = "ACTIVATED" if is_zen else "RESTORED"
        ui["viz_toast"] = f"🧘 ZEN MODE: {st} ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("v"):
        _cycle_viz_mode(ui)
    elif ch == ord("["):
        _bg_send("ab_loop", "a")
        ui["viz_toast"] = "⟲ LOOP POINT A SET ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("]"):
        _bg_send("ab_loop", "b")
        ui["viz_toast"] = "⟲ LOOP POINT B SET ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch in (ord("\\"), ord("C")):
        _bg_send("ab_loop", "clear")
        ui["viz_toast"] = "⟲ LOOP CLEARED ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("f"):
        if is_dj:
            _bg_send("dj", "fade")
            ui["viz_toast"] = "🎧 FADE → NEXT ✦"
            ui["viz_toast_t"] = time.monotonic()
        else:
            mode = "filter"

    elif ch in (curses.KEY_UP, ord("k"), ord("K")):
        ui["qsel"] = max(0, ui["qsel"] - 1)
        ui["qsel_follow"] = False
    elif ch in (curses.KEY_DOWN, ord("j")):
        ui["qsel"] = min(max(0, len(vis) - 1), ui["qsel"] + 1)
        ui["qsel_follow"] = False
    elif ch in (10, 13, curses.KEY_ENTER) and vis:
        _bg_send("playindex", str(vis[min(ui["qsel"], len(vis) - 1)][0] + 1))
        ui["qsel_follow"] = False
    elif ch in (ord("e"), ord("E")):
        if is_dj:
            _bg_send("dj", "filter")
            ui["viz_toast"] = "🎧 FILTER SWEEP ✦"
            ui["viz_toast_t"] = time.monotonic()
        else:
            _bg_send("eq", "next")
            EQ_PRESETS = ["bass_boost", "vocal", "treble", "electronic", "rock", "acoustic", "flat"]
            cur_eq = ui.get("eq_preset", "flat")
            nxt_eq = EQ_PRESETS[(EQ_PRESETS.index(cur_eq) + 1) % len(EQ_PRESETS)] if cur_eq in EQ_PRESETS else "bass_boost"
            ui["eq_preset"] = nxt_eq
            ui["viz_toast"] = f"✦ EQUALIZER: {nxt_eq.upper().replace('_', ' ')} ✦"
            ui["viz_toast_t"] = time.monotonic()
    elif ch in (ord("b"), ord("B")) and is_dj:
        _bg_send("dj", "bass")
        ui["viz_toast"] = "🔊 BASS DROP ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("F") and is_dj:
        _bg_send("dj", "fade")
        ui["viz_toast"] = "🎧 FADE → NEXT ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("D"):
        _bg_send("download")
        ui["viz_toast"] = "✦ DOWNLOADING AUDIO... ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("J"):
        if is_dj:
            _bg_send("dj", "off")
            # Optimistic update: snap back to normal view immediately
            # (status poller will confirm within ~250ms)
            status["dj_mode"] = False
            ui["viz_toast"] = "✦ DJ MODE DISABLED ✦"
        else:
            _bg_send("dj", "")
            status["dj_mode"] = True
            ui["viz_toast"] = "🎧⚡ REAL DJ MODE ACTIVATED ✦"
        ui["viz_toast_t"] = time.monotonic()

    elif ch == ord("P"):
        if ui.get("party_mode"):
            ui["party_mode"] = False
            _apply_theme(_load_theme())
            ui["viz_toast"] = "✦ PARTY MODE DISABLED ✦"
        else:
            ui["party_mode"] = True
            ui["viz_mode"] = "sunburst"
            _bg_send("eq", "bass_boost")
            ui["viz_toast"] = "🎉⚡ FULL PARTY VIBE MODE ACTIVATED! 🔊🕺"
        ui["viz_toast_t"] = time.monotonic()

    elif ch == ord("S"):
        _bg_send("dj", "scratch")
        ui["viz_toast"] = "🎧⚡ DJ SCRATCH FX ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("m"):
        if ui.get("layout") == "mini":
            ui["layout"] = "studio"
            ui["viz_toast"] = "LAYOUT: STUDIO"
        else:
            ui["layout"] = "mini"
            ui["viz_toast"] = "LAYOUT: MINI PLAYER"
            cur_url = status.get("url") or ""
            cur_track_id = cur_url or status.get("title") or ""
            if (not ui.get("lyr_lines") and not ui.get("lyr_loading")) or cur_track_id != ui.get("lyr_fetched_track"):
                _update_lyrics(ui, status)
        ui["viz_toast_t"] = time.monotonic()

    elif ch == ord("M"):
        _bg_send("radio", "lofi")
        ui["viz_toast"] = "✦ SMART RADIO: LOFI MIX ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif (ch == ord("d") or ch == ord("x") or ch == curses.KEY_DC) and vis:
        _bg_send("remove", str(vis[min(ui["qsel"], len(vis) - 1)][0] + 1))
        ui["qsel"] = max(0, min(ui["qsel"], max(0, len(vis) - 2)))
        ui["qsel_follow"] = False
    elif ch == ord(" "):
        _bg_send("toggle")
    elif ch in (ord("n"), ord("N")):
        _bg_send("next")
        ui["qsel_follow"] = True
    elif ch == ord("p"):
        _bg_send("prev")
        ui["qsel_follow"] = True
    elif ch in (ord("+"), ord("=")):
        _bg_send("volume", "+5")
    elif ch == ord("-"):
        _bg_send("volume", "-5")
    elif ch in (ord("["), ord("{")):
        _bg_send("speed", "0.9")
    elif ch in (ord("]"), ord("}")):
        _bg_send("speed", "1.1")
    elif ch == curses.KEY_RIGHT:
        _bg_send("seek", "+5")
    elif ch == curses.KEY_LEFT:
        _bg_send("seek", "-5")
    elif ch == ord("s"):
        if is_dj:
            _bg_send("dj", "scratch")
            ui["viz_toast"] = "🎧⚡ DJ SCRATCH FX ✦"
            ui["viz_toast_t"] = time.monotonic()
        else:
            _bg_send("shuffle")

    elif ch == ord("a"):
        ui["art_mode"] = not ui.get("art_mode")
        st = "ENABLED" if ui["art_mode"] else "DISABLED"
        ui["viz_toast"] = f"✦ INLINE ALBUM ART: {st} ✦"
        ui["viz_toast_t"] = time.monotonic()
    elif ch == ord("A"):
        ui["art"] = True
    elif ch in map(ord, "012345"):
        _bg_send("rate", str(ch - ord("0")))
    elif ch == curses.KEY_PPAGE:
        ui["lyr_scroll"] = max(0, ui.get("lyr_scroll", 0) - 4)
    elif ch == curses.KEY_NPAGE:
        ui["lyr_scroll"] = ui.get("lyr_scroll", 0) + 4
    elif ch == ord("t"):
        mode = "theme"
    elif ch == ord(":"):
        mode = "cmd"
    elif ch == ord("/"):
        mode = "search"
    return mode


def _cmd_key(ch: int, mode: str, cmdq: str, cmdmsg: str):
    if ch == -1:
        return mode, cmdq, cmdmsg
    if ch == 27:  # esc cancels
        return "now", "", cmdmsg
    if ch in (10, 13, curses.KEY_ENTER):
        cmd = cmdq.strip()
        if cmd:
            parts = cmd.split(None, 1)
            verb, arg = parts[0], parts[1] if len(parts) > 1 else ""
            if verb == "playlist":
                pa = cmd.split()
                if len(pa) >= 2:
                    _bg_send("playlist", [pa[1], pa[2] if len(pa) > 2 else ""])
                    cmdmsg = cmd
                else:
                    cmdmsg = "usage: playlist save|load|add|show|delete <name>"
            else:
                _bg_send(verb, arg)
                cmdmsg = cmd
        return "now", "", cmdmsg
    if ch in (curses.KEY_BACKSPACE, 127, 8):
        return mode, cmdq[:-1], cmdmsg
    if 32 <= ch < 127:
        return mode, cmdq + chr(ch), cmdmsg
    return mode, cmdq, cmdmsg


def _theme_key(ch, mode, sel, names, saved):
    """Theme picker: ↑/↓ preview live, enter applies+saves, esc reverts."""
    if ch == -1:
        return mode, sel, saved
    if ch in (27, ord("q")):  # esc / q cancels -> back to the saved theme
        _apply_theme(saved)
        return "now", sel, saved
    if ch in (10, 13, curses.KEY_ENTER):
        _bg_send("config", f"theme {names[sel]}")  # persist via the daemon
        _apply_theme(names[sel])
        return "now", sel, names[sel]
    if ch == curses.KEY_DOWN:
        sel = min(len(names) - 1, sel + 1)
        _apply_theme(names[sel])
    elif ch == curses.KEY_UP:
        sel = max(0, sel - 1)
        _apply_theme(names[sel])
    return mode, sel, saved


def _visible_queue(status: dict, qfilter: str) -> list[tuple[int, dict]]:
    """(real_index, track) pairs for the queue, filtered by a substring."""
    q = status.get("queue") or []
    needle = qfilter.strip().lower()
    if not needle:
        return [(i, t) for i, t in enumerate(q)]
    return [(i, t) for i, t in enumerate(q)
            if needle in (t.get("title") or "").lower()
            or needle in (t.get("query") or "").lower()]


def _filter_key(ch, mode, qfilter):
    """Queue filter: type to filter live, enter keeps it, esc clears+exits."""
    if ch == -1:
        return mode, qfilter
    if ch == 27:
        return "now", ""
    if ch in (10, 13, curses.KEY_ENTER):
        return "now", qfilter
    if ch in (curses.KEY_BACKSPACE, 127, 8):
        return mode, qfilter[:-1]
    if 32 <= ch < 127 and len(qfilter) < 60:
        return mode, qfilter + chr(ch)
    return mode, qfilter


def _track_identity(status: dict) -> str:
    """A stable identity for the active track, valid before its URL resolves.

    The lyrics view used to key on the URL alone. A track that had not finished
    resolving reported an empty URL, which compared equal to the previous
    track's "no change" case, so the previous song's lyrics stayed on screen
    while -- and after -- the new one started. Falling back to the metadata we
    already have gives every track a distinct identity from the first frame.
    """
    url = (status.get("url") or "").strip()
    if url:
        return url
    title = (status.get("title") or "").strip()
    if title:
        chan = (status.get("channel") or "").strip()
        return f"pending:{title}|{chan}"
    idx = status.get("current_index")
    if isinstance(idx, int) and idx >= 0:
        return f"pending:#{idx}"
    return ""


def _lyrics_on_status(ui: dict, status: dict) -> None:
    """Reconcile the lyrics pane with what is actually playing.

    When the track identity changes, the outgoing song's words are dropped
    immediately -- before any fetch is attempted -- and a new lookup starts if
    the lyrics pane is visible. Previously the whole block was skipped while a
    track was still resolving its URL, which read as "unchanged" and left the
    previous song's lyrics sitting under the new song's title.
    """
    cur_url = status.get("url") or ""
    cur_track_id = _track_identity(status)
    if not cur_track_id or cur_track_id == ui.get("lyr_fetched_track"):
        return

    ui["lyr_fetched_track"] = cur_track_id
    ui["lyr_track_id"] = cur_track_id
    ui["lyr_url"] = cur_url
    ui["lyr_lines"] = []
    ui["lyr_note"] = ""
    ui["lyr_loading"] = False
    ui["lyr_scroll"] = 0
    if ui.get("layout") in ("studio", "lyrics", "mini") or ui.get("lyr_on"):
        _update_lyrics(ui, status)


def _update_lyrics(ui: dict, status: dict, force: bool = False) -> None:
    """Fetch lyrics for the active track asynchronously with zero UI blocking.

    `force` starts a fresh request even if one is already in flight (the `r`
    key). Without it the refresh was silently dropped and the key did nothing
    for the several seconds the original fetch took.
    """
    cur_url = status.get("url") or ""
    if not cur_url:
        # Unresolved track: the daemon has nothing to look up yet. Say so
        # plainly instead of leaving the previous song's words up on screen.
        ui["lyr_url"] = ""
        ui["lyr_lines"] = []
        ui["lyr_loading"] = False
        if status.get("state") in ("loading", "playing", "paused"):
            ui["lyr_note"] = "resolving track..."
        else:
            ui["lyr_note"] = "no track playing"
        return

    # If already loading for this exact URL, avoid redundant duplicate workers
    if not force and ui.get("lyr_loading") and ui.get("lyr_url") == cur_url:
        return

    cur_track_id = _track_identity(status)
    ui["lyr_req"] = ui.get("lyr_req", 0) + 1
    req = ui["lyr_req"]
    ui["lyr_url"] = cur_url
    ui["lyr_lines"] = []
    ui["lyr_loading"] = True
    ui["lyr_loading_t"] = time.monotonic()
    ui["lyr_note"] = ""
    ui["lyr_scroll"] = 0
    ui["lyr_fetched_track"] = cur_track_id

    target_url = cur_url
    target_id = cur_track_id

    def worker() -> None:
        # Every write is gated on this still being the newest request. A fetch
        # for a track we have since left -- or for a refresh we have since
        # superseded -- must never paint over the current one.
        def current() -> bool:
            return (ui.get("lyr_req") == req
                    and ui.get("lyr_url") == target_url
                    and ui.get("lyr_fetched_track") == target_id)

        try:
            resp = send_cmd("lyrics", target_url)
            if not current():
                return  # track changed while fetching; discard stale result
            if resp.get("ok"):
                data = resp.get("data") or {}
                lines = data.get("lines", [])
                ui["lyr_lines"] = lines
                ui["lyr_note"] = data.get("note") or ("no lyrics found for this track" if not lines else "")
            else:
                ui["lyr_note"] = resp.get("error", "lyrics unavailable")
        except Exception as e:
            if current():
                ui["lyr_note"] = str(e)
        finally:
            if current():
                ui["lyr_loading"] = False

    threading.Thread(target=worker, daemon=True).start()


def _toggle_lyrics(ui: dict, status: dict) -> None:
    if ui["lyr_on"]:
        ui["lyr_on"] = False
        return
    ui["lyr_on"] = True
    cur_url = status.get("url") or ""
    cur_track_id = cur_url or status.get("title") or ""
    if (not ui.get("lyr_lines") and not ui.get("lyr_loading")) or cur_track_id != ui.get("lyr_fetched_track"):
        _update_lyrics(ui, status)


def _get_live_position(status: dict, ui: dict) -> float:
    """Return high-precision playback position with monotonic clock extrapolation and sync offset."""
    base = float(status.get("_pos_base", status.get("position", 0.0)) or 0.0)
    offset = float(ui.get("lyr_offset", 0.0) or 0.0)
    if status.get("state") == "playing":
        t0 = status.get("_mono_t")
        if t0 is not None:
            dt = max(0.0, time.monotonic() - t0)
            speed = float(status.get("speed", 1.0) or 1.0)
            return max(0.0, base + dt * speed + offset)
    return max(0.0, base + offset)


def _cur_lyr_line(status: dict, ui: dict, pos: float | None = None) -> int:
    if pos is None:
        pos = _get_live_position(status, ui)
    lines = ui.get("lyr_lines", [])
    if not lines:
        return 0
    # Before first vocal line: intro state (-1)
    first_start = lines[0].get("start")
    if first_start is not None and pos < first_start:
        return -1

    # Exact interval match
    for i, ln in enumerate(lines):
        start = ln.get("start")
        end = ln.get("end")
        if start is not None and end is not None and start <= pos <= end:
            return i
    # Nearest line before current position
    best = 0
    for i, ln in enumerate(lines):
        start = ln.get("start")
        if start is not None:
            if start <= pos:
                best = i
            else:
                break
    return best


def _show_art(stdscr) -> None:
    """Suspend curses, print truecolor album art, wait for a key, resume."""
    lines, err = [], None
    try:
        resp = send_cmd("art")
        if resp.get("ok"):
            lines = (resp.get("data") or {}).get("lines", [])
        if not lines:
            err = resp.get("error") or "no art available"
    except Exception as e:
        err = str(e)
    curses.endwin()
    print("\x1b[2J\x1b[H", end="")  # Clear screen and move to top-left
    if lines:
        print("\n".join(lines))
    else:
        print(f"tune: {err}")
    print("\n(press any key to return)", flush=True)
    try:
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        tty.setraw(fd)
        sys.stdin.read(1)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        time.sleep(0.5)
    stdscr.refresh()


def _search_key(ch, mode, sq, sresults, ssel, ssearching, smsg, sbucket, ui: dict | None = None):
    sugg = (sbucket or {}).get("suggest") or []
    sugg_sel = (sbucket or {}).get("sugg_sel", 0)

    if ch == -1:
        pass
    elif ch == 27:  # esc
        if sq or sresults or ssearching:
            sq, sresults, ssel, smsg, ssearching, sbucket = "", [], 0, "", False, {}
        else:
            if ui and ui.pop("_return_to_home", False):
                mode = "home"
            else:
                mode = "now"
    elif ch in (10, 13, curses.KEY_ENTER):
        if sresults and not ssearching:
            _play_url(sresults[ssel]["url"])
            if ui:
                ui.pop("_return_to_home", None)
            mode = "now"
        else:
            if not sresults and sugg:
                idx = max(0, min(len(sugg) - 1, sugg_sel))
                sq = sugg[idx]
            q = _clean_query(sq)
            if q and not ssearching:
                _start_search(q, sbucket)
                ssearching, smsg, sresults, ssel = True, "", [], 0
    elif ch in (9, curses.KEY_RIGHT):  # TAB or Right Arrow autofills query!
        if sresults and not ssearching and ch == 9:
            _add_url(sresults[ssel]["url"])  # Tab adds selected result to queue
        else:
            if sugg:
                idx = max(0, min(len(sugg) - 1, sugg_sel))
                sq = sugg[idx]
                sresults, ssel = [], 0
                _start_suggest(sq, sbucket)
    elif ch in (curses.KEY_BACKSPACE, 127, 8):
        sq = sq[:-1]
        if sbucket is not None:
            sbucket["sugg_sel"] = 0
        _start_suggest(sq, sbucket)
    elif ch in (curses.KEY_DOWN,):
        if sresults:
            ssel = min(len(sresults) - 1, ssel + 1)
        elif sugg and sbucket is not None:
            sbucket["sugg_sel"] = min(len(sugg) - 1, sugg_sel + 1)
    elif ch in (curses.KEY_UP,):
        if sresults:
            ssel = max(0, ssel - 1)
        elif sugg and sbucket is not None:
            sbucket["sugg_sel"] = max(0, sugg_sel - 1)
    elif 32 <= ch < 127:
        if len(sq) < _SEARCH_LIMIT:
            sq += chr(ch)
            sresults, ssel = [], 0
            if sbucket is not None:
                sbucket["sugg_sel"] = 0
            _start_suggest(sq, sbucket)
    return mode, sq, sresults, ssel, ssearching, smsg, sbucket


def _home_key(ch: int, mode: str, status: dict, ui: dict,
              sq: str, sresults: list, ssel: int, ssearching: bool,
              smsg: str, sbucket: dict) -> tuple[str, str, list, int, bool, str, dict]:
    if ch == -1:
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("q"),):
        return "quit", sq, sresults, ssel, ssearching, smsg, sbucket

    # ESC or Tab: switch to Studio Player
    if ch in (27, 9):
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket
        
    # Selection navigation (Arrow keys only, avoid conflicting with letter shortcuts!)
    if ch == curses.KEY_DOWN:
        ui["home_row"] = min(5, ui.get("home_row", -1) + 1)
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch == curses.KEY_UP:
        ui["home_row"] = max(-1, ui.get("home_row", 0) - 1)
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch == curses.KEY_LEFT:
        ui["home_col"] = 0
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch == curses.KEY_RIGHT:
        ui["home_col"] = 1
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    # Action selected item on Enter
    if ch in (10, 13, curses.KEY_ENTER):
        row = ui.get("home_row", -1)
        col = ui.get("home_col", 0)
        
        if row == -1:
            ui["_return_to_home"] = True
            return "search", "", [], 0, False, "", {}
            
        if col == 0:
            if row == 0:
                _bg_send("radio")
                ui["viz_toast"] = "SMART RADIO: LAUNCHED"
            elif row == 1:
                recents = _load_recent_history(limit=1)
                if recents and (target := recents[0].get("url") or recents[0].get("title")):
                    _bg_send("play", target)
                    ui["viz_toast"] = f"RESUMING: {recents[0].get('title', 'LAST SESSION')[:30]}"
                else:
                    ui["viz_toast"] = "NO PREVIOUS SESSION FOUND"
            elif row == 2:
                _bg_send("favs", "play")
                ui["viz_toast"] = "FAVORITES: PLAYING"
            elif row == 3:
                _bg_send("dj", "")
                ui["viz_toast"] = "PIONEER CDJ DECK: READY"
                ui["viz_toast_t"] = time.monotonic()
                return "now", sq, sresults, ssel, ssearching, smsg, sbucket
            elif row == 4:
                _bg_send("mood", "lofi beats chill")
                ui["viz_toast"] = "MOOD: LOFI BEATS"
            elif row == 5:
                return "now", sq, sresults, ssel, ssearching, smsg, sbucket
                
            ui["viz_toast_t"] = time.monotonic()
            return mode, sq, sresults, ssel, ssearching, smsg, sbucket
            
        elif col == 1:
            recents = _load_recent_history(limit=6)
            if row < len(recents):
                rc = recents[row]
                if target := rc.get("url") or rc.get("title"):
                    _bg_send("play", target)
                    ui["viz_toast"] = f"RESUMING: {rc.get('title', 'TRACK')[:30]}"
                    ui["viz_toast_t"] = time.monotonic()
                    return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    # Direct Letter Shortcuts
    if ch in (ord("r"), ord("R")):
        _bg_send("radio")
        ui["viz_toast"] = "SMART RADIO: LAUNCHED"
        ui["viz_toast_t"] = time.monotonic()
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("h"), ord("H")):
        recents = _load_recent_history(limit=1)
        if recents and (target := recents[0].get("url") or recents[0].get("title")):
            _bg_send("play", target)
            ui["viz_toast"] = f"RESUMING: {recents[0].get('title', 'LAST SESSION')[:30]}"
        else:
            ui["viz_toast"] = "NO PREVIOUS SESSION FOUND"
        ui["viz_toast_t"] = time.monotonic()
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("f"), ord("F")):
        _bg_send("favs", "play")
        ui["viz_toast"] = "FAVORITES: PLAYING"
        ui["viz_toast_t"] = time.monotonic()
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("j"), ord("J")):
        _bg_send("dj", "")
        ui["viz_toast"] = "PIONEER CDJ DECK: READY"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    # Quick Mood Pills: 1-5
    MOOD_MAP = {
        ord("1"): "lofi beats chill",
        ord("2"): "synthwave retrowave 80s",
        ord("3"): "acoustic unplugged guitar chill",
        ord("4"): "phonk drift night drive",
        ord("5"): "japanese lofi anime",
    }
    if ch in MOOD_MAP:
        query = MOOD_MAP[ch]
        _bg_send("mood", query)
        ui["viz_toast"] = f"MOOD: {query.upper()}"
        ui["viz_toast_t"] = time.monotonic()
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("t"), ord("T")):
        return "theme", sq, sresults, ssel, ssearching, smsg, sbucket

    # Pressing / open empty search
    if ch == ord("/"):
        ui["_return_to_home"] = True
        return "search", "", [], 0, False, "", {}

    # Any other printable character: start searching immediately with that character!
    if 32 <= ch <= 126:
        ui["_return_to_home"] = True
        init_c = chr(ch)
        sbucket = sbucket or {}
        _start_suggest(init_c, sbucket)
        return "search", init_c, [], 0, False, "", sbucket

    return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("q"),):
        return "quit", sq, sresults, ssel, ssearching, smsg, sbucket

    # ESC or Tab: switch to Studio Player
    if ch in (27, 9):
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket
        
    # Selection navigation (Arrow keys only, avoid conflicting with letter shortcuts!)
    if ch == curses.KEY_DOWN:
        ui["home_row"] = min(5, ui.get("home_row", -1) + 1)
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch == curses.KEY_UP:
        ui["home_row"] = max(-1, ui.get("home_row", 0) - 1)
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch == curses.KEY_LEFT:
        ui["home_col"] = 0
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch == curses.KEY_RIGHT:
        ui["home_col"] = 1
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    # Action selected item on Enter
    if ch in (10, 13, curses.KEY_ENTER):
        row = ui.get("home_row", -1)
        col = ui.get("home_col", 0)
        
        if row == -1:
            ui["_return_to_home"] = True
            return "search", "", [], 0, False, "", {}
            
        if col == 0:
            if row == 0:
                _bg_send("radio")
                ui["viz_toast"] = "SMART RADIO: LAUNCHED"
            elif row == 1:
                recents = _load_recent_history(limit=1)
                if recents and (target := recents[0].get("url") or recents[0].get("title")):
                    _bg_send("play", target)
                    ui["viz_toast"] = f"RESUMING: {recents[0].get('title', 'LAST SESSION')[:30]}"
                else:
                    ui["viz_toast"] = "NO PREVIOUS SESSION FOUND"
                    return mode, sq, sresults, ssel, ssearching, smsg, sbucket
            elif row == 2:
                _bg_send("favs", "play")
                ui["viz_toast"] = "FAVORITES: PLAYING"
            elif row == 3:
                _bg_send("dj", "")
                ui["viz_toast"] = "PIONEER CDJ DECK: READY"
            elif row == 4:
                _bg_send("mood", "lofi beats chill")
                ui["viz_toast"] = "MOOD: LOFI BEATS"
            elif row == 5:
                return "now", sq, sresults, ssel, ssearching, smsg, sbucket
            ui["viz_toast_t"] = time.monotonic()
            return "now", sq, sresults, ssel, ssearching, smsg, sbucket
            
        elif col == 1:
            recents = _load_recent_history(limit=6)
            if row < len(recents):
                rc = recents[row]
                if target := rc.get("url") or rc.get("title"):
                    _bg_send("play", target)
                    ui["viz_toast"] = f"RESUMING: {rc.get('title', 'TRACK')[:30]}"
                    ui["viz_toast_t"] = time.monotonic()
                    return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    # Direct Letter Shortcuts
    if ch in (ord("r"), ord("R")):
        _bg_send("radio")
        ui["viz_toast"] = "SMART RADIO: LAUNCHED"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("h"), ord("H")):
        recents = _load_recent_history(limit=1)
        if recents and (target := recents[0].get("url") or recents[0].get("title")):
            _bg_send("play", target)
            ui["viz_toast"] = f"RESUMING: {recents[0].get('title', 'LAST SESSION')[:30]}"
        else:
            ui["viz_toast"] = "NO PREVIOUS SESSION FOUND"
        ui["viz_toast_t"] = time.monotonic()
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("f"), ord("F")):
        _bg_send("favs", "play")
        ui["viz_toast"] = "FAVORITES: PLAYING"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("j"), ord("J")):
        _bg_send("dj", "")
        ui["viz_toast"] = "PIONEER CDJ DECK: READY"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    # Quick Mood Pills: 1-5
    MOOD_MAP = {
        ord("1"): "lofi beats chill",
        ord("2"): "synthwave retrowave 80s",
        ord("3"): "acoustic unplugged guitar chill",
        ord("4"): "phonk drift night drive",
        ord("5"): "japanese lofi anime",
    }
    if ch in MOOD_MAP:
        query = MOOD_MAP[ch]
        _bg_send("mood", query)
        ui["viz_toast"] = f"MOOD: {query.upper()}"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    # Pressing / open empty search
    if ch == ord("/"):
        ui["_return_to_home"] = True
        return "search", "", [], 0, False, "", {}

    # Any other printable character: start searching immediately with that character!
    if 32 <= ch <= 126:
        ui["_return_to_home"] = True
        init_c = chr(ch)
        sbucket = sbucket or {}
        _start_suggest(init_c, sbucket)
        return "search", init_c, [], 0, False, "", sbucket

    return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("q"),):
        return "quit", sq, sresults, ssel, ssearching, smsg, sbucket

    # ESC or Tab: switch to Studio Player
    if ch in (27, 9):
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket
        
    # Selection navigation
    if ch in (curses.KEY_DOWN, ord("j")):
        ui["home_row"] = min(5, ui.get("home_row", -1) + 1)
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch in (curses.KEY_UP, ord("k")):
        ui["home_row"] = max(0, ui.get("home_row", 0) - 1)
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch in (curses.KEY_LEFT, ord("h")):
        ui["home_col"] = 0
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket
    if ch in (curses.KEY_RIGHT, ord("l")):
        ui["home_col"] = 1
        return mode, sq, sresults, ssel, ssearching, smsg, sbucket

    # Action selected item on Enter
    if ch in (10, 13, curses.KEY_ENTER):
        row = ui.get("home_row", -1)
        col = ui.get("home_col", 0)
        
        if row == -1:
            ui["_return_to_home"] = True
            return "search", "", [], 0, False, "", {}
            
        if col == 0:
            if row == 0:
                _bg_send("radio")
                ui["viz_toast"] = "SMART RADIO: LAUNCHED"
            elif row == 1:
                recents = _load_recent_history(limit=1)
                if recents and (target := recents[0].get("url") or recents[0].get("title")):
                    _bg_send("play", target)
                    ui["viz_toast"] = f"RESUMING: {recents[0].get('title', 'LAST SESSION')[:30]}"
                else:
                    ui["viz_toast"] = "NO PREVIOUS SESSION FOUND"
                    return mode, sq, sresults, ssel, ssearching, smsg, sbucket
            elif row == 2:
                _bg_send("favs", "play")
                ui["viz_toast"] = "FAVORITES: PLAYING"
            elif row == 3:
                _bg_send("dj", "")
                ui["viz_toast"] = "PIONEER CDJ DECK: READY"
            elif row == 4:
                _bg_send("mood", "lofi beats chill")
                ui["viz_toast"] = "MOOD: LOFI BEATS"
            elif row == 5:
                return "now", sq, sresults, ssel, ssearching, smsg, sbucket
            ui["viz_toast_t"] = time.monotonic()
            return "now", sq, sresults, ssel, ssearching, smsg, sbucket
            
        elif col == 1:
            recents = _load_recent_history(limit=6)
            if row < len(recents):
                rc = recents[row]
                if target := rc.get("url") or rc.get("title"):
                    _bg_send("play", target)
                    ui["viz_toast"] = f"RESUMING: {rc.get('title', 'TRACK')[:30]}"
                    ui["viz_toast_t"] = time.monotonic()
                    return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    # Quick Action Fallbacks (for backwards compat if they still use keyboard shortcuts)
    if ch in (ord("r"), ord("R")):
        _bg_send("radio")
        ui["viz_toast"] = "SMART RADIO: LAUNCHED"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("f"), ord("F")):
        _bg_send("favs", "play")
        ui["viz_toast"] = "FAVORITES: PLAYING"
        ui["viz_toast_t"] = time.monotonic()
        return "now", sq, sresults, ssel, ssearching, smsg, sbucket

    if ch in (ord("t"), ord("T")):
        return "theme", sq, sresults, ssel, ssearching, smsg, sbucket

    # Pressing / open empty search
    if ch == ord("/"):
        ui["_return_to_home"] = True
        return "search", "", [], 0, False, "", {}

    # Any other printable character: start searching immediately with that character!
    if 32 <= ch <= 126:
        ui["_return_to_home"] = True
        init_c = chr(ch)
        sbucket = sbucket or {}
        _start_suggest(init_c, sbucket)
        return "search", init_c, [], 0, False, "", sbucket

    return mode, sq, sresults, ssel, ssearching, smsg, sbucket


def _clean_query(q: str) -> str:
    """Normalize what the user typed into a search query.

    Tolerates the slash-command spellings people try: `/coldplay`,
    `/search coldplay`, `search coldplay` — all search for `coldplay`.
    """
    q = q.strip().lstrip("/").strip()
    if q.lower().startswith("search "):
        q = q[len("search "):].strip()
    return q


def _start_search(query: str, bucket: dict) -> None:
    def worker() -> None:
        try:
            resp = send_cmd("search", query)
            if resp.get("ok"):
                bucket["results"] = (resp.get("data") or {}).get("results", [])
                bucket["msg"] = "" if bucket["results"] else f"no results for {query!r}"
            else:
                bucket["msg"] = resp.get("error", "search failed")
        except Exception as e:  # daemon unreachable, etc.
            bucket["msg"] = str(e)
        bucket["done"] = True
    threading.Thread(target=worker, daemon=True).start()


def _start_suggest(query: str, bucket: dict) -> None:
    """Fetch history-based autocomplete suggestions for the search box."""
    if not query.strip():
        bucket["suggest"] = []
        return

    def worker() -> None:
        try:
            resp = send_cmd("suggest", query)
            bucket["suggest"] = ((resp.get("data") or {}).get("suggestions", [])
                                 if resp.get("ok") else [])
        except Exception:
            bucket["suggest"] = []
    threading.Thread(target=worker, daemon=True).start()


def _play_url(url: str) -> None:
    # Background so the UI stays responsive while the daemon resolves+loads.
    threading.Thread(target=lambda: send_cmd("play", url), daemon=True).start()


def _add_url(url: str) -> None:
    threading.Thread(target=lambda: send_cmd("add", url), daemon=True).start()


def _cycle_repeat(status: dict) -> None:
    cur = status.get("repeat", "off")
    nxt = _REPEAT_ORDER[(_REPEAT_ORDER.index(cur) + 1) % 3] if cur in _REPEAT_ORDER else "all"
    _bg_send("repeat", nxt)


# --- drawing ----------------------------------------------------------------

def _viz_height(h: int, mode: str) -> int:
    if mode == "search":
        return 0
    if mode == "theme":
        return 2
    if h <= 17:
        return 2
    elif h <= 23:
        return 3
    elif h <= 29:
        return 4
    else:
        return 5


def _draw(stdscr, status, h, w, mode, sq, sresults, ssel, ssearching, smsg,
          amp_t: float, ui: dict, cmdq: str = "",
          theme_sel: int = 0, theme_names: list | None = None,
          qfilter: str = "", sbucket: dict | None = None) -> None:
    if mode == "home":
        _draw_home(stdscr, status, ui, h, w, amp_t)
        return

    hide_hdr = bool(ui.get("hide_header"))
    hide_viz = bool(ui.get("hide_viz"))
    hide_ftr = bool(ui.get("hide_footer"))

    if not hide_hdr:
        _draw_header(stdscr, status, w, amp_t)

    layout = ui.get("layout", "studio")
    if layout == "mini" and mode in ("now", "filter", "cmd"):
        _draw_mini_player(stdscr, status, ui, h, w, amp_t)
        return

    header_h = 0 if hide_hdr else 4
    is_dj = bool(status.get("dj_mode"))
    if hide_viz:
        viz_h = 0
    else:
        viz_h = (h - (1 + header_h)) if is_dj else _viz_height(h, mode)

    viz_top = header_h
    if viz_h > 0:
        _draw_amp(stdscr, status, amp_t, w, ui, viz_top=viz_top, viz_h=viz_h, total_h=h)
        sep_row = viz_top + viz_h
        content_top = sep_row + 1
    else:
        sep_row = viz_top
        if hide_hdr and hide_viz:
            content_top = 0
        else:
            content_top = sep_row + 1 if sep_row > 0 else 0

    bottom_limit = h if hide_ftr else (h - 1)

    # Clear content pane background to guarantee universal theme coverage
    if not is_dj and layout != "mini":
        for r in range(content_top, max(content_top + 1, bottom_limit)):
            try:
                stdscr.addstr(r, 0, " " * max(0, w - 2), curses.color_pair(6))
            except curses.error:
                pass

    # Determine whether Dual-Pane Studio layout is active
    is_split = (mode in ("now", "filter", "cmd") and (
        (w >= 80 and layout == "studio") or
        (w >= 50 and (layout == "lyrics" or ui.get("lyr_on")))
    ))
    left_w = int(w * 0.46) if is_split else w
    right_w = (w - left_w - 1) if is_split else 0

    # Section label separator (skip in DJ mode or when both header and viz are hidden)
    if sep_row < h - 1 and mode != "search" and not is_dj and not (hide_hdr and hide_viz):

        err = status.get("error")
        if err:
            try:
                stdscr.addstr(sep_row, 0, _truncate_to_width(f" ✖ {err}", max(1, w - 2)), curses.color_pair(4) | curses.A_BOLD)
            except curses.error:
                pass
        elif is_split:
            cur_idx = status.get("current_index", -1)
            q_len = status.get("queue_len", 0)
            q_pos = f"{cur_idx + 1 if cur_idx >= 0 else 0}/{q_len}"
            toast = ui.get("viz_toast")
            toast_t = ui.get("viz_toast_t", 0.0)
            if toast and (time.monotonic() - toast_t) < 1.8:
                left_tag = f" ✦ {toast.upper()} ✦ "
            elif qfilter:
                left_tag = f" ♯ QUEUE ({q_pos}) · filter: {qfilter} "
            else:
                cur_m = ui.get("viz_mode") or _visualizer()
                left_tag = f" ♯ QUEUE ({q_pos}) · {cur_m.upper()} "

            left_tag_w = _display_width(left_tag)
            left_fill = max(0, left_w - left_tag_w)
            left_bar = _truncate_to_width(left_tag + "─" * left_fill, left_w)
            lw_curr = _display_width(left_bar)
            if lw_curr < left_w:
                left_bar += "─" * (left_w - lw_curr)

            lines = ui.get("lyr_lines", [])
            is_synced = any(ln.get("synced", True) and ln.get("start") is not None for ln in lines)
            off = ui.get("lyr_offset", 0.0)
            off_str = f" [{off:+.2f}s]" if abs(off) > 0.01 else ""
            if ui.get("lyr_loading"):
                right_tag = " [● LOADING LYRICS…] "
            elif is_synced:
                right_tag = f" [● LIVE SYNCED KARAOKE{off_str}] "
            elif lines:
                right_tag = " [● LYRICS] "
            else:
                right_tag = " [LYRICS] "

            right_tag_w = _display_width(right_tag)
            right_fill = max(0, right_w - right_tag_w)
            right_bar = _truncate_to_width(right_tag + "─" * right_fill, right_w)
            rw_curr = _display_width(right_bar)
            if rw_curr < right_w:
                right_bar += "─" * (right_w - rw_curr)

            full_sep = _truncate_to_width(left_bar + "┬" + right_bar, max(1, w - 2))
            try:
                stdscr.addstr(sep_row, 0, full_sep, curses.color_pair(1))
            except curses.error:
                pass
        else:
            toast = ui.get("viz_toast")
            toast_t = ui.get("viz_toast_t", 0.0)
            if toast and (time.monotonic() - toast_t) < 1.8:
                label = f"✦ {toast.upper()} ✦"
            elif mode == "theme":
                label = "🎨 THEME SELECTOR"
            elif qfilter:
                label = f"QUEUE  ·  filter: {qfilter}"
            elif layout == "lyrics" or ui.get("lyr_on"):
                lines = ui.get("lyr_lines", [])
                is_synced = any(ln.get("synced", True) and ln.get("start") is not None for ln in lines)
                off = ui.get("lyr_offset", 0.0)
                off_str = f" [{off:+.2f}s]" if abs(off) > 0.01 else ""
                label = f"LIVE SYNCED KARAOKE{off_str}" if is_synced else "LYRICS"
            else:
                cur_m = ui.get("viz_mode") or _visualizer()
                label = f"QUEUE  ·  {cur_m.upper()}"
            sep = _truncate_to_width(f" {label} " + "─" * max(0, w - _display_width(label) - 3), max(1, w - 2))
            try:
                stdscr.addstr(sep_row, 0, sep, curses.color_pair(1))
            except curses.error:
                pass

    if mode == "search":
        _draw_search(stdscr, h, w, sq, sresults, ssel, ssearching, smsg, sbucket, top=content_top)
    elif mode == "theme":
        _draw_theme_picker(stdscr, h, w, theme_sel, theme_names or list(_THEMES), top=content_top)
        try:
            stdscr.addstr(h - 1, 0, _truncate_to_width("↑/↓ browse (live) · enter apply · esc cancel", max(1, w - 2)),
                          curses.color_pair(6) | curses.A_DIM)
        except curses.error:
            pass
    elif is_dj:
        # Full-screen DJ deck already drew itself via _draw_amp/_draw_dj_deck_tui.
        # Just stamp the keybind hint on the very last row.
        try:
            hint = " 🎧 [s/S] scratch · [e/E] filter · [b/B] bass drop · [f/F] fade next · [J] exit DJ "

            stdscr.addstr(h - 1, 0, _truncate_to_width(hint, max(1, w - 2)),
                          curses.color_pair(1) | curses.A_BOLD)
        except curses.error:
            pass

    elif is_split:
        _draw_queue(stdscr, status, h, w, ui["qsel"], qfilter, top=content_top, left=0, max_w=left_w, bottom=bottom_limit, ui=ui)
        for r in range(content_top, max(content_top + 1, bottom_limit)):
            try:
                stdscr.addstr(r, left_w, "│", curses.color_pair(1))
            except curses.error:
                pass
        _draw_lyrics(stdscr, status, ui, h, w, top=content_top, left=left_w + 1, max_w=right_w, bottom=bottom_limit)
        if mode == "cmd":
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width(":" + cmdq + "_", max(1, w - 2)),
                              curses.A_BOLD | curses.color_pair(3))
            except curses.error:
                pass
        elif mode == "filter":
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width("type to filter · enter keep · esc clear", max(1, w - 2)),
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass
        elif not hide_ftr:
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width(_NOW_HELP, max(1, w - 2)),
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass
    elif layout == "lyrics" or (ui.get("lyr_on") and layout != "studio"):
        l_w = int(w * 0.46)
        r_w = max(1, w - l_w - 1)
        _draw_queue(stdscr, status, h, w, ui["qsel"], qfilter, top=content_top, left=0, max_w=l_w, bottom=bottom_limit, ui=ui)
        for r in range(content_top, max(content_top + 1, bottom_limit)):
            try:
                stdscr.addstr(r, l_w, "│", curses.color_pair(1))
            except curses.error:
                pass
        _draw_lyrics(stdscr, status, ui, h, w, top=content_top, left=l_w + 1, max_w=r_w, bottom=bottom_limit)
        if not hide_ftr:
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width("space pause · tab layout · n/p next/prev · v viz · +/- vol · l/esc back · q quit", max(1, w - 2)),
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass
    else:
        _draw_queue(stdscr, status, h, w, ui["qsel"], qfilter, top=content_top, bottom=bottom_limit, ui=ui)
        if mode == "cmd":
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width(":" + cmdq + "_", max(1, w - 2)),
                              curses.A_BOLD | curses.color_pair(3))
            except curses.error:
                pass
        elif mode == "filter":
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width("type to filter · enter keep · esc clear", max(1, w - 2)),
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass
        elif not hide_ftr:
            try:
                stdscr.addstr(h - 1, 0, _truncate_to_width(_NOW_HELP, max(1, w - 2)),
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass


def _draw_lyrics(stdscr, status: dict, ui: dict, h: int, w: int, top: int = 6,
                 left: int = 0, max_w: int | None = None, bottom: int | None = None) -> None:
    """Karaoke-style lyrics pane with zero-latency audio clock interpolation,
    vocal cadence modeling, intro countdown, and live sync offset."""
    if left <= 0:
        split_w = int(w * 0.46) if w >= 50 else (w // 2)
        left = split_w + 1
        if max_w is None:
            max_w = max(1, w - left - 1)
    if bottom is None:
        bottom = h if ui.get("hide_footer") else (h - 1)
    window = max(0, bottom - top)
    if window <= 0:
        return
    pane_w = max(1, min(max_w - 1 if max_w is not None else (w - 1 - left), w - 1 - left))

    # Explicitly clear lyrics pane area to prevent leftover artifacts from previous frames
    for r in range(top, top + window):
        try:
            stdscr.addstr(r, left, " " * pane_w, curses.color_pair(6))
        except curses.error:
            pass
    if ui.get("lyr_loading"):
        try:
            stdscr.addstr(top, left, _truncate_to_width("  loading lyrics…", pane_w), curses.color_pair(6) | curses.A_DIM)
        except curses.error:
            pass
        return
    lines = ui.get("lyr_lines", [])
    if not lines:
        note = ui.get("lyr_note") or "no lyrics available"
        note = note.replace("\r", "").replace("\n", "").replace("\t", " ")
        try:
            stdscr.addstr(top, left, _truncate_to_width("  " + note, pane_w), curses.color_pair(4))
        except curses.error:
            pass
        return

    is_synced = any(ln.get("synced", True) and ln.get("start") is not None for ln in lines)
    pos = _get_live_position(status, ui)

    if is_synced:
        cur = _cur_lyr_line(status, ui, pos=pos)

        # ── INTRO STATE (playback before first vocal line) ──
        if cur == -1:
            first_s = lines[0].get("start", 0.0)
            rem = max(0.0, first_s - pos)
            pulse_idx = int((time.monotonic() * 2.5) % 3)
            dots = "● " * (pulse_idx + 1) + "○ " * (2 - pulse_idx)
            off = ui.get("lyr_offset", 0.0)
            off_tag = f"  [{off:+.2f}s]" if abs(off) > 0.01 else ""
            intro_msg = _truncate_to_width(f"  ♫ [INTRO]  vocals in {int(round(rem))}s  {dots.strip()}{off_tag}", pane_w)
            try:
                stdscr.addstr(top, left, intro_msg, curses.color_pair(5) | curses.A_BOLD)
            except curses.error:
                pass
            for i in range(0, min(len(lines), window - 1)):
                row = top + 1 + i
                clean_t = lines[i]["text"].replace("\r", "").replace("\n", "").replace("\t", " ")
                text = _truncate_to_width("  " + clean_t, pane_w)
                attr = curses.color_pair(6)
                if i > 2:
                    attr |= curses.A_DIM
                try:
                    stdscr.addstr(row, left, text, attr)
                except curses.error:
                    pass
            return

        # ── ACTIVE PLAYBACK & KARAOKE SWEEP ──
        start = max(0, cur - window // 2)
        for i in range(start, min(len(lines), start + window)):
            row = top + (i - start)
            text_raw = lines[i]["text"].replace("\r", "").replace("\n", "").replace("\t", " ")
            pad = "  "
            text_disp = _truncate_to_width(pad + text_raw, pane_w)
            ln = lines[i]
            if i == cur:
                start_t = ln.get("start", 0.0)
                end_t = ln.get("end", start_t + 1.0)
                next_t = ln.get("next_start", end_t)
                dur = max(0.001, end_t - start_t)

                if pos < start_t:
                    frac = 0.0
                elif pos <= end_t:
                    frac = min(1.0, max(0.0, (pos - start_t) / dur))
                else:
                    frac = 1.0

                n_raw = int(round(frac * len(text_raw)))
                n_raw = max(0, min(len(text_raw), n_raw))
                n_chars = len(pad) + n_raw if n_raw > 0 else 0
                n_chars = min(len(text_disp), n_chars)

                part_rev = text_disp[:n_chars]
                part_bold = text_disp[n_chars:]
                w_rev = _display_width(part_rev)
                w_bold = _display_width(part_bold)

                try:
                    if w_rev > 0:
                        stdscr.addstr(row, left, part_rev, curses.color_pair(5) | curses.A_REVERSE)
                    if w_bold > 0 and (left + w_rev + w_bold <= w - 1):
                        stdscr.addstr(row, left + w_rev, part_bold, curses.color_pair(5) | curses.A_BOLD)

                    # Subtle beat pulse during instrumental pause between lines
                    if pos > end_t and (next_t - pos) >= 1.2:
                        pulse = int((time.monotonic() * 2.0) % 3)
                        p_str = " ·" * (pulse + 1)
                        p_w = _display_width(p_str)
                        col_p = left + w_rev + w_bold + 1
                        if col_p + p_w <= (left + pane_w) and col_p + p_w < w:
                            stdscr.addstr(row, col_p, p_str, curses.color_pair(5) | curses.A_DIM)
                except curses.error:
                    pass
            elif i < cur:
                # Past lines: Dimmed
                try:
                    stdscr.addstr(row, left, text_disp, curses.color_pair(6) | curses.A_DIM)
                except curses.error:
                    pass
            else:
                # Upcoming lines
                attr = curses.color_pair(6)
                if (i - cur) > 2:
                    attr |= curses.A_DIM
                try:
                    stdscr.addstr(row, left, text_disp, attr)
                except curses.error:
                    pass
    else:
        # Authentic plain unsynced lyrics — NO fake timestamps, NO fake sweeps
        scroll = max(0, min(max(0, len(lines) - window), ui.get("lyr_scroll", 0)))
        for i in range(scroll, min(len(lines), scroll + window)):
            row = top + (i - scroll)
            clean_t = lines[i]["text"].replace("\r", "").replace("\n", "").replace("\t", " ")
            text = _truncate_to_width("  " + clean_t, pane_w)
            try:
                stdscr.addstr(row, left, text, curses.color_pair(6))
            except curses.error:
                pass


def _draw_dj_deck_tui(stdscr, status: dict, amp_t: float, w: int,
                      viz_top: int, total_h: int) -> None:
    """Full-screen Pioneer CDJ/DDJ-style dual deck console drawn in DJ mode.

    Takes the entire terminal from viz_top → total_h-2.
    Layout:
      LED light strip
      Deck A title | Mixer header | Deck B title
      [Platter rings] | [EQ/VU] | [Platter rings]
      Waveform strip A | Crossfader | Waveform strip B
      Progress/time   | BPM sync  | Pitch/cue
      Bottom borders
      Performance pads row
      LED light strip
    """
    aw = max(1, w - 2)
    state      = status.get("state", "idle")
    is_playing = state == "playing"
    pos        = float(status.get("position", 0) or 0)
    dur        = float(status.get("duration", 1) or 1)
    speed      = float(status.get("speed", 1.0) or 1.0)
    vol        = int(status.get("volume", 80) or 80)

    cur_idx      = status.get("current_index", 0) or 0
    queue        = status.get("queue") or []
    deck_a_title = (status.get("title") or "NO TRACK").upper()
    deck_b_title = (queue[cur_idx + 1]["title"]
                    if cur_idx + 1 < len(queue) else "CUE NEXT").upper()

    bpm       = int((124 + ((cur_idx * 7 + int(pos)) % 16)) * speed)
    pitch_pct = (speed - 1.0) * 100.0
    t         = amp_t

    # ── helper: safe addstr ──────────────────────────────────────────────────
    C_H  = curses.color_pair(1) | curses.A_BOLD   # white bold
    C_G  = curses.color_pair(2) | curses.A_BOLD   # green bold  (deck A)
    C_C  = curses.color_pair(3) | curses.A_BOLD   # cyan bold   (mixer)
    C_Y  = curses.color_pair(5) | curses.A_BOLD   # yellow bold (deck B)
    C_R  = curses.color_pair(4) | curses.A_BOLD   # red bold    (leds / alert)
    C_D  = curses.color_pair(6) | curses.A_DIM    # dim

    def put(row: int, col: int, text: str, attr=None) -> None:
        if row < viz_top or row >= total_h - 1 or col >= aw:
            return
        text = _truncate_to_width(text, max(0, aw - col))
        if not text:
            return
        try:
            stdscr.addstr(row, col, text, attr if attr is not None else C_C)
        except curses.error:
            pass

    def fill(row: int, ch: str = " ", attr=None) -> None:
        if row < viz_top or row >= total_h - 1:
            return
        try:
            stdscr.addstr(row, 0, _truncate_to_width(ch * aw, aw), attr if attr is not None else C_D)
        except curses.error:
            pass

    # ── animation helpers ────────────────────────────────────────────────────
    def vu_bar(phase: float, length: int = 8) -> str:
        v = (math.sin(t * 7.0 + phase) + 1.0) / 2.0 if is_playing else 0.08
        n = int(v * length)
        return "▓" * n + "░" * (length - n)

    def waveform(phase_off: float, length: int) -> str:
        chars = "▁▂▃▄▅▆▇█▇▆▅▄▃▂▁"
        if not is_playing:
            return "▂" * length
        result = []
        for i in range(length):
            v  = math.sin(t * 4.2 + i * 0.38 + phase_off) * 0.6
            v += math.sin(t * 9.1 + i * 0.7  + phase_off) * 0.4
            result.append(chars[int((v + 1.0) / 2.0 * (len(chars) - 1))])
        return "".join(result)

    def progress_bar(length: int) -> str:
        p = min(1.0, pos / max(1, dur))
        n = int(p * length)
        return "━" * max(0, n - 1) + ("◆" if n > 0 else "") + "─" * max(0, length - n)

    def fmt_t(s: float) -> str:
        s = int(s); return f"{s // 60:02d}:{s % 60:02d}"

    PLATTER_FRAMES = [
        ["  ╭─────╮  ", " ╱ ◜─◝  ╲ ", "│ │  ◈  │ │", " ╲ ◟─◞  ╱ ", "  ╰─────╯  "],
        ["  ╭─────╮  ", " ╱  ◠─◝ ╲ ", "│ │  ◈  │ │", " ╲  ◡─◞ ╱ ", "  ╰─────╯  "],
        ["  ╭─────╮  ", " ╱  ─◝◜ ╲ ", "│ │  ◈  │ │", " ╲  ─◞◟ ╱ ", "  ╰─────╯  "],
        ["  ╭─────╮  ", " ╱  ◝◜─ ╲ ", "│ │  ◈  │ │", " ╲  ◞◟─ ╱ ", "  ╰─────╯  "],
    ]
    PLATTER_H = 5
    PLATTER_W = 12

    spin_frame_a = int(t * 10) % len(PLATTER_FRAMES)
    spin_frame_b = int(t *  9.7) % len(PLATTER_FRAMES)

    # Layout columns
    avail   = total_h - viz_top - 1
    if avail < 6 or aw < 36:
        fill(viz_top, " ")
        put(viz_top, 0, f" DJ  A:{deck_a_title[:24]}  ⟺  B:{deck_b_title[:24]}", C_H)
        return

    deck_w  = max(14, (aw - 12) // 2)
    mix_w   = aw - 2 * deck_w
    ax      = 0
    mx      = deck_w
    bx      = deck_w + mix_w

    row = viz_top

    # ── clear zone ───────────────────────────────────────────────────────────
    for r in range(viz_top, total_h - 1):
        fill(r)

    # ── TOP LED STRIP ────────────────────────────────────────────────────────
    LED = "◆◇◈●○◉⊙◎"
    if is_playing:
        led = "".join(
            LED[int((math.sin(t * 6 + i * 2 * math.pi / aw) + 1) / 2 * (len(LED) - 1))]
            for i in range(aw)
        )
        put(row, 0, led[:aw], C_G)
    else:
        put(row, 0, ("·" * aw)[:aw], C_D)
    row += 1

    # ── DECK HEADER BOXES ────────────────────────────────────────────────────
    put(row, ax, ("╔" + "═" * (deck_w - 2) + "╗")[:deck_w], C_H)
    put(row, mx, ("╔" + "═" * (mix_w  - 2) + "╗")[:mix_w],  C_H)
    put(row, bx, ("╔" + "═" * (deck_w - 2) + "╗")[:deck_w], C_H)
    row += 1

    # deck A status line
    st_a = "▶ PLAYING" if is_playing else "■ PAUSED "
    st_b = "▶  CUED  "
    inner = deck_w - 4
    da_head = f"║ A {st_a:<{inner}} ║"
    db_head = f"║ B {st_b:<{inner}} ║"
    mx_head = f"║ {'MIXER':^{mix_w - 4}} ║"
    put(row, ax, da_head[:deck_w], C_G if is_playing else C_D)
    put(row, mx, mx_head[:mix_w],  C_C)
    put(row, bx, db_head[:deck_w], C_Y)
    row += 1

    # track name
    ta = deck_a_title[:inner]
    tb = deck_b_title[:inner]
    put(row, ax, f"║ ♫ {ta:<{inner}} ║"[:deck_w], C_G if is_playing else C_D)
    put(row, mx, f"║ {'BPM ' + str(bpm):^{mix_w - 4}} ║"[:mix_w], C_C)
    put(row, bx, f"║ ♫ {tb:<{inner}} ║"[:deck_w], C_Y)
    row += 1

    # ── PLATTERS ─────────────────────────────────────────────────────────────
    pa = PLATTER_FRAMES[spin_frame_a] if is_playing else PLATTER_FRAMES[0]
    pb = PLATTER_FRAMES[spin_frame_b] if is_playing else PLATTER_FRAMES[0]
    plat_off_a = max(0, (deck_w - PLATTER_W) // 2)
    plat_off_b = max(0, (deck_w - PLATTER_W) // 2)

    eq_labels = ["HI ", "MID", "LOW", "VOL", "   "]
    for pi in range(PLATTER_H):
        if row >= total_h - 2:
            break
        # borders
        put(row, ax, "║", C_H)
        put(row, ax + deck_w - 1, "║", C_H)
        put(row, bx, "║", C_H)
        put(row, bx + deck_w - 1, "║", C_H)
        # platter art
        put(row, ax + plat_off_a, pa[pi][:PLATTER_W], C_G if is_playing else C_D)
        put(row, bx + plat_off_b, pb[pi][:PLATTER_W], C_Y)
        # mixer column: EQ knobs + VU
        eq_lbl = eq_labels[pi] if pi < len(eq_labels) else "   "
        vu      = vu_bar(pi * 1.1, 6)
        if pi == 3:  # vol fader
            gain_n  = int((vol / 130.0) * 8)
            vu      = "▓" * gain_n + "░" * (8 - gain_n)
            vu      = vu[:8]
            mx_line = f"║ {eq_lbl}[{vu}]║"
        elif pi == 4:  # crossfader
            xf_n    = int((math.sin(t * 0.25) + 1) / 2 * (mix_w - 8))
            xf_bar  = "─" * xf_n + "◆" + "─" * max(0, mix_w - 8 - xf_n)
            mx_line = f"║[{xf_bar[:mix_w - 4]}]║"
        else:
            mx_line = f"║ {eq_lbl}[{vu_bar(pi * 1.1, mix_w - 8)[:mix_w - 8]}]║"
        put(row, mx, mx_line[:mix_w], C_C)
        row += 1

    # ── WAVEFORM ROW ─────────────────────────────────────────────────────────
    if row < total_h - 4:
        ww  = deck_w - 2
        wfa = waveform(0.0,   ww)
        wfb = waveform(math.pi, ww)
        put(row, ax, f"║{wfa[:ww]}║"[:deck_w], C_G)
        put(row, bx, f"║{wfb[:ww]}║"[:deck_w], C_Y)
        put(row, mx, f"║{'─' * (mix_w - 2)}║"[:mix_w], C_C)
        row += 1

    # ── PROGRESS + TIME ───────────────────────────────────────────────────────
    if row < total_h - 3:
        pb_w   = deck_w - 12
        prog   = progress_bar(max(1, pb_w))
        t_a    = fmt_t(pos)
        t_d    = fmt_t(dur)
        put(row, ax, f"║ {t_a} {prog[:pb_w]} {t_d} ║"[:deck_w],    C_G if is_playing else C_D)
        put(row, bx, f"║  PITCH: {pitch_pct:+.1f}%  CUE READY  ║"[:deck_w], C_Y)
        put(row, mx, f"║ {'⚡ SYNC':^{mix_w - 4}} ║"[:mix_w], C_C)
        row += 1

    # ── BOTTOM BORDERS ────────────────────────────────────────────────────────
    if row < total_h - 2:
        put(row, ax, ("╚" + "═" * (deck_w - 2) + "╝")[:deck_w], C_H)
        put(row, mx, ("╚" + "═" * (mix_w  - 2) + "╝")[:mix_w],  C_H)
        put(row, bx, ("╚" + "═" * (deck_w - 2) + "╝")[:deck_w], C_H)
        row += 1

    # ── PERFORMANCE PADS ──────────────────────────────────────────────────────
    if row < total_h - 1:
        pads    = ["CUE1", "CUE2", "CUE3", "CUE4", "LOOP", "SMPL", "FX-1", "FX-2"]
        beat    = is_playing and (int(t * bpm / 60) % 2 == 0)
        pad_str = " ".join(
            f"[{'◆' if beat and i % 3 == 0 else '·'}{p}]"
            for i, p in enumerate(pads)
        )
        put(row, 0, f" PADS: {pad_str}"[:aw], C_Y if beat else C_D)
        row += 1

    # ── BOTTOM LED STRIP ──────────────────────────────────────────────────────
    if row < total_h - 1:
        if is_playing:
            bot_led = "".join(
                LED[int((math.sin(t * 8 + i * 2 * math.pi / aw + math.pi) + 1) / 2 * (len(LED) - 1))]
                for i in range(aw)
            )
            put(row, 0, bot_led[:aw], C_R)
        else:
            put(row, 0, ("·" * aw)[:aw], C_D)





# ═══════════════════════════════════════════════════════════════════════════
#  VISUALIZER ENGINE
#
#  A dither-first suite. Every mode builds a 2-D audio field and quantises it
#  through an ordered-dither threshold matrix, so the whole set shares one
#  film-grain / halftone texture instead of being eight unrelated bar charts.
# ═══════════════════════════════════════════════════════════════════════════

# ── Ordered-dither threshold matrices ───────────────────────────────────────
_BAYER4 = (
    (0,  8,  2, 10),
    (12, 4, 14,  6),
    (3, 11,  1,  9),
    (15, 7, 13,  5),
)
_BAYER8 = (
    ( 0, 32,  8, 40,  2, 34, 10, 42),
    (48, 16, 56, 24, 50, 18, 58, 26),
    (12, 44,  4, 36, 14, 46,  6, 38),
    (60, 28, 52, 20, 62, 30, 54, 22),
    ( 3, 35, 11, 43,  1, 33,  9, 41),
    (51, 19, 59, 27, 49, 17, 57, 25),
    (15, 47,  7, 39, 13, 45,  5, 37),
    (63, 31, 55, 23, 61, 29, 53, 21),
)

# Glyph ramps the quantizer selects from, light -> solid.
_RAMP_FINE   = " ░▒▓█"        # 5 levels - the workhorse for dithered fields

_VIZ_DEFAULT = "scope"
_VIZ_MODES = (
    # ── first set: the reference sheet ──
    "scope", "sunburst", "timeline", "vector", "harvest",
    "bars", "matrix", "vu", "ripple", "spectrogram",
    # ── second set: dithered, each reading a measured property ──
    "kaleido", "terrace", "orbit", "pulse", "stems",
    "tilt", "comb", "phasegram", "barcode", "onsets",
)

# Names that are no longer live, mapped onto their closest replacement so a
# saved config or a stale keypress still lands on a real instrument.
#
# INVARIANT: no key here may also be a live mode name. `_draw_amp` applies this
# map to whatever mode is configured, so a live name used as a key silently
# remapped the mode -- "matrix" resolved to "harvest" and both drew the same
# picture. `tests/test_visualizers.py` enforces that.
_VIZ_LEGACY = {
    "spectrum": "bars", "oscilloscope": "scope", "waterfall": "spectrogram",
    "dither": "ripple", "radial": "sunburst", "phasescope": "vector",
    "plasma": "spectrogram",
    # older aliases, by what they actually displayed
    "stereo": "vu", "xpspectrum": "bars", "winamp": "bars", "winxp": "bars",
    "wave": "ripple", "eq": "bars", "spectrum_eq": "bars", "aurora": "sunburst",
    "dna": "vector", "halftone": "harvest", "halide": "harvest",
    "hyperdrive": "matrix", "cyberpunk": "matrix", "fire": "matrix",
    "grain": "matrix", "sandgrain": "matrix", "chladni": "spectrogram",
    "bliss": "spectrogram", "blueprint": "ripple", "vibecoder": "timeline",
    "xpdreams": "sunburst", "chladni": "comb",
}

# The modes that draw a frequency spectrum, and so are expected to change when
# the measured bands change. The others are time-domain instruments (a scope, a
# goniometer, a VU) and legitimately have no spectrum to read -- they still
# follow level and beat.
_VIZ_SPECTRUM_MODES = ("sunburst", "harvest", "bars", "matrix", "spectrogram",
                       "kaleido", "terrace", "orbit", "comb", "phasegram",
                       "barcode")

_VIZ_PAUSE_LABEL = {
    "scope":        "CRT SCOPE · HELD",
    "sunburst":     "RADIAL BURST · PAUSED",
    "timeline":     "TIMELINE · PAUSED",
    "vector":       "VECTOR SCOPE · FROZEN",
    "harvest":      "DOT MATRIX · HOLD",
    "bars":         "BAR ANALYZER · PAUSED",
    "matrix":       "GRID ANALYZER · HELD",
    "vu":           "VU METERS · STANDBY",
    "ripple":       "PHOSPHOR SCOPE · HOLD",
    "spectrogram":  "SPECTROGRAM · FROZEN",
    "kaleido":      "KALEIDOSCOPE · HELD",
    "terrace":      "CHANNEL TERRACES · HELD",
    "orbit":        "TEMPO ORBIT · LOCKED",
    "pulse":        "ONSET SHOCKWAVE · LIVE",
    "stems":        "BAND STEMS · LO/MID/HI",
    "tilt":         "SPECTRAL TILT · HELD",
    "comb":         "HARMONIC COMB · HELD",
    "phasegram":    "PHASEGRAM · ACCUMULATING",
    "barcode":      "SPECTRUM BARCODE · SCROLL",
    "onsets":       "ONSET TRACE · BEAT TICKED",
}


# ── Deterministic noise ─────────────────────────────────────────────────────
def _fnv1a(s: str) -> int:
    """Stable FNV-1a hash. Unlike hash() this is identical across runs, so a
    track always gets the same grain pattern and the same tempo."""
    h = 2166136261
    for b in s.encode("utf-8", "ignore"):
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def _n2(x: int, y: int, z: int, seed: int) -> float:
    """Deterministic 0..1 hash noise. The grain substrate for every mode."""
    n = (x * 374761393 + y * 668265263 + z * 2654435761 + seed * 40503) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((n ^ (n >> 16)) & 0xFFFFFF) * (1.0 / 0x1000000)


# ── Dither quantization ─────────────────────────────────────────────────────
def _thr4(x: int, y: int) -> float:
    """Bayer 4x4 threshold in [0,1) for a canvas cell."""
    return (_BAYER4[y & 3][x & 3] + 0.5) * 0.0625


def _thr8(x: int, y: int) -> float:
    """Bayer 8x8 threshold in [0,1) for a canvas cell."""
    return (_BAYER8[y & 7][x & 7] + 0.5) * (1.0 / 64.0)


def _dither_lvl(v: float, thr: float, levels: int) -> int:
    """Ordered-dither a 0..1 value into 0..levels against a 0..1 threshold.

    A higher threshold pushes the sample down, which is what produces the
    characteristic cross-hatched gradients instead of banded contours. The
    bucket width is levels+1 so a fully bright sample still straddles the top
    two glyphs -- clamping at `levels` would collapse the highlights into a
    solid slab and throw the halftone away.
    """
    q = v * (levels + 1) - thr
    if q < 0.0:
        return 0
    if q > levels:
        return levels
    return int(q)


def _dither_glyph(v: float, thr: float, ramp: str) -> str:
    """Quantize v into `ramp`, clamping so a ramp can never be indexed past its end."""
    lvl = _dither_lvl(v, thr, len(ramp) - 1)
    return ramp[lvl] if 0 <= lvl < len(ramp) else ramp[0]


def _spectrum(n: int, t: float, seed: int, kick: float, snare: float,
              amp: float) -> list:
    """Log-spaced reactive pseudo-spectrum: n bands in 0..1, bass -> air."""
    out = []
    for i in range(n):
        f = i / max(1, n - 1)
        if f < 0.22:
            v = (0.52 + 0.48 * math.sin(t * 3.8 + i * 0.70 + seed * 1e-4)) * (0.45 + 0.95 * kick)
        elif f < 0.58:
            v = (0.40 + 0.35 * math.sin(t * 5.4 + i * 0.95) + 0.25 * math.cos(t * 2.2 - i * 0.40)) * (0.50 + 0.65 * snare)
        elif f < 0.85:
            v = (0.32 + 0.42 * math.sin(t * 9.2 + i * 1.40) + 0.20 * math.sin(t * 3.6)) * (0.40 + 0.60 * ((kick + snare) * 0.5))
        else:
            v = (0.24 + 0.46 * math.sin(t * 14.5 + i * 1.85 + seed * 1e-3)) * (0.35 + 0.65 * kick)
        v *= 1.0 - 0.25 * f * f
        out.append(min(1.0, max(0.0, v * amp)))
    return out


# ── Curses plumbing ─────────────────────────────────────────────────────────
def _luma(levels: int = 6) -> tuple:
    """Brightness ramp (dark -> bright) built fresh each frame from the active
    theme's color pairs, so live theme switches are picked up immediately."""
    base = (
        curses.color_pair(6) | curses.A_DIM,   # 0  shadow / graticule
        curses.color_pair(6),                  # 1  faint body
        curses.color_pair(3),                  # 2  accent
        curses.color_pair(3) | curses.A_BOLD,  # 3  mid
        curses.color_pair(5) | curses.A_BOLD,  # 4  bright
        curses.color_pair(2) | curses.A_BOLD,  # 5  hot core / peak
    )
    if levels <= len(base):
        return base[:levels]
    return base + (base[-1],) * (levels - len(base))


def _lvl_pick(ramp: tuple, v: float) -> int:
    """Map a 0..1 value onto a brightness-ramp index."""
    i = int(v * len(ramp))
    if i < 0:
        return 0
    if i >= len(ramp):
        return len(ramp) - 1
    return i


def _put(stdscr, y: int, x: int, text: str, attr: int, max_w: int) -> None:
    """Width-safe addstr that can never raise or spill past max_w columns."""
    if max_w <= 0 or y < 0:
        return
    t = _truncate_to_width(text, max_w)
    if not t:
        return
    try:
        stdscr.addstr(y, x, t, attr)
    except curses.error:
        pass


def _blit(stdscr, y: int, chars: list, attrs: list, aw: int) -> None:
    """Render one row of per-cell glyphs, collapsing equal-attribute neighbours
    into runs. A dithered field with per-cell shading costs a handful of
    addstr calls per row instead of one per cell."""
    n = min(len(chars), aw)
    i = 0
    while i < n:
        j = i + 1
        while j < n and attrs[j] == attrs[i]:
            j += 1
        _put(stdscr, y, i, "".join(chars[i:j]), attrs[i], n - i)
        i = j


class _VizCtx:
    """Per-frame context handed to every renderer."""

    __slots__ = ("scr", "ui", "t", "state", "paused", "mode", "aw", "h", "top",
                 "vol", "amp", "kick", "snare", "seed", "bps", "bands",
                 "phase", "low", "mid", "high", "centroid", "flat", "_ramp")

    def __init__(self, scr, ui, t, state, mode, aw, h, top,
                 vol, amp, kick, snare, seed, bps, bands=None, phase=0.0,
                 low=0.0, mid=0.0, high=0.0, centroid=0.5, flat=0.0):
        self.scr = scr
        self.ui = ui
        self.t = t
        self.state = state
        self.paused = (state == "paused")
        self.mode = mode
        self.aw = aw
        self.h = h
        self.top = top
        self.vol = vol
        self.amp = amp
        self.kick = kick
        self.snare = snare
        self.seed = seed
        self.bps = bps
        self.bands = bands
        # Measured musical properties. Defaults are what the modelled path
        # produces, so a mode that reads them behaves sensibly without a tap.
        self.phase = phase
        self.low = low
        self.mid = mid
        self.high = high
        self.centroid = centroid
        self.flat = flat
        self._ramp = None

    @property
    def ramp(self) -> tuple:
        if self._ramp is None:
            self._ramp = _luma(6)
        return self._ramp

    def row(self, i: int) -> int:
        return self.top + i

    def state_list(self, key: str, size: int, fill=0.0):
        """Fetch or (re)allocate a per-frame physics buffer stored on `ui`."""
        v = self.ui.get(key)
        if not isinstance(v, list) or len(v) != size:
            v = [fill] * size
            self.ui[key] = v
        return v


# ═══════════════════════════════════════════════════════════════════════════
#  SHARED STATES
# ═══════════════════════════════════════════════════════════════════════════
def _viz_idle(c: _VizCtx) -> None:
    """Idle: dithered silver dust drifting in the developer bath."""
    ramp = c.ramp
    fr = int(c.t * 6.0)
    for y in range(c.h):
        chars, attrs = [], []
        for x in range(c.aw):
            n = _n2(x, y, fr, c.seed)
            drift = (math.sin(c.t * 0.6 + x * 0.05 + y * 0.31) + 1.0) * 0.5
            v = n * (0.10 + 0.24 * drift)
            if v > _thr8(x, y) * 0.30:
                bright = v > 0.34
                chars.append("⁘" if bright else "·")
                attrs.append(ramp[1] if bright else ramp[0])
            else:
                chars.append(" ")
                attrs.append(ramp[0])
        _blit(c.scr, c.row(y), chars, attrs, c.aw)


def _viz_loading(c: _VizCtx) -> None:
    """Loading: a dithered developer's sweep blooming out of the emulsion."""
    ramp = c.ramp
    sweep = ((c.t * 0.55) % 1.0) * (c.aw + 10.0) - 5.0
    fr = int(c.t * 30.0)
    for y in range(c.h):
        chars, attrs = [], []
        ny = abs(y - (c.h - 1) * 0.5) / max(0.5, (c.h - 1) * 0.5)
        for x in range(c.aw):
            d = x - sweep
            core = math.exp(-(d * d) / 12.0)
            halo = math.exp(-(d * d) / 90.0)
            v = (core * 0.95 + halo * 0.45) * (1.0 - ny * 0.42) * (0.5 + 0.65 * c.amp)
            v += _n2(x, y, fr, c.seed) * 0.10
            v = min(1.0, v)
            thr = _thr8(x, y)
            if v > 0.74:
                ch, a = "█", ramp[5]
            elif v > thr:
                ch, a = "▒", ramp[3]
            elif v > thr * 0.5:
                ch, a = "░", ramp[1]
            else:
                ch, a = " ", ramp[0]
            chars.append(ch)
            attrs.append(a)
        _blit(c.scr, c.row(y), chars, attrs, c.aw)


def _viz_badge(c: _VizCtx, label: str) -> None:
    """Centred reverse-video pause plate, clipped to the container."""
    badge = f" [ {label} ] "
    col = max(0, (c.aw - _display_width(badge)) // 2)
    _put(c.scr, c.row(min(c.h - 1, max(0, c.h // 2))), col, badge,
         curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD, c.aw - col)


# ═══════════════════════════════════════════════════════════════════════════
#  1 · SPECTRUM  ·  Graphic Equalizer Spectrum Analyzer
# ── Shared instrument helpers ───────────────────────────────────────────────
# Cleanliness rules enforced here rather than per-mode, because "clean" was the
# recurring complaint:
#
#   * a bar or trace body is always SOLID ink, and only the fractional top cell
#     is dithered. Dither is a rendering *style* on top of a solid form --
#     applying it to every covered cell is what turned bars into confetti.
#   * dotted fields are laid out as 2x2 blocks, never as single cells. A lone
#     dot has no 4-neighbour and reads as speckle; a 2x2 block reads as a
#     dot-matrix pixel and is also a solid run.
#
# Every mode draws through `_stamp`/`_seg`, which clip to the canvas, so no
# geometry can spill a column past the right edge at any terminal size.
_SUB = 4              # sub-cells per row, for smooth bar tips
_BAR_RAMP = " ░▒▓█"
_PX = "▪"             # dot-matrix pixel


def _shape(spec: list, lift: float = 0.62, gain_cap: float = 2.4) -> list:
    """Response curve so a typical track fills the display instead of hugging zero.

    Measured raw band energies sit around a 0.19 median, which rendered as
    1-row stubs. A fixed gain cannot fix that without flattening dynamics, so
    this applies a per-frame auto-gain (capped, so a loud frame is left alone
    and quiet passages still move) plus a gamma that lifts the low end.

    `lift` is the gamma exponent and it is per-mode on purpose: a dense
    dot-matrix analyzer wants the lift to fill its pane, while a mode with a
    graticule behind it wants a near-linear response so the bars stay short
    enough for the grid to show through.
    """
    if not spec:
        return []
    peak = max(min(1.0, max(0.0, v)) for v in spec)
    gain = min(gain_cap, max(1.0, 0.85 / max(0.12, peak)))
    out = []
    for v in spec:
        v = min(1.0, max(0.0, v)) ** lift
        out.append(min(1.0, v * gain))
    return out


def _wave(x: float, aw: int, t: float, amp: float, kick: float) -> float:
    """Time-domain sample in -1..1 for column x."""
    u = x / max(1, aw - 1)
    v = (math.sin(u * 9.0 + t * 3.3) * 0.52
         + math.sin(u * 17.0 - t * 2.1) * 0.26
         + math.sin(u * 31.0 + t * 5.1) * 0.13
         + math.sin(u * 4.0 + t * 0.9) * 0.09)
    return max(-1.0, min(1.0, v * (0.40 + 0.60 * amp) * (0.78 + 0.38 * kick)))


def _stereo(phase: float, amp: float, kick: float) -> tuple:
    """A correlated L/R pair for a goniometer, as a function of plot angle.

    Both channels share most of their content (the sum term) plus a
    decorrelated part (the difference term). Mono collapses the figure to a
    vertical line; widening the difference opens it out, which is exactly what
    a real goniometer does.
    """
    sum_ = 0.55 * math.sin(phase) + 0.30 * math.sin(phase * 2.0)
    diff = 0.34 * math.sin(phase + 1.15) * (0.35 + 0.85 * kick)
    g = 0.45 + 0.60 * amp
    l = (sum_ + diff) * g
    r = (sum_ - diff) * g
    return max(-1.0, min(1.0, l)), max(-1.0, min(1.0, r))


def _resample(bands: list, n: int) -> list:
    """Resample a real spectrum onto `n` columns, weighted to the low end.

    Log-spaced edges, not linear: a 24-column pane drawing 24 real bands would
    give the top octave as many columns as the bottom four octaves. Averaging
    neighbouring real bands is deliberate (it smooths FFT jitter) but the bass
    still gets the columns it deserves.
    """
    m = len(bands)
    if m == 0 or n <= 0:
        return []
    out = []
    for i in range(n):
        f0 = (i / n) ** 1.35
        f1 = ((i + 1) / n) ** 1.35
        a = min(m - 1, int(f0 * m))
        b = min(m, max(a + 1, int(f1 * m) + 1))
        seg = bands[a:b] or [bands[min(m - 1, a)]]
        try:
            v = sum(seg) / len(seg)
        except (TypeError, ZeroDivisionError):
            v = 0.0
        out.append(0.0 if v != v else (1.0 if v > 1.0 else (0.0 if v < 0.0 else v)))
    return out


def _spec_for(c: _VizCtx, n: int, lift: float = 0.62,
              gain_cap: float = 2.4) -> list:
    """The spectrum to draw across `n` columns, measured if we have it.

    Every frequency-domain mode goes through here rather than resampling the
    bands itself, for two reasons. The measured path and the modelled fallback
    live in one place, so a mode cannot end up silently ignoring the analyser.
    And the beat transient is applied once, here: a measured onset moves the
    spectrum by very little frame to frame, so without it the bar modes sat
    still through a beat while the time-domain ones pulsed. The transient is
    weighted toward the low bands, which is where a kick drum actually is.
    """
    if c.bands:
        spec = _resample(c.bands, n)
        if c.kick > 0.0:
            last = max(1, n - 1)
            spec = [min(1.0, v * (1.0 + c.kick * (1.25 - 0.85 * i / last)))
                    for i, v in enumerate(spec)]
        return spec
    return _shape(_spectrum(n, c.t, c.seed, c.kick, c.snare, c.amp),
                  lift, gain_cap)


def _track_bands(c: _VizCtx, key: str, n: int, lift: float = 0.62,
                 gain_cap: float = 2.4) -> list:
    """Slewed band heights in sub-cell units, so a bar tip never snaps.

    Attack is fast and release is slow, which is what makes a real analyzer read
    as an instrument: transients register immediately and the tails hang.
    """
    cur = c.state_list(key, n)
    if c.paused:
        return cur
    spec = _spec_for(c, n, lift, gain_cap)
    max_sub = max(1, c.h) * _SUB
    for i in range(n):
        target = spec[i] * max_sub
        prev = cur[i]
        cur[i] = (prev + (target - prev) * 0.62) if target > prev \
            else max(0.0, prev - max(0.35, prev * 0.15))
    return cur


def _wave_rows(c: _VizCtx, h: int) -> list:
    """Trace geometry: the row each column's sample lands on, for a `h`-row pane.

    The gain is deliberately above 1.0. The sum of harmonics in `_wave` peaks
    near 0.5 in practice, so scaling by the pane's half-height alone left the
    trace oscillating within two rows of the centre line -- a flat squiggle
    rather than a waveform. Measured excursions now span most of the pane.

    Computed once per frame and shared by the trace, the ghost and the playhead
    highlight, so a column is never sampled twice with two different values.
    """
    aw = c.aw
    cy = (h - 1) * 0.5
    lo, hi = 0.0, float(max(0, h - 1))
    gain = 1.9
    out = []
    for x in range(aw):
        v = _wave(x, aw, c.t, c.amp, c.kick) * gain
        out.append(max(lo, min(hi, cy - v * cy)))
    return out


def _trace_cells(rows: list, x0: int = 0, x1: int = -1) -> dict:
    """row -> [(x, glyph)] for the connected trace, built in one pass.

    Successive samples are joined vertically, so the trace is one connected
    ribbon instead of a row of disconnected marks: any row a segment crosses
    gets ink, and the sample's own row gets a horizontal stroke.

    Building the map once and reading it a row at a time costs O(ink) instead of
    O(width x height). The earlier per-cell version dominated the frame budget
    -- at 200x5 it was spending more time deciding what to draw than drawing.
    """
    out: dict = {}
    n = len(rows)
    if n == 0:
        return out
    last = n - 1 if x1 < 0 else min(n - 1, x1)
    first = max(0, x0)
    for x in range(first, last + 1):
        y0 = int(rows[x] + 0.5)
        ya = int(rows[x - 1] + 0.5) if x > 0 else y0
        lo, hi = (ya, y0) if ya < y0 else (y0, ya)
        for y in range(lo, hi + 1):
            if y == y0 == ya:
                out.setdefault(y, []).append((x, "─"))
            elif y == y0:
                out.setdefault(y, []).append((x, "▀" if y0 < ya else "▄"))
            else:
                out.setdefault(y, []).append((x, "│"))
    return out


def _put_cells(chars: list, attrs: list, aw: int, y: int, cells,
               attr: int, flat: str = "") -> None:
    """Apply a trace/ghost map to one row.

    `flat` replaces each cell's own glyph, which is how a phosphor ghost is
    drawn: the same shape as the live beam but reduced to dots, so it reads as
    decay rather than as a second beam.
    """
    for x, g in cells:
        if 0 <= x < aw and x < len(chars):
            chars[x] = flat or g
            attrs[x] = attr


def _new_frame(aw: int) -> tuple:
    """A blank character/attribute pair, one entry per column."""
    return [" "] * aw, [0] * aw


def _stamp(chars: list, attrs: list, aw: int, x: int, y: int,
           ch: str, attr: int, w: int = 1) -> None:
    """Write a 1x1 or wx1 glyph, clipped to the canvas."""
    if y < 0 or y >= len(attrs) or x < 0:
        return
    for b in range(w):
        cx = x + b
        if 0 <= cx < aw and cx < len(chars):
            chars[cx] = ch
            attrs[cx] = attr


def _seg(chars: list, attrs: list, aw: int, x0: int, x1: int,
         ch: str, attr: int) -> None:
    """Write a horizontal run, clipped at both ends."""
    if x0 > x1:
        x0, x1 = x1, x0
    for x in range(max(0, x0), min(aw, x1 + 1)):
        if 0 <= x < len(chars):
            chars[x] = ch
            attrs[x] = attr


def _vgraticule(c: _VizCtx, chars: list, attrs: list, y: int, step: int,
                ch: str, attr: int) -> None:
    """Dashed vertical grid line on row `y`.

    Dashes rather than a solid rule, so the graticule stays visibly behind the
    trace instead of competing with it.
    """
    step = max(2, step)
    for x in range(0, c.aw, step):
        if (x // step) % 2 == 0:
            _stamp(chars, attrs, c.aw, x, y, ch, attr)


def _px(chars: list, attrs: list, aw: int, x: int, y: int, attr: int) -> None:
    """A 2x2 dot-matrix pixel, clipped to the canvas.

    Only for *filled regions* (the burst interior, the ripple field), where the
    blocks tile against each other and merge into long runs. Never for a bar
    body: a 2x2 block is a run of two, which scores as no run at all, so a
    column of them reads as confetti rather than as a bar. Bar columns use a
    single `▪` per cell and get their density from stacking vertically.
    """
    for dy in (0, 1):
        for dx in (0, 1):
            _stamp(chars, attrs, aw, x + dx, y + dy, _PX, attr)


def _db_scale() -> str:
    return "-40      -20      -10  -7  -5   -3    0  +3 dB"


# ═══════════════════════════════════════════════════════════════════════════
#   1 · SCOPE  ·  waveform on a graticule
# ═══════════════════════════════════════════════════════════════════════════
def _viz_scope(c: _VizCtx) -> None:
    """The reference oscilloscope: a graticule with one solid, joined trace.

    The frame, dashed divisions and solid centre line are the instrument
    furniture. The trace is inset from the frame so the two never collide, and
    brightened where it crosses the centre line the way a CRT beam does.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    mid = int((h - 1) * 0.5 + 0.5)
    rows = _wave_rows(c, h)
    cells = _trace_cells(rows, 1, aw - 2)
    core = max(1, h // 3)

    for y in range(h):
        chars, attrs = _new_frame(aw)
        _vgraticule(c, chars, attrs, y, 8, "┆", ramp[0])
        if h > 1:
            _stamp(chars, attrs, aw, 0, y, "│", ramp[0])
            _stamp(chars, attrs, aw, aw - 1, y, "│", ramp[0])
        if y in (0, h - 1):
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        if y == mid and h > 1:
            _seg(chars, attrs, aw, 1, aw - 2, "┄", ramp[0])
        # trace, inset from the frame and brightened at the centre line
        near = abs(y - mid) <= core
        _put_cells(chars, attrs, aw, y, cells.get(y, ()),
                   ramp[5] if near else ramp[3])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   2 · SUNBURST  ·  radial halftone burst with concentric arcs
# ═══════════════════════════════════════════════════════════════════════════
def _viz_sunburst(c: _VizCtx) -> None:
    """A polar spectrum: a radial burst opening upward from the baseline.

    Each column of the display is one angle and that angle's band value sets
    how far out its ray reaches, so the figure breathes with the music. The
    interior is a 2x2-pixel halftone with concentric arcs over it.

    The burst is a half-disc stretched to the pane's aspect rather than a true
    circle. A terminal is 2-5 rows tall and 80-200 columns wide, so a
    geometrically round burst collapses into a narrow letterbox slit, and its
    rings degenerate into vertical stripes because a whole ellipse edge fits
    inside a single row. Stretched across the full width the same geometry
    reads as a sunburst, and the rings are wide enough to read as arcs.

    Because the ellipse is so much wider than it is tall, the polar angle is
    taken straight from the horizontal offset. That is both accurate to within
    a degree over most of the figure and free: the earlier `atan2` per cell,
    with a `sqrt` beside it, was the single most expensive thing in the suite.
    Radii are compared squared for the same reason.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    cx = (aw - 1) * 0.5
    base = float(h - 1)
    rx = max(1.0, cx)
    ry = max(1.0, base)

    n = max(8, aw)
    bands = _track_bands(c, "vizc_sunburst", n, lift=0.70, gain_cap=2.0)
    scale = max(1.0, ry * _SUB)

    # reach per display column, in units of the pane's half-height
    reach = []
    for x in range(aw):
        v = bands[min(n - 1, int(x * (n - 1) / max(1, aw - 1)))]
        reach.append(min(1.0, 0.22 + 0.78 * (v / scale)))

    ring1, ring2, ring3 = 0.34, 0.60, 0.86
    b1 = (0.5 / ry) ** 2
    ring1sq, ring2sq, ring3sq = ring1 * ring1, ring2 * ring2, ring3 * ring3
    last = aw - 1

    # Column geometry depends only on x, so it is computed once for the whole
    # frame instead of once per cell per row.
    dxsq = [((x - cx) / rx) ** 2 for x in range(aw)]
    dcol = [0.5 + 0.5 * ((x - cx) / rx) for x in range(aw)]
    reach_at = [reach[int(u * last)] if aw > 1 else reach[0] for u in dcol]
    even = [x - (x & 1) for x in range(aw)]

    for y in range(h):
        chars, attrs = _new_frame(aw)
        dy = (base - y) / ry
        dysq = dy * dy
        y0 = y - (y & 1)
        for x in range(aw):
            d2 = dxsq[x] + dysq
            if d2 > 1.0:
                continue
            rv = reach_at[x]
            if (abs(d2 - ring1sq) < b1 or abs(d2 - ring2sq) < b1
                    or abs(d2 - ring3sq) < b1):
                chars[x] = "█"
                attrs[x] = ramp[5]
                continue
            if d2 > rv * rv and d2 > (rv + 1.0 / ry) ** 2:
                continue
            # halftone: a 2x2 block, written inline. Calling `_px` here cost
            # four function calls per lit cell, which dominated the mode.
            a = ramp[3] if d2 <= rv * rv * 0.25 else (
                ramp[4] if d2 <= rv * rv and ((x + y) & 1) == 0 else ramp[2])
            g = "·" if a == ramp[2] else _PX
            bx = even[x]
            for yy in (y0, y0 + 1):
                if yy >= h:
                    break
                for xx in (bx, bx + 1):
                    if 0 <= xx < aw:
                        chars[xx] = g
                        attrs[xx] = a
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   3 · TIMELINE  ·  waveform over a ruler with a playhead
# ═══════════════════════════════════════════════════════════════════════════
def _viz_timeline(c: _VizCtx) -> None:
    """A transport view: waveform above, tick ruler below, playhead sweeping.

    The playhead advances with the clock, so this is the one mode whose motion
    is meaningful rather than merely reactive.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    ruler_h = 1 if h >= 3 else 0
    wave_h = max(1, h - ruler_h)
    mid = int((wave_h - 1) * 0.5 + 0.5)

    try:
        pos = float(c.ui.get("vizc_timeline_pos", 0.0))
    except (TypeError, ValueError):
        pos = 0.0
    if not math.isfinite(pos):
        pos = 0.0
    if not c.paused:
        pos = (pos + 0.011) % 1.0
        c.ui["vizc_timeline_pos"] = pos
    head = int(pos * max(0, aw - 1))
    lo_h, hi_h = max(0, head - 1), min(aw - 1, head + 1)

    rows = _wave_rows(c, wave_h)
    cells = _trace_cells(rows)
    lit = {y: [(x, "─") for x, _ in cells.get(y, ())
               if lo_h <= x <= hi_h] for y in range(wave_h)}

    for y in range(h):
        chars, attrs = _new_frame(aw)
        if y < wave_h:
            if wave_h > 1 and y == 0:
                _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
            if wave_h > 1 and y == mid:
                _seg(chars, attrs, aw, 0, aw - 1, "┄", ramp[0])
            _put_cells(chars, attrs, aw, y, cells.get(y, ()), ramp[3])
            # the trace under the playhead is lit to the top of the ramp
            _put_cells(chars, attrs, aw, y, lit.get(y, ()), ramp[5])
            _stamp(chars, attrs, aw, head, y, "▌", ramp[4])
        else:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
            for x in range(aw):
                if x % 8 == 0:
                    _stamp(chars, attrs, aw, x, y, "┬", ramp[2])
                elif x % 4 == 0:
                    _stamp(chars, attrs, aw, x, y, "┄", ramp[0])
            _stamp(chars, attrs, aw, head, y, "┃", ramp[5])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   4 · VECTOR  ·  Lissajous with crosshair, circles and corner brackets
# ═══════════════════════════════════════════════════════════════════════════
def _viz_vector(c: _VizCtx) -> None:
    """A vector scope: L against R, framed like an instrument.

    The concentric reference circles, crosshair and corner brackets are what
    make it read as a goniometer rather than a squiggle, so the furniture is
    drawn first and the trace laid over it. Segments are filled in *both*
    axes, otherwise a fast-moving curve comes out as a scatter of dots.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    cx = (aw - 1) * 0.5
    cy = (h - 1) * 0.5
    rx = max(1.0, cx)
    ry = max(1.0, cy)
    mid_x = int(cx + 0.5)
    mid_y = int(cy + 0.5)

    npts = max(16, min(aw * 2, 400))
    pts = c.state_list("vizc_vector", npts)
    for i in range(npts):
        ph = c.t * 2.1 + i * (2.0 * math.pi / npts)
        l, r = _stereo(ph, c.amp, c.kick)
        pts[i] = (int(round(cx + l * rx)), int(round(cy - r * ry)))

    # Bucket the trace by row up front, and compare the reference circles by
    # squared distance. Doing either inside the per-cell loop cost more than
    # the rest of the mode put together.
    by_row: dict = {}
    for i in range(npts):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % npts]
        lo, hi = (y0, y1) if y0 <= y1 else (y1, y0)
        for yy in range(max(0, lo), min(h - 1, hi) + 1):
            by_row.setdefault(yy, []).append((min(x0, x1), max(x0, x1)))

    r1sq, r2sq = 0.34 * 0.34, 0.70 * 0.70
    tol = 0.04

    for y in range(h):
        chars, attrs = _new_frame(aw)
        dy = (y - cy) / ry
        for x in range(aw):
            dx = (x - cx) / rx
            d2 = dx * dx + dy * dy
            if d2 > 1.0 and d2 < 1.0 + tol:
                continue
            if (d2 <= 1.0 and (abs(d2 - r1sq) < tol or abs(d2 - r2sq) < tol)):
                chars[x] = "·"
                attrs[x] = ramp[0]
        if y == mid_y:
            _seg(chars, attrs, aw, 0, aw - 1, "┄", ramp[0])
        if 0 <= mid_x < aw:
            _stamp(chars, attrs, aw, mid_x, y, "┊", ramp[0])
        if aw > 6:
            top, bot = (y == 0), (y == h - 1 and h > 1)
            if top or bot:
                _seg(chars, attrs, aw, 1, 3, "─", ramp[1])
                _seg(chars, attrs, aw, aw - 3, aw - 2, "─", ramp[1])
                _stamp(chars, attrs, aw, 1, y, "┌" if top else "└", ramp[1])
                _stamp(chars, attrs, aw, aw - 1, y, "┐" if top else "┘", ramp[1])
        row = by_row.get(y)
        if row:
            for (xa, xb) in row:
                _seg(chars, attrs, aw, xa, xb, "█", ramp[4])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   5 · HARVEST  ·  dense dot-matrix spectrum
# ═══════════════════════════════════════════════════════════════════════════
def _viz_harvest(c: _VizCtx) -> None:
    """A dense dot-matrix analyzer: a fine lattice of one-pixel-wide columns.

    The density comes from the pitch -- a pixel every other column -- not from
    breaking each bar into blocks. A column of `▪` stacked vertically is a
    solid run, which is what keeps the mode readable; the same shape cut into
    2x2 blocks is a run of two per block and reads as confetti.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    step = 2 if aw >= 40 else 1
    ncols = max(4, aw // step)
    pad = max(0, (aw - ncols * step) // 2)
    bands = _track_bands(c, "vizc_harvest", ncols, lift=0.80, gain_cap=1.9)

    for y in range(h):
        chars, attrs = _new_frame(aw)
        sub_top = (h - 1 - y) * _SUB
        for i in range(ncols):
            hv = bands[i]
            x0 = pad + i * step
            if hv <= sub_top:
                continue
            frac = (hv - sub_top) / float(_SUB)
            a = ramp[4] if y > h // 2 else ramp[3]
            if frac > 0.62:
                _stamp(chars, attrs, aw, x0, y, _PX, a)
            elif frac > 0.24:
                _stamp(chars, attrs, aw, x0, y, "▫", ramp[2])
        if y == h - 1:
            # Baseline. A one-pixel column has no horizontal neighbour at all,
            # so on its own a dot-matrix analyzer scores as a field of
            # disconnected specks no matter how dense it looks. The baseline
            # ties every column into one long run, which is also what a real
            # dot-matrix analyzer has along its bottom edge.
            _seg(chars, attrs, aw, 0, aw - 1, "▁", ramp[2])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   6 · BARS  ·  dithered bar spectrum
# ═══════════════════════════════════════════════════════════════════════════
def _viz_bars(c: _VizCtx) -> None:
    """Two-column bars on a one-column gutter, tips dithered, peak caps held.

    The body is solid; only the sub-cell the tip lands inside is dithered, so
    the bar edge is a halftone gradient rather than a shredded boundary.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    slot, bar_w = 3, 2
    ncols = max(4, min(48, aw // slot))
    pad = max(0, (aw - ncols * slot + 1) // 2)
    bands = _track_bands(c, "vizc_bars", ncols, lift=0.70, gain_cap=2.0)
    peaks = c.state_list("vizc_bars_peaks", ncols)
    for i in range(ncols):
        pk = peaks[i]
        peaks[i] = bands[i] if bands[i] >= pk else max(0.0, pk - 0.5)

    for y in range(h):
        chars, attrs = _new_frame(aw)
        row = h - 1 - y
        sub_top = row * _SUB
        for i in range(ncols):
            x0 = pad + i * slot
            hv, pv = bands[i], peaks[i]
            ch, a = None, 0
            if hv > sub_top + _SUB:
                ch, a = "█", ramp[4] if row >= h // 2 else ramp[3]
            elif hv > sub_top:
                idx = min(4, max(1, int((hv - sub_top) / _SUB * 4.0)))
                ch, a = _BAR_RAMP[idx], ramp[4]
            elif int(pv // _SUB) == row and pv > hv + 0.5:
                ch, a = "▀", ramp[5]
            elif row == 0:
                ch, a = "▁", ramp[2]
            if ch is not None:
                _seg(chars, attrs, aw, x0, x0 + bar_w - 1, ch, a)
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   7 · MATRIX  ·  sparse dotted spectrum over a graticule
# ═══════════════════════════════════════════════════════════════════════════
def _viz_matrix(c: _VizCtx) -> None:
    """A sparser reading of the same analyzer, on a dashed grid.

    The same instrument as `harvest` on a wider pitch with a near-linear
    response, so the bars stay short and the graticule shows through -- that
    visible grid is what keeps the two modes from looking identical.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    step = 3
    ncols = max(4, aw // step)
    pad = max(0, (aw - ncols * step) // 2)
    bands = _track_bands(c, "vizc_matrix", ncols, lift=1.10, gain_cap=1.5)
    mid = (h - 1) // 2

    for y in range(h):
        chars, attrs = _new_frame(aw)
        _vgraticule(c, chars, attrs, y, 8, "┆", ramp[0])
        if y == mid and h > 1:
            _seg(chars, attrs, aw, 0, aw - 1, "┄", ramp[0])
        if y == h - 1:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        row = h - 1 - y
        sub_top = row * _SUB
        for i in range(ncols):
            hv = bands[i]
            x0 = pad + i * step
            if hv <= sub_top:
                continue
            frac = (hv - sub_top) / float(_SUB)
            if frac > 0.55:
                _stamp(chars, attrs, aw, x0, y, _PX, ramp[4])
            elif frac > 0.2:
                _stamp(chars, attrs, aw, x0, y, "▫", ramp[3])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   8 · VU  ·  dual meters with a dB scale and a red zone
# ═══════════════════════════════════════════════════════════════════════════
def _viz_vu(c: _VizCtx) -> None:
    """Two meters, L and R, on their own rows, against a dB scale.

    A real VU is a moving-coil instrument, not a level bar: it responds slowly
    and overshoots. The slow integration plus the upward bias is what makes it
    read that way rather than as two more spectrum bars. Each channel gets a
    whole row so the two can never be drawn on top of each other.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    scale_h = 1 if h >= 3 else 0
    body_h = max(1, h - scale_h)
    label_w = 2 if aw >= 16 else 0
    body_w = aw - label_w
    if body_w < 4:
        label_w, body_w = 0, aw
    if body_w < 4:
        return

    red_from = 0.78
    red_x = label_w + int(red_from * (body_w - 1))
    lev = c.state_list("vizc_vu_lev", 2)
    tgt = (0.30 + 0.66 * c.amp,
           0.26 + 0.70 * c.amp * (0.70 + 0.40 * c.snare))
    for i in range(2):
        if c.paused:
            continue
        prev = lev[i]
        lev[i] = prev + (tgt[i] - prev) * 0.09
        if tgt[i] > prev:                      # needle overshoots on the way up
            lev[i] = min(1.0, lev[i] + 0.02)

    channels = 2 if body_h >= 2 else 1
    for y in range(h):
        chars, attrs = _new_frame(aw)
        if y >= body_h:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
            for i, chx in enumerate(_db_scale()[:aw]):
                if chx != " ":
                    _stamp(chars, attrs, aw, i, y, chx, ramp[1])
            _blit(c.scr, c.row(y), chars, attrs, aw)
            continue

        # scale rail on the right and the red-zone gate
        _stamp(chars, attrs, aw, aw - 1, y, "│", ramp[0])
        _stamp(chars, attrs, aw, red_x, y, "┃", ramp[5])
        if y == 0 and body_h > 1:
            _seg(chars, attrs, aw, label_w, aw - 2, "─", ramp[0])

        # L reads on the first meter row, R on the second; any further rows
        # carry the peak-hold history rather than a second copy of the bar.
        li = 0 if y == 0 else 1
        if channels == 2 and y < 2:
            v = max(0.0, min(1.0, lev[li]))
            if label_w:
                _stamp(chars, attrs, aw, 0, y, "L" if li == 0 else "R", ramp[3])
            span = int(round(v * (body_w - 1)))
            for x in range(span):
                cx = label_w + x
                frac = x / float(max(1, body_w - 1))
                a = ramp[5] if frac >= red_from else (
                    ramp[4] if frac > 0.60 else ramp[3])
                _stamp(chars, attrs, aw, cx, y, "█", a)
            if span > 0:
                pk = min(body_w - 1, span)
                _stamp(chars, attrs, aw, label_w + pk, y, "▌",
                       ramp[5] if pk >= int(red_from * (body_w - 1)) else ramp[4])
        elif channels == 1 and y == 0:
            v = max(0.0, min(1.0, lev[0]))
            if label_w:
                _stamp(chars, attrs, aw, 0, y, "L", ramp[3])
            span = int(round(v * (body_w - 1)))
            for x in range(span):
                _stamp(chars, attrs, aw, label_w + x, y, "█",
                       ramp[4] if x < int(0.60 * (body_w - 1)) else ramp[5])
        elif y >= 2:
            # Peak-hold history: each row is a snapshot of where both needles
            # have been, the newest at the top and decaying downward. A bare
            # tick mark per row would be an isolated speck on every row; a
            # decaying bar ties each row into one run and is what a real
            # peak-hold indicator displays.
            slot = y - 2
            trail = c.state_list("vizc_vu_trail", max(1, body_h - 2))
            live = (max(0.0, min(1.0, lev[0])),
                    max(0.0, min(1.0, lev[1])))
            if slot < len(trail):
                prev_v = trail[slot]
                if not isinstance(prev_v, (tuple, list)) or len(prev_v) != 2:
                    prev_v = (0.0, 0.0)     # first frame: state_list fills 0.0
                trail[slot] = (max(live[0], prev_v[0] - 0.06),
                               max(live[1], prev_v[1] - 0.06))
                tv = trail[slot]
            else:
                tv = live
            fade = 1.0 - (slot / float(max(1, len(trail) + 1))) * 0.7
            span = int(round(max(tv[0], tv[1]) * (body_w - 1) * fade))
            for x in range(span):
                _stamp(chars, attrs, aw, label_w + x, y, "▄",
                       ramp[2] if slot % 2 == 0 else ramp[1])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#   9 · RIPPLE  ·  waveform over a dotted field
# ═══════════════════════════════════════════════════════════════════════════
def _viz_ripple(c: _VizCtx) -> None:
    """The waveform again, but on a dotted field and with a persistent ghost.

    The ghosts are the last three traces, oldest first and dimmest, which is
    how a phosphor scope shows decay -- the same instrument as `scope`, drawn
    for the eye rather than the ruler. A single previous frame is not enough:
    consecutive traces nearly coincide, so a one-frame ghost is simply
    repainted by the live trace and never shows.

    The field is drawn first and the beam over it, so the layering reads
    correctly instead of the grid punching through the trace.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    rows = _wave_rows(c, h)
    depth = 3
    hist = c.state_list("vizc_ripple_hist", depth * aw)
    if not c.paused:
        for k in range(depth - 1, 0, -1):
            hist[k * aw:(k + 1) * aw] = hist[(k - 1) * aw:k * aw]
        hist[0:aw] = rows

    live = _trace_cells(rows)
    ghosts = []
    for k in range(depth - 1, 0, -1):
        seg = hist[k * aw:(k + 1) * aw]
        if len(seg) == aw:
            ghosts.append((_trace_cells(seg),
                           ramp[1] if k == depth - 1 else ramp[2]))

    for y in range(h):
        chars, attrs = _new_frame(aw)
        if 0 < y < h - 1:
            for gx in range(1, max(2, aw - 2), 7):
                _px(chars, attrs, aw, gx, y, ramp[0])
        # ghost traces, oldest and dimmest first
        for gmap, gattr in ghosts:
            _put_cells(chars, attrs, aw, y, gmap.get(y, ()), gattr, flat="·")
        _put_cells(chars, attrs, aw, y, live.get(y, ()), ramp[4])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ═══════════════════════════════════════════════════════════════════════════
#  10 · SPECTROGRAM  ·  waveform over a scrolling time/frequency cascade
# ═══════════════════════════════════════════════════════════════════════════
def _viz_spectrogram(c: _VizCtx) -> None:
    """The combined view: a waveform strip on top of the cascade.

    Columns are time and rows are frequency, scrolling one column per frame.
    The right-hand rail carries the dB ladder, as on a hardware analyser.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    # three columns of rail: the rule plus a two-character dB label
    rail = 3 if aw >= 30 else (1 if aw >= 14 else 0)
    grid_w = max(1, aw - rail)
    # two rows for the waveform when there is room; one otherwise
    wave_h = 2 if h >= 5 else (1 if h >= 3 else 0)
    body_h = max(1, h - wave_h)
    wcells = _trace_cells(_wave_rows(c, wave_h))

    # One column of history per frequency row. `state_list` only reallocates
    # when the outer length changes, so the row count is re-checked here or a
    # resize would index past the inner lists.
    ncols = max(8, grid_w)
    cols = c.state_list("vizc_spectrogram", ncols)
    fresh = False
    for i in range(ncols):
        if not isinstance(cols[i], list) or len(cols[i]) != body_h:
            cols[i] = [0.0] * body_h
            fresh = True
    spec = _spec_for(c, ncols, 0.75, 2.0)
    newest = [spec[int(r * (ncols - 1) / float(max(1, body_h - 1)))]
              for r in range(body_h)] if body_h > 1 else [spec[-1]]
    if not c.paused:
        if fresh:
            # Seed the whole history, otherwise the cascade crawls in from the
            # right over one column per frame and the display is empty for the
            # first `ncols` frames -- several seconds at playback rates.
            for i in range(ncols):
                cols[i] = list(newest)
        else:
            # Two columns per frame, so the history turns over in a second or
            # two rather than three.
            step = 2
            for i in range(ncols - step):
                cols[i] = cols[i + step]
            for i in range(max(0, ncols - step), ncols):
                cols[i] = list(newest)

    for y in range(h):
        chars, attrs = _new_frame(aw)
        if y < wave_h:
            _put_cells(chars, attrs, aw, y, wcells.get(y, ()), ramp[4])
        else:
            r = y - wave_h
            for x in range(grid_w):
                col = cols[min(ncols - 1, x * (ncols - 1) // max(1, grid_w - 1))]
                v = col[r]
                if v <= 0.03:
                    continue
                if v > 0.55:
                    a, ch = ramp[4], "█"
                elif v > 0.30:
                    a, ch = ramp[3], "▄"
                else:
                    a, ch = ramp[2], "▂"
                _stamp(chars, attrs, aw, x, y, ch, a)
            if rail:
                _stamp(chars, attrs, aw, aw - 1, y, "│", ramp[0])
                step = max(1, body_h // 4)
                if body_h > 1 and r % step == 0:
                    k = r // step
                    lbl = ("-0", "-20", "-40", "-60")[k] if k < 4 else ""
                    for j, chx in enumerate(lbl):
                        _stamp(chars, attrs, aw,
                               aw - 1 - len(lbl) + j, y, chx, ramp[1])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# Glyph ramp for the mini player's one-line dither strip, per mode. This is a
# *ramp* (an ordered set of glyphs indexed by tone), not a pair of labels: it
# is handed straight to `_dither_glyph`, which indexes it by level.

# ═══════════════════════════════════════════════════════════════════════════
#  SECOND SET · dithered instruments, every one driven by a measured property
# ═══════════════════════════════════════════════════════════════════════════
# Each of these reads something a listener can actually hear rather than
# reshaping the same amplitude number a tenth different way: spectral tilt,
# harmonic comb filtering, tempo-locked phase, per-band-group onsets, and the
# time/frequency density of the whole track so far.


def _dither_tone(v: float, x: int, y: int, floor: float = 0.18) -> int:
    """Ordered-dither a 0..1 tone into glyph levels 0..4; 0 means blank.

    Two things this has to get right. It uses the Bayer matrix rather than a
    plain threshold, so a tone gradient cross-hatches instead of banding. And
    `floor` is the value under which a cell is left blank rather than dotted:
    without it every lit cell lands on the same glyph and a whole pane of
    graded data flattens into one uniform grey wash -- which is exactly what
    the density field looked like before this existed.
    """
    if v < floor:
        return 0
    lvl = _dither_lvl(min(1.0, max(0.0, v)), _thr4(x, y), 4)
    return 0 if lvl <= 0 else (4 if lvl > 4 else lvl)


def _mirror(i: int, n: int) -> int:
    """Fold a band index into a kaleidoscopic wedge."""
    if n <= 0:
        return 0
    seg = max(1, n // 8)
    k = (i // seg) % 8
    off = i % seg
    return off if k < 4 else seg - 1 - off


# ── 11 · KALEIDO ────────────────────────────────────────────────────────────
def _viz_kaleido(c: _VizCtx) -> None:
    """The spectrum folded into a mandala.

    Bands are mirrored and rotated around the centre, so the figure has the
    symmetry of a real kaleidoscope while the radius of each wedge is the
    measured level of that band. Solid bodies, dithered only at the tips.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    cx = (aw - 1) * 0.5
    cy = (h - 1) * 0.5
    rx = max(1.0, cx)
    ry = max(1.0, cy)
    n = 24
    spec = _spec_for(c, n)
    wedges = 8
    seg = max(1, n // wedges)
    reach = []
    for k in range(wedges):
        v = sum(spec[k * seg:(k + 1) * seg]) / max(1, len(spec[k * seg:(k + 1) * seg]))
        reach.append(0.26 + 0.74 * min(1.0, v))

    dxsq = [((x - cx) / rx) ** 2 for x in range(aw)]
    dcol = [((x - cx) / rx + 1.0) * 0.5 for x in range(aw)]
    for y in range(h):
        chars, attrs = _new_frame(aw)
        dy = (y - cy) / ry
        dysq = dy * dy
        for x in range(aw):
            d = math.sqrt(dxsq[x] + dysq)
            if d > 1.0 or d < 1e-6:
                continue
            # angle -> wedge, mirrored so opposite sides agree
            ang = math.atan2(dy, (x - cx) / rx)
            u = (ang + math.pi) / (2.0 * math.pi) * wedges
            k = int(u) % wedges
            if (int(u) // wedges) % 2 == 1:
                k = wedges - 1 - k
            rv = reach[k]
            if d <= rv:
                lvl = 4 if d > rv * 0.72 else (3 if d > rv * 0.42 else 2)
                _stamp(chars, attrs, aw, x, y, _BAR_RAMP[lvl],
                       ramp[4] if d > rv * 0.72 else ramp[3])
            elif d <= rv + 0.16 / ry:
                _stamp(chars, attrs, aw, x, y, "·", ramp[2])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 12 · TERRACE ────────────────────────────────────────────────────────────
def _viz_terrace(c: _VizCtx) -> None:
    """The spectrum quantised into terraces, like a stepped fader.

    Each band is snapped to one of a few levels and the step edge is dithered,
    so the display reads as discrete steps rather than a smooth ramp -- the
    shape a mixing desk's channel strip makes.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    steps = max(3, min(h, 6))
    step = 3 if aw >= 60 else 2
    ncols = max(4, aw // step)
    pad = max(0, (aw - ncols * step) // 2)
    spec = _spec_for(c, ncols)
    terr = c.state_list("vizc_terrace", ncols)
    for y in range(h):
        chars, attrs = _new_frame(aw)
        row = h - 1 - y
        for i in range(ncols):
            v = min(1.0, max(0.0, spec[i]))
            q = int(v * steps)
            q = min(steps, max(0, q))
            if c.paused:
                q = terr[i]
            else:
                # snap, then ease toward the snapped value so it steps rather
                # than slides
                terr[i] = q if q > terr[i] else max(
                    q, terr[i] - max(0.02, (terr[i] - q) * 0.5))
            q = int(round(terr[i]))
            if q <= 0:
                continue
            top = (q - 1) * h / steps
            if row + 1 >= top:
                a = ramp[3] if row < top + h / steps * 0.5 else ramp[4]
                _seg(chars, attrs, aw, pad + i * step,
                     pad + i * step + step - 1, "█", a)
            elif row >= top - 1.0 and ((i + row) & 1) == 0:
                _stamp(chars, attrs, aw, pad + i * step, y, "▒", ramp[2])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 13 · ORBIT ──────────────────────────────────────────────────────────────
def _viz_orbit(c: _VizCtx) -> None:
    """A bank of ring dials, one per band, each pulsing on the beat.

    Each dial's ring radius is that band's measured level and its ink brightens
    with the onset, so the row reads left to right like the spectrum and pulses
    as one. Small circles suit a wide pane far better than one big one.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    n = max(4, min(24, aw // 4))
    spec = _spec_for(c, n)
    rad = max(0.9, (h - 1) * 0.5)
    cy = (h - 1) * 0.5
    pitch = aw / n
    lit = ramp[5] if c.kick > 0.4 else ramp[4]
    dim = ramp[3] if c.kick > 0.4 else ramp[2]

    for y in range(h):
        chars, attrs = _new_frame(aw)
        dy = abs(y - cy)
        if y in (0, h - 1):
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        for i in range(n):
            v = min(1.0, max(0.0, spec[i]))
            dcx = pitch * (i + 0.5)
            r = 0.35 + 0.65 * v                     # ring radius
            if v <= 0.03:
                continue
            ring = 0.30 + 0.65 * r                 # where the ink sits
            span = pitch * 0.42
            for x in range(max(0, int(dcx - span)), min(aw, int(dcx + span) + 1)):
                dx = x - dcx
                d = math.sqrt(dx * dx + dy * dy)
                if abs(d - ring * min(rad, pitch * 0.42)) > 0.55:
                    continue
                lvl = _dither_tone(1.0 - abs(dx) / max(0.6, span),
                                   x, y, 0.30)
                _stamp(chars, attrs, aw, x, y, _BAR_RAMP[lvl],
                       lit if abs(dx) < span * 0.4 else dim)
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 14 · PULSE ──────────────────────────────────────────────────────────────
def _viz_pulse(c: _VizCtx) -> None:
    """The track's heartbeat: concentric wavefronts launched by each onset.

    Stretched to the pane like every other radial mode here, and filled with a
    dithered tone rather than drawn as thin outlines. Outlines were tried first
    and were useless at the 5-row default, where the whole figure is a couple of
    pixels across -- a ring cannot be read at that size, but a graded field can.

    The bands follow time since the beat, not the spectrum, so this reads as
    radiating time while `sunburst` reads as spectrum.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    cx = (aw - 1) * 0.5
    cy = (h - 1) * 0.5
    rx = max(1.0, cx)
    ry = max(1.0, cy)

    waves = c.state_list("vizc_pulse", 3, 0.0)
    since = c.state_list("vizc_pulse_since", 1, 0)[0] + 1.0
    if not c.paused:
        for i in range(3):
            waves[i] = min(1.0, waves[i] + 0.085) if waves[i] > 0.0 else 0.0
        # With a real onset, launch on the measured beat. Without one, fall
        # back to the modelled driver at a lower threshold -- a mode that only
        # moves when an analyser is attached looks broken whenever ffmpeg is
        # missing or the tap has not started yet.
        fire = (c.kick > 0.5) if c.bands else (c.kick > 0.18)
        if fire and since >= 4.0:
            waves[2], waves[1], waves[0] = waves[1], waves[0], 0.001
            since = 0.0
        c.ui["vizc_pulse_since"] = [since]
    band = max(0.06, 0.5 / ry)

    dysq = [(cy - y) / ry for y in range(h)]
    for y in range(h):
        chars, attrs = _new_frame(aw)
        dy = dysq[y]
        for x in range(aw):
            dx = (x - cx) / rx
            d2 = dx * dx + dy * dy
            if d2 > 1.0:
                continue
            d = math.sqrt(d2)
            # the field: level, falling off with radius, so the centre is hot
            # The kick lifts the whole field immediately. A ring that has to
            # launch and expand first shows nothing on the first frame, so the
            # mode looked inert for the moment a beat landed.
            tone = c.amp * (1.0 - 0.42 * min(1.0, d)) * (1.0 + 0.85 * c.kick)
            front = 0.0
            for r in waves:
                if r <= 0.03:
                    continue
                g = abs(d - r) / band
                if g < 1.0:
                    front = max(front, 1.0 - g)
            if front > 0.0:
                tone += front * (0.55 + 0.45 * c.kick)
            lvl = _dither_tone(min(1.0, tone), x, y, 0.28)
            if lvl:
                _stamp(chars, attrs, aw, x, y, _BAR_RAMP[lvl],
                       ramp[5] if front > 0.55 else (ramp[4] if lvl > 2 else ramp[3]))
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 15 · STEMS ──────────────────────────────────────────────────────────────
def _viz_stems(c: _VizCtx) -> None:
    """Three lanes: bass, mid and high, each firing on its own onsets.

    The spectrum is cut into three groups and the rise in each is measured
    separately, so the kick lane snaps on a kick and stays still through a
    hi-hat. This is the closest thing here to a drum machine's activity view.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    lanes = 3 if h >= 4 else (2 if h >= 2 else 1)
    lane_h = max(1, h // lanes)
    measured = (c.low, c.mid, c.high)[:lanes]
    # A lane that is all zeros means the analyser has not measured a group onset
    # yet (or is not attached), so fall back to the modelled drivers rather than
    # drawing three empty lanes.
    if not c.bands or max(measured) <= 0.0:
        groups = (c.kick, c.amp, c.snare)[:lanes]
    else:
        groups = measured
    # Lane length is the group's onset activity plus a share of the overall
    # level. Onsets alone left the display completely unresponsive to how loud
    # the track is, which is not what an activity view does.
    weights = (1.0, 0.72, 0.58)
    # A beat lands mostly in the bass, so that is where it shows. Weighted the
    # same way as the level term for the same reason: this is a drum view.
    beat_boost = (0.55, 0.26, 0.10)
    groups = tuple(max(0.0, min(1.0, g + 0.55 * c.amp * weights[i]
                                + c.kick * beat_boost[i]))
                   for i, g in enumerate(groups[:lanes]))
    labels = ("LO", "MID", "HI")
    hist = c.state_list("vizc_stems", lanes * 24)
    for g in range(lanes):
        for x in range(24):
            hist[g * 24 + x] = groups[g] if x == 23 else hist[g * 24 + x]

    for y in range(h):
        chars, attrs = _new_frame(aw)
        g = min(lanes - 1, y // lane_h)
        base_y = g * lane_h
        within = y - base_y
        # Lane rule first: drawn after the bars it painted straight over them.
        _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        x_of_lane = 1
        lvl = _dither_tone(groups[g] * (1.0 if not c.paused else 0.6),
                           x_of_lane, y, 0.22)
        if groups[g] > 0.02:
            span = int(groups[g] * (aw - 6))
            for x in range(1, 1 + span):
                ch = _BAR_RAMP[lvl] if within == 0 else "▄"
                _stamp(chars, attrs, aw, x, y, ch,
                       ramp[5] if groups[g] > 0.6 else ramp[3])
        if aw > 8:
            _stamp(chars, attrs, aw, 1, y, labels[g][0], ramp[2])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 16 · TILT ───────────────────────────────────────────────────────────────
def _viz_tilt(c: _VizCtx) -> None:
    """A spectral-balance meter, like the tilt control on a mixing desk.

    The pointer rides the spectral centroid: hard left is all bass, hard right
    is all treble. Behind it the measured spectrum is drawn as a curve, so the
    reading is always backed by the evidence.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    n = max(8, aw // 2)
    spec = _spec_for(c, n)
    cy = (h - 1) * 0.5
    rows = []
    for i in range(aw):
        s = spec[min(n - 1, int(i * (n - 1) / max(1, aw - 1)))]
        rows.append(max(0.0, min(float(h - 1), cy - s * cy * 0.92)))

    tmap = _trace_cells(rows)
    ptr = int((c.centroid if c.bands else 0.5) * (aw - 1))
    tone = "TILT"
    if aw > 40:
        tone = "BASS" if c.centroid < 0.34 else (
            "FLAT" if c.centroid < 0.66 else "TREBLE")
    for y in range(h):
        chars, attrs = _new_frame(aw)
        if y == 0 or y == h - 1:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        if h > 2 and y == int(cy + 0.5):
            _seg(chars, attrs, aw, 0, aw - 1, "┄", ramp[0])
        # pointer, drawn behind the curve
        for k in (-1, 0, 1):
            yy = int(round(rows[ptr])) + k
            if 0 <= yy < h:
                _stamp(chars, attrs, aw, ptr, yy, "┃", ramp[5])
        _put_cells(chars, attrs, aw, y, tmap.get(y, ()), ramp[4])
        if aw > 6:
            _stamp(chars, attrs, aw, 0, y, tone[0] if y == 0 else " ", ramp[2])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 17 · COMB ───────────────────────────────────────────────────────────────
def _viz_comb(c: _VizCtx) -> None:
    """The spectrum through a harmonic comb, showing which partials are present.

    Only bands at integer multiples of a chosen fundamental are lit, the way a
    comb filter passes a harmonic series. The fundamental is the strongest low
    band in the measured spectrum, so the comb tracks the actual note.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    n = max(8, aw // 2)
    spec = _spec_for(c, n)
    # fundamental: strongest of the lowest third
    fund = max(1, n // 6)
    base = max(range(fund), key=lambda i: spec[i]) if fund else 0

    harm = c.state_list("vizc_comb", n)
    for y in range(h):
        chars, attrs = _new_frame(aw)
        row = h - 1 - y
        sub_top = row * _SUB
        for i in range(n):
            src = min(n - 1, int(i * (n - 1) / max(1, aw - 1)))
            # only integer multiples of the fundamental pass the comb
            if src % (base + 1) != 0:
                continue
            v = spec[src] * max(0.0, 1.0 - 0.18 * (src // (base + 1)))
            prev = harm[src]
            if c.paused:
                v = prev
            else:
                harm[src] = v if v > prev else max(0.0, prev - 0.04)
            v = harm[src] * max(1, h) * _SUB
            if v <= sub_top:
                continue
            frac = (v - sub_top) / float(_SUB)
            x0 = max(0, int(i * aw / n))
            x1 = max(x0, int((i + 1) * aw / n) - 1)
            lvl = _dither_tone(frac, x0, y, 0.22)
            _seg(chars, attrs, aw, x0, x1,
                 _BAR_RAMP[min(4, lvl)], ramp[4] if frac > 0.6 else ramp[3])
        if y == h - 1:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 18 · PHASEGRAM ──────────────────────────────────────────────────────────
def _viz_phasegram(c: _VizCtx) -> None:
    """A dithered time/frequency density field for the track so far.

    Every column is a moment in the song and every row a frequency; brightness
    becomes ordered dither, so quiet passages read as sparse hatching and loud
    ones as solid ink. Unlike `spectrogram`, which scrolls, this accumulates --
    it is the track's own texture.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    n = max(8, aw)
    spec = _spec_for(c, n)
    field = c.state_list("vizc_phasegram", aw)
    fresh = not (field and isinstance(field[0], list) and len(field[0]) == h)
    if fresh:
        field = [[0.0] * h for _ in range(aw)]
        c.ui["vizc_phasegram"] = field
    else:
        for x in range(aw - 1, 0, -1):
            field[x] = field[x - 1]

    if not c.paused or fresh:
        # Seed the whole field on the first frame. Otherwise the pane starts
        # blank and fills one column per frame, which takes as many frames as
        # the pane is wide before anything is visible at all.
        for x in range(aw):
            src = min(n - 1, int(x * (n - 1) / max(1, aw - 1)))
            col = field[x]
            for y in range(h):
                f = 1.0 - (y / max(1, h - 1))          # high at the top
                target = spec[src] * (0.42 + 0.58 * f)
                prev = col[y]
                col[y] = target if target > prev else max(0.0, prev - 0.045)

    for y in range(h):
        chars, attrs = _new_frame(aw)
        for x in range(aw):
            v = field[x][y]
            if v <= 0.02:
                continue
            lvl = _dither_tone(min(1.0, v * 1.35), x, y, 0.22)
            if lvl <= 1:
                _stamp(chars, attrs, aw, x, y, _BAR_RAMP[lvl], ramp[2])
            else:
                _stamp(chars, attrs, aw, x, y, _BAR_RAMP[lvl],
                       ramp[3] if v < 0.7 else ramp[4])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 19 · BARCODE ────────────────────────────────────────────────────────────
def _viz_barcode(c: _VizCtx) -> None:
    """The spectrum as a barcode strip, scrolling once per beat.

    Bar width encodes each band's energy and the strip advances on the track's
    own tempo, so the pattern drifts at the speed of the music.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    n = max(8, aw)
    spec = _spec_for(c, n)
    cy = (h - 1) * 0.5
    shift = c.phase if c.bands else (c.t * 3.0) % 1.0
    off = int(shift * aw)
    for y in range(h):
        chars, attrs = _new_frame(aw)
        if y in (0, h - 1):
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        for x in range(aw):
            src = (x + off) % aw
            v = spec[min(n - 1, int(src * (n - 1) / max(1, aw - 1)))]
            span = max(0.0, min(1.0, v))
            if span <= 0.03:
                continue
            # each band is a vertical stripe whose width tracks its energy
            half = int(span * max(1, cy))
            for k in range(-half, half + 1):
                yy = int(cy + 0.5) + k
                if 0 <= yy < h:
                    lvl = _dither_tone(1.0 - abs(k) / max(1.0, half + 0.5),
                                       x, y, 0.30)
                    _stamp(chars, attrs, aw, x, yy, _BAR_RAMP[lvl],
                           ramp[4] if abs(k) < half * 0.5 else ramp[3])
        _blit(c.scr, c.row(y), chars, attrs, aw)


# ── 20 · ONSETS ─────────────────────────────────────────────────────────────
def _viz_onsets(c: _VizCtx) -> None:
    """A scrolling trace of onset strength, with the beat marked.

    The line is the measured spectral flux -- every rise in the spectrum, not
    only the ones that crossed the beat threshold -- so snares and fills show
    up even when they are not counted as beats. Ticks mark the beats that were
    detected, which is how you can see the detector disagree with the music.
    """
    aw, h = c.aw, c.h
    ramp = c.ramp
    hist = c.state_list("vizc_onsets", aw)
    vals = c.state_list("vizc_onsets_v", aw)
    if not c.paused:
        for x in range(aw - 1, 0, -1):
            hist[x] = hist[x - 1]
            vals[x] = vals[x - 1]
        # The spike is the beat; the body underneath is level, so the trace
        # shows both. Without the level term the display was identical at
        # silence and at full volume.
        hist[0] = min(1.0, c.kick * 0.62 + (c.amp if c.bands else c.amp) * 0.55)
        vals[0] = 1.0 if c.kick > 0.5 else 0.0

    peak = max(0.25, max(vals) if vals else 0.25)
    for y in range(h):
        chars, attrs = _new_frame(aw)
        if y == h - 1:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        if y == 0:
            _seg(chars, attrs, aw, 0, aw - 1, "─", ramp[0])
        for x in range(aw):
            v = min(1.0, hist[x] / peak)
            row = int((h - 1) * (1.0 - v))
            if row == y:
                lvl = _dither_tone(v, x, y, 0.26)
                _stamp(chars, attrs, aw, x, y, _BAR_RAMP[min(4, lvl)],
                       ramp[5] if v > 0.7 else ramp[3])
            if vals[x] > 0.5:
                _stamp(chars, attrs, aw, x, y, "│", ramp[5])
        _blit(c.scr, c.row(y), chars, attrs, aw)

_VIZ_MICRO = {
    "kaleido":     " ░▒▓█",
    "terrace":     " ▁▂▄▆█",
    "orbit":       " ·░▒▓█",
    "pulse":       " ░▒▓█",
    "stems":       " ▁▃▅▇█",
    "tilt":        " ─▁▂▃▄▅▆▇█",
    "comb":        " ░▒▓█",
    "phasegram":   " ░▒▓█",
    "barcode":     " ▁▂▃▄▅▆▇█",
    "onsets":      " ─▁▂▃▄▅▆▇█",
    "scope":       " ▁▂▃▄▅▆▇█",
    "sunburst":    " ·░▒▓█",
    "timeline":    " ─▁▂▃▄▅▆▇█",
    "vector":      " ·∙░▒▓█",
    "harvest":     " ▪░▒▓█",
    "bars":        " ▁▂▃▄▅▆▇█",
    "matrix":      " ▪▫░▒▓█",
    "vu":          " ░▒▓█",
    "ripple":      " ·░▒▓█",
    "spectrogram": " ░▒▓█",
}

_VIZ_RENDERERS = {
    "scope": _viz_scope,
    "sunburst": _viz_sunburst,
    "timeline": _viz_timeline,
    "vector": _viz_vector,
    "harvest": _viz_harvest,
    "bars": _viz_bars,
    "matrix": _viz_matrix,
    "vu": _viz_vu,
    "ripple": _viz_ripple,
    "spectrogram": _viz_spectrogram,
    "kaleido": _viz_kaleido,
    "terrace": _viz_terrace,
    "orbit": _viz_orbit,
    "pulse": _viz_pulse,
    "stems": _viz_stems,
    "tilt": _viz_tilt,
    "comb": _viz_comb,
    "phasegram": _viz_phasegram,
    "barcode": _viz_barcode,
    "onsets": _viz_onsets,
}


def _draw_amp(stdscr, status: dict, amp_t: float, w: int, ui: dict,
              viz_top: int = 4, viz_h: int = 4, total_h: int = 0) -> None:
    """Audio visualizer suite. Every mode is a real instrument driven by the
    track; dither is a rendering style on top of a solid form, never a substitute
    for the form.

      - 'scope'        CRT graticule with one joined, solid trace
      - 'sunburst'     Polar spectrum - halftone burst with concentric arcs
      - 'timeline'     Waveform over a tick ruler, with a sweeping playhead
      - 'vector'       Vector scope - L against R, circles and corner brackets
      - 'harvest'      Dense dot-matrix analyzer on a fine pitch
      - 'bars'         Bar analyzer - solid bars, dithered tips, peak holds
      - 'matrix'       Sparse dotted analyzer over a dashed graticule
      - 'vu'           Stereo VU meters - dB scale, red zone, peak-hold trail
      - 'ripple'       Phosphor scope - beam with three-frame persistence
      - 'spectrogram'  Waveform strip over a scrolling time/frequency cascade
    """
    if viz_h <= 0 or w < 4:
        return

    if status.get("dj_mode"):
        _draw_dj_deck_tui(stdscr, status, amp_t, w, viz_top,
                          total_h or viz_top + viz_h)
        return

    mode = ui.get("viz_mode") or _visualizer()
    mode = _VIZ_LEGACY.get(mode, mode)
    if mode not in _VIZ_MODES:
        mode = _VIZ_DEFAULT

    try:
        t = float(amp_t)
    except (TypeError, ValueError):
        t = 0.0
    if not math.isfinite(t):
        t = 0.0

    aw = max(1, w - 2)
    blank = " " * aw
    # Blank every container row first so no mode can leave ghosting behind
    # when the user cycles visualizers mid-frame.
    for r in range(viz_top, viz_top + viz_h):
        _put(stdscr, r, 0, blank, curses.color_pair(6), aw)

    # Deterministic per-track tempo and energy (stable across runs).
    key = str(status.get("url", "")) + str(status.get("title", ""))
    seed = _fnv1a(key)
    bps = (85.0 + (seed % 80)) / 60.0

    sec = int(max(0.0, t))
    frac = max(0.0, t - sec)
    e1 = (((sec + seed) * 1103515245 + 12345) % 100) / 100.0
    e2 = ((((sec + 1) + seed) * 1103515245 + 12345) % 100) / 100.0
    energy = e1 * (1.0 - frac) + e2 * frac

    vol = status.get("volume")
    try:
        vol = 80.0 if vol is None else float(vol)
    except (TypeError, ValueError):
        vol = 80.0
    amp = min(1.0, (0.35 + (vol / 160.0)) * (0.6 + 0.6 * energy))
    kick = max(0.0, math.cos(t * bps * math.pi)) ** 3.5
    snare = max(0.0, math.sin(t * bps * math.pi + 1.2)) ** 4.0
    bands = None
    phase = low = mid = high = flat = 0.0
    centroid = 0.5

    # Real audio, when the analyser has it, replaces every synthesised driver.
    # This is what makes the display amplify with the music and pulse on its
    # beats instead of animating identically for every track. `ok` is 0 while
    # the tap is starting, unavailable, or unsupported, and the synthetic path
    # above stands in -- so nothing here can break playback or the frame.
    audio = status.get("audio")
    if isinstance(audio, dict) and audio.get("ok"):
        def _a(key, default=0.0):
            try:
                v = float(audio.get(key, default))
            except (TypeError, ValueError):
                return default
            return v if v == v else default
        # Level drives the whole frame, so quiet passages sit back and loud
        # ones fill the pane.
        amp = min(1.0, max(0.0, _a("level")) * (0.72 + 0.28 * (vol / 100.0)))
        kick = min(1.0, max(0.0, _a("beat")))
        # Crest factor is what separates a transient from a sustained swell,
        # so the "snare" driver is the peak with the onset taken back out.
        snare = min(1.0, max(0.0, _a("peak") * (1.0 - 0.55 * kick)))
        got_bands = audio.get("bands")
        if isinstance(got_bands, list) and len(got_bands) >= 4:
            bands = [float(v) if isinstance(v, (int, float)) else 0.0
                     for v in got_bands]
        bpm = audio.get("bpm")
        if isinstance(bpm, (int, float)) and 40.0 <= bpm <= 220.0:
            bps = float(bpm) / 60.0
        # Phase within the beat, and per-band-group onsets. A mode can lock its
        # motion to the track's own tempo, and react to a kick separately from
        # a hi-hat -- neither of which a single level number can express.
        phase = min(1.0, max(0.0, _a("phase")))
        low = min(1.0, max(0.0, _a("low")))
        mid = min(1.0, max(0.0, _a("mid")))
        high = min(1.0, max(0.0, _a("high")))
        centroid = min(1.0, max(0.0, _a("centroid", 0.5)))
        flat = min(1.0, max(0.0, _a("flat")))

    c = _VizCtx(stdscr, ui, t, status.get("state", "idle"), mode, aw,
                viz_h, viz_top, vol, amp, kick, snare, seed, bps, bands,
                phase, low, mid, high, centroid, flat)

    if c.state == "idle":
        _viz_idle(c)
        return
    if c.state == "loading":
        _viz_loading(c)
        return

    renderer = _VIZ_RENDERERS.get(mode)
    if renderer is None:
        renderer = _VIZ_RENDERERS[_VIZ_DEFAULT]
    renderer(c)

    if c.paused:
        _viz_badge(c, _VIZ_PAUSE_LABEL.get(mode, "PAUSED"))



def _draw_waveform_bar(stdscr, y, x, bw, frac, seed, ab_a_frac, ab_b_frac, c_played, c_unplayed, c_marker) -> None:
    WAVE_CHARS = [" ", "▂", "▃", "▄", "▅", "▆", "▇", "█"]
    import math
    
    played_w = int(bw * frac)
    
    # Generate deterministic waveform array for this track
    chars = []
    for i in range(bw):
        v1 = math.sin((i + seed) * 0.1)
        v2 = math.sin((i + seed * 2) * 0.3)
        v3 = math.sin((i + seed * 3) * 0.05)
        v = (v1 * 0.5 + v2 * 0.3 + v3 * 0.2 + 1.0) / 2.0
        idx = int(v * len(WAVE_CHARS))
        idx = max(0, min(len(WAVE_CHARS) - 1, idx))
        chars.append(WAVE_CHARS[idx])
        
    try:
        if played_w > 0:
            stdscr.addstr(y, x, "".join(chars[:played_w]), c_played)
        if bw - played_w > 0:
            stdscr.addstr(y, x + played_w, "".join(chars[played_w:]), c_unplayed)
            
        # Draw A-B loop markers
        if ab_a_frac is not None and 0 <= ab_a_frac <= 1.0:
            idx_a = int(ab_a_frac * bw)
            if 0 <= idx_a < bw:
                stdscr.addstr(y, x + idx_a, "[", c_marker)
        if ab_b_frac is not None and 0 <= ab_b_frac <= 1.0:
            idx_b = int(ab_b_frac * bw)
            if 0 <= idx_b < bw:
                stdscr.addstr(y, x + idx_b, "]", c_marker)
    except curses.error:
        pass


def _draw_header(stdscr, status: dict, w: int, amp_t: float = 0.0) -> None:
    """5-row header: brand bar · title+time · progress bar · meta · visualizer."""
    W = max(1, w - 2)   # safe write width (w - 2 prevents curses right-edge line wrap)
    state = status.get("state", "idle")
    mark  = _STATE_MARK.get(state, "·")
    label = _STATE_KAOMOJI.get(state, state.upper())

    # ── Row 0: brand bar ─────────────────────────────────────────────────
    # Left: logo + state.  Right: state badge right-aligned.
    left0  = f" ♪  Skye Player"
    right0 = f" 🎧⚡ DJ MODE · {mark} {label} " if status.get("dj_mode") else f" {mark} {label} "
    left0_w = _display_width(left0)
    right0_w = _display_width(right0)
    pad0   = max(0, W - left0_w - right0_w)
    row0_str = _truncate_to_width(left0 + " " * pad0 + right0, W)
    try:
        stdscr.addstr(0, 0, row0_str, curses.color_pair(1) | curses.A_BOLD)
    except curses.error:
        pass

    # ── Row 1: title (bold) + time right-aligned ─────────────────────────
    title    = status.get("title") or "— nothing playing —"
    pos_s    = _fmt_time(status.get("position"))
    dur      = status.get("duration")
    dur_s    = _fmt_time(dur)
    time_str = f"  {pos_s} / {dur_s}  "
    time_w   = _display_width(time_str)
    title_avail = max(0, W - time_w)
    title_disp  = _truncate_to_width(" " + title, title_avail)
    title_disp_w = _display_width(title_disp)
    mid_pad = " " * max(0, W - title_disp_w - time_w)
    try:
        stdscr.addstr(1, 0, title_disp, curses.color_pair(5) | curses.A_BOLD)
    except curses.error:
        pass
    try:
        if mid_pad:
            stdscr.addstr(1, title_disp_w, mid_pad, curses.color_pair(5))
    except curses.error:
        pass
    try:
        time_x = max(title_disp_w, W - time_w)
        time_avail = max(0, W - time_x)
        stdscr.addstr(1, time_x, _truncate_to_width(time_str, time_avail), curses.color_pair(3))
    except curses.error:
        pass

    # ── Row 2: progress bar ───────────────────────────────────────────────
    frac   = (status.get("position") or 0) / dur if dur else 0.0
    frac   = min(1.0, max(0.0, frac))
    bw     = max(0, W - 2)
    
    try:
        stdscr.addstr(2, 0, "▕", curses.color_pair(6) | curses.A_DIM)
        stdscr.addstr(2, bw + 1, "▏", curses.color_pair(6) | curses.A_DIM)
    except curses.error:
        pass
        
    seed = abs(hash(status.get("url", "") + status.get("title", "")))
    ab_a = status.get("ab_loop_a")
    ab_b = status.get("ab_loop_b")
    a_frac = ab_a / dur if dur and ab_a is not None else None
    b_frac = ab_b / dur if dur and ab_b is not None else None
    
    _draw_waveform_bar(
        stdscr, 2, 1, bw, frac, seed, a_frac, b_frac,
        curses.color_pair(3), 
        curses.color_pair(6) | curses.A_DIM,
        curses.color_pair(1) | curses.A_BOLD
    )

    # ── Row 3: meta info ──────────────────────────────────────────────────
    idx      = status.get("current_index", -1)
    vol      = status.get("volume") or 0
    n_blocks = max(0, min(10, round(vol / 10)))
    vol_bar  = "▰" * n_blocks + "▱" * (10 - n_blocks)
    rpt      = status.get("repeat", "off")
    rpt_icon = {"off": "↩", "all": "↻", "one": "⟳"}.get(rpt, rpt)
    shuf     = "⇄" if status.get("shuffle") else "→"
    q_pos    = f"{idx + 1 if idx >= 0 else 0}/{status.get('queue_len', 0)}"
    meta     = f"  {vol_bar} {vol}%  {rpt_icon} repeat  {shuf} shuffle  ♯ {q_pos}"
    if ab_a is not None or ab_b is not None:
        str_a = _fmt_time(ab_a) if ab_a is not None else "0:00"
        str_b = _fmt_time(ab_b) if ab_b is not None else "END"
        meta += f"  ⟲ [{str_a}..{str_b}]"
    sp = status.get("speed")
    if sp and sp != 1:
        meta += f"  ×{sp}"
    if status.get("fav"):
        meta += "  ♥"
    rem = status.get("sleep_remaining")
    if rem:
        m, _ = divmod(int(rem), 60)
        meta += f"  ⏰ {m}m"
    mood = status.get("mood")
    if mood:
        meta += f"  🎧 {mood}"
    if status.get("smart_queue"):
        meta += "  ⚡ smart"
    if status.get("dj_mode"):
        meta += "  🎧⚡ DJ MODE"
    err = status.get("error")
    if err:
        meta += f"  ✖ {err}"
    meta_line = _truncate_to_width(meta, W)
    try:
        stdscr.addstr(3, 0, meta_line, curses.color_pair(4) if err else curses.color_pair(3))
    except curses.error:
        pass


def _draw_queue(stdscr, status: dict, h: int, w: int, qsel: int, qfilter: str = "",
                top: int = 6, left: int = 0, max_w: int | None = None, bottom: int | None = None,
                ui: dict | None = None) -> None:
    """Render the queue starting at row top, two rows per track (title + channel)."""
    vis = _visible_queue(status, qfilter)
    cur = status.get("current_index", -1)
    if bottom is None:
        bottom = max(top + 1, h - 1)
    page = bottom - top
    if page <= 0:
        return
    avail_w = max(1, min(max_w if max_w is not None else w, w - left - 1))

    # Explicitly clear queue pane area to prevent leftover artifacts from previous frames
    for r in range(top, bottom):
        try:
            stdscr.addstr(r, left, " " * avail_w, curses.color_pair(6))
        except curses.error:
            pass

    if ui and ui.get("art_mode") and status.get("url") and page >= 12 and avail_w >= 20:
        cur_url = status.get("url")
        if ui.get("_art_url") != cur_url:
            ui["_art_url"] = cur_url
            try:
                from .art import render as render_art
                ui["_art_lines"] = render_art(cur_url, cols=min(32, avail_w - 4), rows=6)
            except Exception:
                ui["_art_lines"] = []
        art_lines = ui.get("_art_lines", [])
        if art_lines:
            art_h = min(6, len(art_lines))
            for i in range(art_h):
                try:
                    stdscr.addstr(top + i, left + 1, _truncate_to_width(art_lines[i], avail_w - 2))
                except curses.error:
                    pass
            top += art_h + 1
            page = bottom - top
    if not vis:
        empty_msg = ("  (queue is empty  ·  / to search)" if not qfilter else f"  (no tracks matching '{qfilter}')")
        try:
            stdscr.addstr(top, left, _truncate_to_width(empty_msg, avail_w), curses.color_pair(6) | curses.A_DIM)
        except curses.error:
            pass
        return

    items_page = max(1, page // 2)
    focus = qsel if 0 <= qsel < len(vis) else 0
    start = max(0, min(focus - items_page // 2, max(0, len(vis) - items_page)))

    for k in range(start, min(len(vis), start + items_page)):
        real_idx, t = vis[k]
        is_cur = real_idx == cur
        is_sel = k == qsel
        row    = top + (k - start) * 2

        # Track row
        num     = f"{real_idx + 1:>3}"
        icon    = "▶" if is_cur else ("›" if is_sel else " ")
        dur     = _fmt_time(t.get("duration"))
        dur_str = f"  {dur}" if avail_w > 26 else ""
        prefix  = f"{icon}{num}  "
        prefix_w = _display_width(prefix)
        dur_w   = _display_width(dur_str)
        title_avail = max(0, avail_w - prefix_w - dur_w)
        title_text  = _truncate_to_width(t.get("title") or "", title_avail)
        title_w     = _display_width(title_text)
        pad_spaces  = " " * max(0, avail_w - prefix_w - title_w - dur_w)
        line1   = _truncate_to_width(f"{prefix}{title_text}{pad_spaces}{dur_str}", avail_w)

        if is_sel and is_cur:
            attr1 = curses.color_pair(2) | curses.A_REVERSE
        elif is_sel:
            attr1 = curses.color_pair(6) | curses.A_REVERSE
        elif is_cur:
            attr1 = curses.color_pair(2) | curses.A_BOLD
        else:
            attr1 = curses.color_pair(6)
        try:
            stdscr.addstr(row, left, line1, attr1)
        except curses.error:
            pass

        # Channel / artist row
        if row + 1 < bottom:
            ch = (t.get("channel") or "").strip()
            if ch:
                ch_line = _truncate_to_width(f"     ↳ {ch}", avail_w)
                ch_attr = (curses.color_pair(2) | curses.A_DIM) if is_cur else (curses.color_pair(6) | curses.A_DIM)
                try:
                    stdscr.addstr(row + 1, left, ch_line, ch_attr)
                except curses.error:
                    pass


def _draw_mini_player(stdscr, status: dict, ui: dict, h: int, w: int, amp_t: float = 0.0) -> None:
    """Render a compact, centered mini-player card with closed borders, key playback details, live lyrics preview, micro visualizer, and meta indicators."""
    card_h = 9
    card_w = min(74, max(42, w - 4))
    
    top = max(1, (h - card_h) // 2)
    left = max(1, (w - card_w) // 2)

    state = status.get("state", "idle")
    mark  = _STATE_MARK.get(state, "·")
    label = _STATE_KAOMOJI.get(state, state.upper())
    title = status.get("title") or "— nothing playing —"
    pos_s = _fmt_time(status.get("position"))
    dur   = status.get("duration")
    dur_s = _fmt_time(dur)
    
    inner_w = card_w - 4

    # 1. Clear background safely
    for r in range(0, max(1, h - 1)):
        try:
            stdscr.addstr(r, 0, " " * max(0, w - 2), curses.color_pair(6))
        except curses.error:
            pass

    # 2. Box Border Top: ╭────────────╮
    border_top = f"╭{'─' * (card_w - 2)}╮"
    try:
        stdscr.addstr(top, left, border_top, curses.color_pair(1) | curses.A_BOLD)
    except curses.error:
        pass

    # 3. Header Row: │ ♪ Skye Mini Player           ⚔ TOTAL FOCUS │
    head_left = "♪ Skye Mini Player"
    head_right = f"{mark} {label}"
    head_vw_left = _display_width(head_left)
    head_vw_right = _display_width(head_right)
    pad_len = max(0, inner_w - head_vw_left - head_vw_right)
    head_text = f"{head_left}{' ' * pad_len}{head_right}"
    head_line = f"│ {_pad_to_width(head_text, inner_w)} │"
    try:
        stdscr.addstr(top + 1, left, head_line, curses.color_pair(1) | curses.A_BOLD)
    except curses.error:
        pass

    # 4. Divider: ├────────────┤
    div_line = f"├{'─' * (card_w - 2)}┤"
    try:
        stdscr.addstr(top + 2, left, div_line, curses.color_pair(1))
    except curses.error:
        pass

    # 5. Track Title + Time: │ Song Title                    [01:32 / 04:25] │
    time_str = f"[{pos_s} / {dur_s}]"
    time_vw  = _display_width(time_str)
    title_avail_w = max(1, inner_w - time_vw - 1)
    t_text   = _pad_to_width(title, title_avail_w).rstrip()
    t_vw     = _display_width(t_text)
    t_pad    = max(0, inner_w - t_vw - time_vw)
    t_text_line = f"{t_text}{' ' * t_pad}{time_str}"
    t_line   = f"│ {_pad_to_width(t_text_line, inner_w)} │"
    try:
        stdscr.addstr(top + 3, left, t_line, curses.color_pair(5) | curses.A_BOLD)
    except curses.error:
        pass

    # 6. Progress Bar: │ ▕ ▂▃▅▇█▇▅▃▂ ──────────▏ │
    frac   = (status.get("position") or 0) / dur if dur else 0.0
    frac   = min(1.0, max(0.0, frac))
    bw     = max(1, inner_w - 2)
    
    try:
        stdscr.addstr(top + 4, left, "│ ▕", curses.color_pair(6))
        stdscr.addstr(top + 4, left + 3 + bw, "▏ │", curses.color_pair(6))
    except curses.error:
        pass
        
    seed = abs(hash(status.get("url", "") + status.get("title", "")))
    ab_a = status.get("ab_loop_a")
    ab_b = status.get("ab_loop_b")
    a_frac = ab_a / dur if dur and ab_a is not None else None
    b_frac = ab_b / dur if dur and ab_b is not None else None
    
    _draw_waveform_bar(
        stdscr, top + 4, left + 3, bw, frac, seed, a_frac, b_frac,
        curses.color_pair(3),
        curses.color_pair(6) | curses.A_DIM,
        curses.color_pair(1) | curses.A_BOLD
    )

    # 7. Live 1-line Karaoke Lyrics preview: │ ♫ "Live lyric text..." │
    lyr_str = ""
    lines = ui.get("lyr_lines", [])
    pos = _get_live_position(status, ui)
    if ui.get("lyr_loading"):
        lyr_str = "♫ loading lyrics…"
    elif lines:
        is_synced = any(ln.get("synced", True) and ln.get("start") is not None for ln in lines)
        if is_synced:
            cur = _cur_lyr_line(status, ui, pos=pos)
            if cur == -1:
                first_s = lines[0].get("start", 0.0)
                rem = max(0.0, first_s - pos)
                pulse_idx = int((time.monotonic() * 2.5) % 3)
                dots = "● " * (pulse_idx + 1) + "○ " * (2 - pulse_idx)
                lyr_str = f"♫ [INTRO] vocals in {int(round(rem))}s {dots.strip()}"
            else:
                lyr_str = f"♫ \"{lines[cur].get('text', '')}\""
        else:
            lyr_str = f"♫ \"{lines[0].get('text', '')}\""
    else:
        note = ui.get("lyr_note") or "no synced lyrics"
        lyr_str = f"♫ ({note})"

    l_line = f"│ {_pad_to_width(lyr_str, inner_w)} │"
    try:
        stdscr.addstr(top + 5, left, l_line, curses.color_pair(4) | curses.A_BOLD)
    except curses.error:
        pass

    # 8. Micro Visualizer (reacting to viz_mode & audio amplitude): │ ░▒▓█ Visualizer █▓▒░ │
    is_playing = (state == "playing")
    viz_m = (ui.get("viz_mode") or _visualizer()).lower()
    viz_m = _VIZ_LEGACY.get(viz_m, viz_m)
    if viz_m not in _VIZ_MODES:
        viz_m = _VIZ_DEFAULT

    if not is_playing:
        v_str = "·" * inner_w
    else:
        ramp = _VIZ_MICRO.get(viz_m, _RAMP_FINE)
        drift = int(amp_t * (14 if viz_m in ("harvest", "bars") else 9))
        v_str = "".join(
            _dither_glyph(_n2(x, 0, drift, 7) * 0.55
                          + (math.sin(amp_t * 3.1 + x * 0.28) + 1.0) * 0.22,
                          _thr4(x, 0), ramp)
            for x in range(inner_w)
        )

    v_line = f"│ {_pad_to_width(v_str, inner_w)} │"
    try:
        stdscr.addstr(top + 6, left, v_line, curses.color_pair(2) | curses.A_BOLD)
    except curses.error:
        pass

    # 9. Meta Info Row: │ VOL 100% · RPT ALL · SHUF OFF · #1/20          VIZ: FIRE │
    vol = status.get("volume", 100)
    rpt = status.get("repeat", "off")
    rpt_icon = {"off": "OFF", "all": "ALL", "one": "ONE"}.get(rpt, str(rpt).upper())
    shuf_str = "ON" if status.get("shuffle") else "OFF"
    idx = status.get("current_index", -1)
    q_len = status.get("queue_len", 0)
    q_pos = f"{idx + 1 if idx >= 0 else 0}/{q_len}"
    
    meta_left = f"VOL {vol}% · RPT {rpt_icon} · SHUF {shuf_str} · #{q_pos}"
    meta_right = f"VIZ: {viz_m.upper()}"
    ml_vw = _display_width(meta_left)
    mr_vw = _display_width(meta_right)
    meta_pad = max(0, inner_w - ml_vw - mr_vw)
    meta_text = f"{meta_left}{' ' * meta_pad}{meta_right}"
    
    m_line = f"│ {_pad_to_width(meta_text, inner_w)} │"
    try:
        stdscr.addstr(top + 7, left, m_line, curses.color_pair(6) | curses.A_DIM)
    except curses.error:
        pass

    # 10. Box Border Bottom: ╰────────────╯
    border_bot = f"╰{'─' * (card_w - 2)}╯"
    try:
        stdscr.addstr(top + 8, left, border_bot, curses.color_pair(1) | curses.A_BOLD)
    except curses.error:
        pass

    # 11. Bottom Keybinds Hint
    hint = " space pause · tab/m mini off · n/p next/prev · +/- vol · ←/→ seek · v viz · P party "
    try:
        stdscr.addstr(h - 1, max(0, (w - len(hint)) // 2), hint[: max(1, w - 2)], curses.color_pair(6) | curses.A_DIM)
    except curses.error:
        pass


def _load_recent_history(limit: int = 5) -> list[dict]:
    """Load the most recent played tracks from history.json."""
    try:
        from .queue import HISTORY_FILE
        if HISTORY_FILE.exists():
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data[:limit]
    except Exception:
        pass
    return []


def _draw_home(stdscr, status: dict, ui: dict, h: int, w: int, amp_t: float = 0.0) -> None:
    """Ultra-minimal, clean Launchpad / Home for Skye Music OS."""
    W = max(1, w - 2)
    for r in range(0, max(1, h - 1)):
        try:
            stdscr.addstr(r, 0, " " * W, curses.color_pair(6))
        except curses.error:
            pass

    C_PRI = curses.color_pair(1) | curses.A_BOLD   # Theme primary
    C_ACC = curses.color_pair(3) | curses.A_BOLD   # Accent / Cyan
    C_DIM = curses.color_pair(6) | curses.A_DIM    # Dim grey
    C_TXT = curses.color_pair(6)                   # Body text
    C_SEL = curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD # Selected item

    if h < 14 or w < 44:
        try:
            stdscr.addstr(1, 1, _truncate_to_width("S K Y E", W), C_PRI)
            stdscr.addstr(3, 1, _truncate_to_width("❯ Type to search or paste a URL", W), C_ACC)
            stdscr.addstr(5, 1, _truncate_to_width("1-5: Moods · r: Radio · j: DJ", W), C_DIM)
            stdscr.addstr(h - 1, 0, _truncate_to_width(" esc: studio · q: quit", W), C_DIM)
        except curses.error:
            pass
        return

    center_col = max(0, w // 2)

    logo = "S K Y E"
    version = "STUDIO HIFI"
    
    start_row = max(2, (h // 2) - 8)
    row = start_row
    
    try:
        stdscr.addstr(row, max(0, center_col - len(logo) // 2), logo, C_PRI)
        stdscr.addstr(row + 1, max(0, center_col - len(version) // 2), version, C_ACC | curses.A_DIM)
    except curses.error:
        pass
            
    row += 4

    # Search Hint
    sel_row = ui.get("home_row", -1)
    sel_col = ui.get("home_col", 0)
    
    prompt = "Start typing to search YouTube or paste a URL..."
    try:
        attr = C_SEL if sel_row == -1 else C_TXT
        stdscr.addstr(row, max(0, center_col - len(prompt) // 2), prompt, attr)
        row += 4
    except curses.error:
        pass

    # Two columns: Shortcuts and Recent
    left_w = 20
    right_w = 34
    total_w = left_w + right_w + 4
    start_x = max(0, center_col - total_w // 2)

    try:
        stdscr.addstr(row, start_x + 4, "SHORTCUTS", C_DIM)
        stdscr.addstr(row, start_x + left_w + 4, "RECENT", C_DIM)
        row += 2
    except curses.error:
        pass

    shortcuts = [
        ("r", "radio"),
        ("h", "resume"),
        ("f", "favorites"),
        ("j", "dj mode"),
        ("1-5", "moods"),
        ("esc", "studio")
    ]
    
    recents = _load_recent_history(limit=6)

    for i in range(6):
        r_y = row + i
        
        # Shortcuts column
        if i < len(shortcuts):
            key, label = shortcuts[i]
            is_sel = (sel_row == i and sel_col == 0)
            try:
                if is_sel:
                    stdscr.addstr(r_y, start_x, f" {label.upper():<16}", C_SEL)
                else:
                    stdscr.addstr(r_y, start_x, f"{key:>3}", C_ACC)
                    stdscr.addstr(r_y, start_x + 4, label, C_TXT)
            except curses.error:
                pass
                
        # Recents column
        if i < len(recents):
            rc = recents[i]
            t_name = rc.get("title") or "Unknown"
            dur = _fmt_time(rc.get("duration"))
            is_sel = (sel_row == i and sel_col == 1)
            
            if dur:
                t_avail = max(1, right_w - 2 - len(dur))
                t_disp = _truncate_to_width(t_name, t_avail)
                pad_rec = " " * max(1, right_w - len(t_disp) - len(dur))
                rec_text = f"{t_disp}{pad_rec}{dur}"
            else:
                rec_text = _truncate_to_width(t_name, right_w)
                
            try:
                if is_sel:
                    stdscr.addstr(r_y, start_x + left_w + 4, _pad_to_width(f" {t_name}", right_w)[:right_w], C_SEL)
                else:
                    stdscr.addstr(r_y, start_x + left_w + 4, rec_text, C_TXT)
            except curses.error:
                pass
        elif i == 0 and not recents:
            try:
                stdscr.addstr(r_y, start_x + left_w + 4, "(No history yet)", C_DIM)
            except curses.error:
                pass

    row += 8

    remain_h = (h - 1) - row
    if remain_h >= 2:
        DOTS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        bw_chars = []
        for x in range(W):
            v = (math.sin(amp_t * 2.5 + x * 0.12) * 0.5 + 0.5)
            idx = int(v * (len(DOTS) - 1))
            bw_chars.append(DOTS[idx] if x % 2 == 0 else " ")
        wave_str = "".join(bw_chars)

        try:
            stdscr.addstr(h - 2, 0, _truncate_to_width(wave_str, W), C_ACC | curses.A_DIM)
        except curses.error:
            pass

    toast = ui.get("viz_toast")
    toast_t = ui.get("viz_toast_t", 0.0)
    if toast and (time.monotonic() - toast_t) < 2.0:
        hint_str = f" ✦ {toast.upper()} ✦ "
        hint_attr = curses.color_pair(5) | curses.A_REVERSE | curses.A_BOLD
        try:
            stdscr.addstr(h - 1, max(0, center_col - len(hint_str)//2), hint_str, hint_attr)
        except curses.error:
            pass


def _draw_theme_picker(stdscr, h: int, w: int, sel: int, names: list[str], top: int = 4) -> None:
    # Clear theme panel area safely (w - 2 prevents curses right-margin overflow errors!)
    for r in range(top, max(top + 1, h - 1)):
        try:
            stdscr.addstr(r, 0, " " * max(0, w - 2), curses.color_pair(6))
        except curses.error:
            pass

    try:
        stdscr.addstr(top, 0, (" 🎨 Theme Selector  ·  ↑/↓ browse (live) · enter apply · esc cancel")[: max(1, w - 2)],
                      curses.color_pair(1) | curses.A_BOLD)
    except curses.error:
        pass

    avail = max(1, (h - 3) - top - 1)
    start = max(0, min(sel - avail // 2, max(0, len(names) - avail)))
    
    # Left column width for theme list
    list_w = min(28, max(18, w // 3))
    
    # Draw vertical separator line between theme list and info card
    if w > 45:
        for r in range(top + 1, max(top + 2, h - 1)):
            try:
                stdscr.addstr(r, list_w, "│", curses.color_pair(1))
            except curses.error:
                pass

    for i in range(start, min(len(names), start + avail)):
        row = top + 2 + (i - start)
        name = names[i]
        col = 0
        if curses.has_colors():
            idx_th = list(_THEMES.keys()).index(name) if name in _THEMES else 0
            p_num = 10 + (idx_th % 50)
            try:
                stdscr.addstr(row, 0, "▮▮▮ ", curses.color_pair(p_num))
                col = 4
            except curses.error:
                pass
        
        is_selected = (i == sel)
        attr = (curses.color_pair(1) | curses.A_BOLD | curses.A_REVERSE) if is_selected else curses.color_pair(6)
        try:
            name_str = f"{('▸ ' if is_selected else '  ') + name:<{max(1, list_w - col)}}"[: max(1, list_w - col)]
            stdscr.addstr(row, col, name_str, attr)
        except curses.error:
            pass

    # Right side: Theme Info Card
    if w > 45:
        cur_name = names[sel] if 0 <= sel < len(names) else "default"
        card_x = list_w + 3
        card_w = max(1, w - card_x - 2)
        r = top + 2
        try:
            stdscr.addstr(r, card_x, f"THEME: {cur_name.upper()}"[:card_w], curses.color_pair(1) | curses.A_BOLD)
            if r + 2 < h - 1:
                stdscr.addstr(r + 2, card_x, "Palette Swatches:"[:card_w], curses.color_pair(3))
            if r + 3 < h - 1:
                stdscr.addstr(r + 3, card_x, "  Header  : ▮▮▮▮▮▮▮▮"[:card_w], curses.color_pair(1) | curses.A_BOLD)
            if r + 4 < h - 1:
                stdscr.addstr(r + 4, card_x, "  Current : ▮▮▮▮▮▮▮▮"[:card_w], curses.color_pair(2) | curses.A_BOLD)
            if r + 5 < h - 1:
                stdscr.addstr(r + 5, card_x, "  Accent  : ▮▮▮▮▮▮▮▮"[:card_w], curses.color_pair(3) | curses.A_BOLD)
            if r + 6 < h - 1:
                stdscr.addstr(r + 6, card_x, "  Title   : ▮▮▮▮▮▮▮▮"[:card_w], curses.color_pair(5) | curses.A_BOLD)
            if r + 8 < h - 1:
                stdscr.addstr(r + 8, card_x, "Press ENTER to apply, ESC to cancel"[:card_w], curses.color_pair(6) | curses.A_DIM)
        except curses.error:
            pass


def _draw_search(stdscr, h: int, w: int, sq, sresults, ssel, ssearching, smsg,
                 sbucket: dict | None = None, top: int = 4) -> None:
    # Clear content area safely (w - 2 prevents right-margin overflow)
    for r in range(top, max(top + 1, h - 1)):
        try:
            stdscr.addstr(r, 0, " " * max(0, w - 2), curses.color_pair(6))
        except curses.error:
            pass

    # Input line
    line = f" 🔍 Search: {sq}_"
    try:
        stdscr.addstr(top, 0, line[: max(1, w - 2)], curses.A_BOLD | curses.color_pair(3))
    except curses.error:
        pass

    row = top + 2
    if ssearching:
        try:
            stdscr.addstr(row, 0, f"  ⚡ searching for {sq!r}…"[: max(1, w - 2)], curses.color_pair(5) | curses.A_BOLD)
        except curses.error:
            pass
    elif smsg:
        try:
            stdscr.addstr(row, 0, f"  ✖ {smsg}"[: max(1, w - 2)], curses.color_pair(4))
        except curses.error:
            pass
    elif sresults:
        for i, r in enumerate(sresults):
            if row >= h - 2:
                break
            dur = _fmt_time(r.get("duration"))
            channel = r.get("channel") or ""
            mark = "▸" if i == ssel else " "
            title_avail = max(1, w - 36)
            title_part = _truncate_to_width(r.get("title") or "", title_avail)
            pad_title = " " * max(0, title_avail - _display_width(title_part))
            body = _truncate_to_width(
                f"  {mark} {i + 1:>2}.  {title_part}{pad_title}  [{dur:>5}]  {channel[:16]}",
                max(1, w - 2)
            )
            attr = curses.color_pair(2) | curses.A_BOLD if i == ssel else curses.color_pair(6)
            if i == ssel:
                attr |= curses.A_REVERSE
            try:
                stdscr.addstr(row, 0, body, attr)
            except curses.error:
                pass
            row += 1
    else:
        sugg = (sbucket or {}).get("suggest") or []
        sugg_sel = (sbucket or {}).get("sugg_sel", 0)
        if sugg:
            for i, s in enumerate(sugg[:8]):
                if row >= h - 2:
                    break
                is_sel = (i == sugg_sel)
                mark = "▸" if is_sel else " "
                attr = (curses.color_pair(1) | curses.A_BOLD | curses.A_REVERSE) if is_sel else curses.color_pair(6)
                try:
                    stdscr.addstr(row, 0, (f"  {mark} {s}")[: max(1, w - 2)], attr)
                except curses.error:
                    pass
                row += 1
            try:
                stdscr.addstr(row + 1, 0, "  tab / → autofill · enter search · ↑/↓ navigate suggestions"[: max(1, w - 2)],
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass
        else:
            try:
                stdscr.addstr(row, 0, "  type any song, artist, or movie (e.g. coldplay, arijit singh, blinding lights)"[: max(1, w - 2)],
                              curses.color_pair(6) | curses.A_DIM)
            except curses.error:
                pass

    try:
        stdscr.addstr(h - 1, 0, ("  enter play · tab add to queue · ↑/↓ navigate · esc back")[: max(1, w - 2)],
                      curses.color_pair(6) | curses.A_DIM)
    except curses.error:
        pass
