"""Quality gates for the visualizer suite.

These encode the two complaints that motivated the rewrite:

  1. "not visualizers" - every mode must be *driven by the audio*. A mode that
     renders the same picture whatever the level is decoration, not an
     instrument, so each one is rendered at a whisper and at full blast and must
     visibly change.
  2. "not clean" - the old suite dithered every covered cell, which shredded
     bars into confetti. Each mode must lay down a solid, connected shape
     rather than a sparse scatter, so we assert a minimum ink density and that
     the ink forms runs instead of isolated specks.
"""
import curses
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import _env  # noqa: E402,F401

from tune.tui import _VIZ_MODES, _draw_amp, _display_width  # noqa: E402

W, H = 76, 5


class VisualizerTestBase(unittest.TestCase):
    """curses.color_pair needs initscr(); stub it so we can render headless."""

    def setUp(self):
        self._orig = getattr(curses, "color_pair", None)
        curses.color_pair = lambda n: n

    def tearDown(self):
        if self._orig is not None:
            curses.color_pair = self._orig


class _Fake:
    """Minimal curses stand-in that records every draw and enforces bounds."""

    def __init__(self, h=H, w=W):
        self.h, self.w, self.calls = h, w, []

    def addstr(self, y, x, t, *a):
        if y < 0 or y >= self.h or x < 0 or x + _display_width(t) > self.w:
            raise curses.error(f"out of bounds y={y} x={x}")
        self.calls.append((y, x, t))

    def addch(self, y, x, c, *a):
        self.calls.append((y, x, str(c)))


def _grid(scr, w=W, h=H):
    """Reassemble a recorded screen into h strings."""
    grid = [[" "] * w for _ in range(h)]
    for y, x, t_ in scr.calls:
        if not t_.strip() and len(t_) > 20:
            continue                    # the up-front row blank
        for j, ch in enumerate(t_):
            if 0 <= y < h and 0 <= x + j < w:
                grid[y][x + j] = ch
    return ["".join(r) for r in grid]


def _render(mode, volume, t, w=W, h=H, warm=8):
    """Render `mode` and return the frame as a list of h strings."""
    ui = {"viz_mode": mode}
    status = {"state": "playing", "title": "T", "volume": volume,
              "duration": 200.0, "position": 50.0, "dj_mode": False}
    scr = _Fake(h, w)
    for i in range(warm):          # let physics buffers reach steady state
        _draw_amp(scr, status, amp_t=t + i * 0.09, w=w, ui=ui,
                  viz_top=0, viz_h=h, total_h=h)
    return _grid(scr, w, h)


def _ink(lines):
    return sum(1 for ln in lines for ch in ln if ch not in " ")


def _cells(lines):
    return [(x, y) for y, ln in enumerate(lines) for x, ch in enumerate(ln)
            if ch != " "]


def _isolated_fraction(lines) -> float:
    """Share of ink cells with no ink neighbour in any of the 4 directions."""
    cells = set(_cells(lines))
    if not cells:
        return 1.0
    bad = sum(1 for x, y in cells
              if not any((x + dx, y + dy) in cells
                         for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))))
    return bad / len(cells)


def _directional_coverage(lines) -> float:
    """Share of ink cells sitting inside a straight run of >=3.

    This is the "is it organised" measure. A clean bar analyzer wins on the
    vertical axis (solid columns), a waveform or spectrogram on the horizontal.
    Confetti wins on neither. Measured across the current suite every mode
    scores >=60%, while a random scatter of the same ink scores far lower.
    """
    cells = set(_cells(lines))
    if not cells:
        return 0.0
    w = max(len(ln) for ln in lines)
    h = len(lines)

    def axis(dx, dy):
        ok = 0
        for x, y in cells:
            run = 0
            for s in (1, -1):
                nx, ny = x + dx * s, y + dy * s
                while 0 <= nx < w and 0 <= ny < h and (nx, ny) in cells:
                    run += 1
                    nx += dx * s
                    ny += dy * s
            if run + 1 >= 3:
                ok += 1
        return ok / len(cells)

    return max(axis(1, 0), axis(0, 1))


class TestEveryModeIsAudioDriven(VisualizerTestBase):
    """A mode that ignores the audio is decoration, not a visualizer."""

    def test_each_mode_reacts_to_level(self):
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                quiet = _render(mode, volume=0, t=8.0)
                loud = _render(mode, volume=130, t=8.0)
                self.assertNotEqual(
                    quiet, loud,
                    f"{mode!r} renders identically at silence and full volume")

    def test_each_mode_reacts_over_time(self):
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                a = _render(mode, volume=90, t=3.0)
                b = _render(mode, volume=90, t=9.0)
                self.assertNotEqual(a, b, f"{mode!r} is frozen in time")

    def test_no_mode_is_blank(self):
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                lines = _render(mode, volume=90, t=8.0)
                self.assertGreater(_ink(lines), 20,
                                   f"{mode!r} rendered an essentially empty frame")


class TestEveryModeIsClean(VisualizerTestBase):
    """Organised shapes, not confetti.

    Thresholds are set from measured values, with headroom: the current suite
    scores 64-100% directional coverage and 0-11% isolated ink. A bar
    analyzer legitimately has isolated marks (peak caps, ruler ticks), so the
    isolated bound is loose; the coverage bound is the one that actually
    catches a scattered field.
    """

    def test_ink_is_organised_into_runs(self):
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                lines = _render(mode, volume=90, t=8.0)
                cov = _directional_coverage(lines)
                self.assertGreater(
                    cov, 0.50,
                    f"{mode!r} directional coverage {cov:.0%} - the ink is "
                    f"scattered rather than forming a readable shape")

    def test_isolated_speckle_is_bounded(self):
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                lines = _render(mode, volume=90, t=8.0)
                iso = _isolated_fraction(lines)
                self.assertLess(
                    iso, 0.30,
                    f"{mode!r} has {iso:.0%} isolated ink cells - confetti")

    def test_ink_is_dense_enough_to_read(self):
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                lines = _render(mode, volume=90, t=8.0)
                density = _ink(lines) / float(W * H)
                self.assertGreater(
                    density, 0.10,
                    f"{mode!r} ink density {density:.2%} is too sparse to read")


class TestContainmentAndSizes(VisualizerTestBase):
    SIZES = ((40, 1), (40, 2), (60, 3), (76, 5), (100, 8), (200, 12), (24, 4))

    def test_all_modes_all_sizes_stay_in_bounds(self):
        for mode in _VIZ_MODES:
            for w, h in self.SIZES:
                for state in ("playing", "paused", "idle", "loading"):
                    with self.subTest(mode=mode, w=w, h=h, state=state):
                        ui = {"viz_mode": mode}
                        status = {"state": state, "volume": 80, "title": "T"}
                        scr = _Fake(h, w)      # raises if anything overflows
                        _draw_amp(scr, status, amp_t=12.3, w=w, ui=ui,
                                  viz_top=0, viz_h=h, total_h=h)

    def test_bad_input_does_not_crash(self):
        for mode in _VIZ_MODES:
            for st in (None, "", "weird"):
                for vol in (0, None, 999):
                    with self.subTest(mode=mode, state=st, vol=vol):
                        _draw_amp(_Fake(), {"state": st, "volume": vol},
                                  amp_t=0.0, w=W, ui={"viz_mode": mode},
                                  viz_top=0, viz_h=H, total_h=H)


class TestCacheKeys(VisualizerTestBase):
    def test_modes_use_namespaced_caches(self):
        """Cache keys live under vizc_ so modes cannot bleed into each other
        and stale entries can be dropped wholesale on a switch."""
        ui = {"viz_mode": "spectrum"}
        _draw_amp(_Fake(), {"state": "playing", "volume": 90}, amp_t=4.0,
                  w=W, ui=ui, viz_top=0, viz_h=H, total_h=H)
        keys = [k for k in ui if k.startswith("vizc_")]
        self.assertTrue(keys, "expected at least one namespaced cache key")
        for k in keys:
            self.assertTrue(k.startswith("vizc_"), f"{k!r} is not namespaced")

    def test_switching_modes_drops_every_cache(self):
        from tune.tui import _cycle_viz_mode
        ui = {"viz_mode": _VIZ_MODES[0]}
        _draw_amp(_Fake(), {"state": "playing", "volume": 90}, amp_t=4.0,
                  w=W, ui=ui, viz_top=0, viz_h=H, total_h=H)
        _cycle_viz_mode(ui)
        leftovers = [k for k in ui
                     if (k.startswith("vizc_") or k.startswith("viz_"))
                     and k not in ("viz_mode", "viz_toast", "viz_toast_t")]
        self.assertEqual(leftovers, [],
                         f"stale visualizer caches survived a switch: {leftovers}")


class TestLegacyModeMap(VisualizerTestBase):
    """`_draw_amp` runs every configured mode through `_VIZ_LEGACY`, so a live
    mode name used as a *key* silently remaps that mode to something else.

    That is not hypothetical: "matrix" was in the map pointing at "harvest", so
    the two modes drew byte-identical frames and one of the ten designs was
    simply missing.
    """

    def test_no_live_mode_name_is_a_legacy_key(self):
        from tune.tui import _VIZ_LEGACY
        clash = sorted(set(_VIZ_LEGACY) & set(_VIZ_MODES))
        self.assertEqual(clash, [],
                         f"live modes are shadowed by the legacy map: {clash}")

    def test_every_legacy_target_is_live(self):
        from tune.tui import _VIZ_LEGACY
        dead = sorted({v for v in _VIZ_LEGACY.values() if v not in _VIZ_MODES})
        self.assertEqual(dead, [],
                         f"legacy names point at modes that do not exist: {dead}")

    def test_configured_mode_survives_resolution(self):
        """End to end: setting each mode must render *that* mode.

        A stateless mode legitimately writes no cache, so this asserts the
        negative -- whatever cache a mode does write must belong to it, never
        to another mode.
        """
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                ui = {"viz_mode": mode}
                status = {"state": "playing", "title": "T", "volume": 90,
                          "duration": 200.0, "position": 50.0}
                for i in range(6):
                    scr = _Fake(H, W)
                    _draw_amp(scr, status, amp_t=8.0 + i * 0.1, w=W, ui=ui,
                              viz_top=0, viz_h=H, total_h=H)
                foreign = [k for k in ui
                           if k.startswith("vizc_")
                           and not k.startswith(f"vizc_{mode}")]
                self.assertEqual(foreign, [],
                                 f"{mode!r} wrote another mode's cache: {foreign}")

    def test_no_two_modes_render_identically(self):
        """Two designs on the sheet that draw the same picture means one of
        them is not really there."""
        frames = {}
        for mode in _VIZ_MODES:
            ui = {"viz_mode": mode}
            status = {"state": "playing", "title": "T", "volume": 90,
                      "duration": 200.0, "position": 50.0}
            for i in range(8):
                scr = _Fake(H, W)
                _draw_amp(scr, status, amp_t=8.0 + i * 0.1, w=W, ui=ui,
                          viz_top=0, viz_h=H, total_h=H)
            frames[mode] = _grid(scr)
        names = list(frames)
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                self.assertNotEqual(
                    frames[a], frames[b],
                    f"{a!r} and {b!r} render the same frame")

    def test_every_mode_has_a_glyph_ramp_for_the_mini_player(self):
        """`_VIZ_MICRO` is indexed by tone level, so it must be a ramp string.

        It was briefly a pair of display labels, which the mini player's dither
        strip then indexed as if it were a string -- rendering the literal text
        `BAR ANALYZERBAR ANALYZER...` into the panel.
        """
        from tune.tui import _VIZ_MICRO
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                ramp = _VIZ_MICRO.get(mode)
                self.assertIsInstance(ramp, str,
                                      f"{mode!r} has no mini-player ramp")
                self.assertGreaterEqual(len(ramp), 3,
                                        f"{mode!r} ramp is too short to dither")
                self.assertEqual(ramp[0], " ",
                                 f"{mode!r} ramp must start at blank")
        self.assertEqual(set(_VIZ_MICRO) - set(_VIZ_MODES), set(),
                         "_VIZ_MICRO carries entries for modes that do not exist")

    def test_every_mode_has_a_pause_label(self):
        from tune.tui import _VIZ_PAUSE_LABEL
        missing = sorted(set(_VIZ_MODES) - set(_VIZ_PAUSE_LABEL))
        self.assertEqual(missing, [],
                         f"modes with no paused-overlay label: {missing}")

    def test_source_hardcodes_no_dead_mode_name(self):
        """A literal like `ui["viz_mode"] = "plasma"` silently selects a mode
        that no longer exists, and nothing complains -- the keypress just stops
        changing the picture. Scan the module for mode names in string form."""
        import re
        from tune.tui import _VIZ_LEGACY
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "tune", "tui.py"), encoding="utf-8") as fh:
            src = fh.read()
        found = set(re.findall(r'["\']([a-z_]+)["\']', src))
        dead = sorted(n for n in found
                      if n in _VIZ_LEGACY and n not in _VIZ_MODES)
        # Names that legitimately appear as legacy *keys* are fine; what must
        # not appear is a dead name assigned to viz_mode or compared against
        # the live mode list.
        offenders = [n for n in dead
                     if f'viz_mode"] = "{n}"' in src
                     or f"'viz_mode'] = '{n}'" in src
                     or f'in ("{n}",' in src]
        self.assertEqual(offenders, [],
                         f"tui.py assigns or tests dead visualizer names: {offenders}")


if __name__ == "__main__":
    unittest.main()
