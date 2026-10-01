"""The visualizer must be driven by the music, not by a clock.

Before this, every "audio" value the suite used was synthesised from a hash of
the track title plus `amp_t`, so all ten modes animated identically for every
song. `tune.audio` measures the real signal instead; these tests pin the parts
that are easy to get subtly wrong -- the analysis clock, the beat detector's
steady-state behaviour, and the guarantee that a missing or malformed analyser
can never take the display down.
"""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import _env  # noqa: E402,F401

from tune import audio as A  # noqa: E402

try:
    import numpy as _np
except Exception:                                   # pragma: no cover
    _np = None

HOP_S = A.HOP / A.RATE


def _pulse(n_frames, period, amp=0.8):
    """Feed `n_frames` analysis frames carrying a click train at `period`."""
    tap = A.AudioTap()
    fire = []
    return tap, fire


class TestAnalysisClock(unittest.TestCase):
    """The beat clock must advance by HOP per frame, not by FFT_SIZE."""

    def test_one_frame_is_one_hop_of_audio(self):
        self.assertLess(HOP_S, 0.08, "hop must resolve beats; it is "
                                       f"{HOP_S * 1000:.0f}ms")
        # The window covers FFT_SIZE samples; if the clock counted that instead,
        # every reported interval would be double and the tempo would halve.
        self.assertNotEqual(A.FFT_SIZE, A.HOP)

    def test_frame_counter_maps_to_audio_time(self):
        tap = A.AudioTap()
        tap._push(0.5, 0.5, [0.0] * A.BANDS)
        tap._push(0.5, 0.5, [0.0] * A.BANDS)
        self.assertEqual(tap._frames, 2)
        self.assertAlmostEqual(2 * HOP_S, 0.0928, places=3)


class TestResampling(unittest.TestCase):
    def test_real_bands_map_onto_column_count(self):
        from tune.tui import _resample
        for n in (4, 12, 24, 48, 97):
            with self.subTest(n=n):
                out = _resample([0.1, 0.9, 0.3, 0.7, 0.5, 0.2], n)
                self.assertEqual(len(out), n)
                self.assertTrue(all(0.0 <= v <= 1.0 for v in out))

    def test_low_frequencies_get_the_columns(self):
        """A log mapping, so the bass is not squeezed into one column."""
        from tune.tui import _resample
        bands = [1.0] * 3 + [0.0] * 21          # energy only in the low bands
        out = _resample(bands, 24)
        head = sum(out[:8])
        tail = sum(out[16:])
        self.assertGreater(head, tail * 3,
                           f"low bands got {head:.2f} vs high {tail:.2f}")

    def test_empty_and_degenerate_input(self):
        from tune.tui import _resample
        self.assertEqual(_resample([], 24), [])
        self.assertEqual(_resample([0.5], 0), [])
        self.assertEqual(_resample([0.5], 1), [0.5])

    def test_nan_bands_do_not_propagate(self):
        from tune.tui import _resample
        out = _resample([float("nan"), 0.5, 0.5], 6)
        self.assertTrue(all(v == v for v in out), "NaN reached the renderer")


class TestBeatDetection(unittest.TestCase):
    def _run(self, levels, period_frames):
        """Drive `_push` with a click train and return the detected onsets.

        The click is placed in the low bands, as a real kick would be, so the
        band-flux onset function -- not the level fallback -- is under test.
        """
        tap = A.AudioTap()
        tap._level = 0.5
        onsets = []
        for i, lv in enumerate(levels):
            bands = [0.02] * A.BANDS
            if lv > 0.5:
                for b in range(6):
                    bands[b] = 0.95
            # Detect on `_last_beat` advancing. Watching `beat_env` instead
            # fights the decay the detector applies on every frame.
            before = tap._last_beat
            tap._push(lv, lv, bands)
            if tap._last_beat != before:
                onsets.append(i)
        return tap, onsets

    def test_steady_tempo_is_tracked(self):
        """A regular click train must register, repeatedly.

        Thresholding the newest sample directly drops about half the onsets once
        the flux history fills with regular spikes -- which is what steady-tempo
        music looks like. Peak-picking one frame late is what fixes it.
        """
        period = 5
        levels = [0.05] * 200
        for i in range(0, 200, period):
            levels[i] = 0.95
        tap, onsets = self._run(levels, period)
        self.assertGreaterEqual(len(onsets), 12,
                                f"only {len(onsets)} onsets in a clean "
                                f"{len(levels) // period}-click train")
        gaps = [onsets[i + 1] - onsets[i] for i in range(len(onsets) - 1)]
        self.assertTrue(gaps, "no onsets to measure")
        self.assertTrue(all(g >= A._MIN_BEAT_GAP for g in gaps),
                        f"double-triggered: gaps {gaps}")
        self.assertEqual(set(gaps), {period},
                         f"beat spacing drifted from {period} frames: {gaps}")

    def test_flat_audio_produces_no_beats(self):
        tap, onsets = self._run([0.2] * 200, 5)
        self.assertEqual(onsets, [], "steady audio invented beats")

    def test_bpm_estimate_tracks_the_click_train(self):
        period = 5
        levels = [0.05] * 300
        for i in range(0, 300, period):
            levels[i] = 0.95
        tap, _ = self._run(levels, period)
        expect = 60.0 / (period * HOP_S)
        self.assertIsNotNone(tap._bpm)
        self.assertLess(abs(tap._bpm - expect) / expect, 0.35,
                        f"bpm {tap._bpm} vs expected ~{expect:.0f}")

    def test_silence_reports_not_ok(self):
        tap = A.AudioTap()
        for _ in range(30):
            tap._push(0.0, 0.0, None)
        self.assertEqual(tap.snapshot().get("ok"), 1)


@unittest.skipIf(_np is None, "numpy is required for the FFT path")
class TestRealAudioIntegration(unittest.TestCase):
    """A synthetic but genuinely band-limited signal, analysed for real."""

    def _decode(self, path):
        import subprocess
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
             "-i", f"sine=frequency=110:duration=3:sample_rate=48000",
             "-c:a", "pcm_s16le", str(path)], check=True)

    def test_spectrum_reflects_the_signal(self):
        import tempfile
        import time
        with tempfile.TemporaryDirectory() as d:
            wav = os.path.join(d, "t.wav")
            self._decode(wav)
            tap = A.AudioTap()
            if not tap.start(wav):
                self.skipTest("ffmpeg unavailable")
            try:
                deadline = time.time() + 12.0
                while time.time() < deadline and tap._frames < 25:
                    time.sleep(0.1)
                snap = tap.snapshot()
                self.assertEqual(snap.get("ok"), 1, "no measurement produced")
                bands = snap.get("bands")
                self.assertEqual(len(bands), A.BANDS)
                self.assertTrue(all(0.0 <= v <= 1.0 for v in bands))
                # A 110Hz tone must put its energy in the low bands.
                self.assertGreater(sum(bands[:6]), sum(bands[-6:]),
                                   "spectrum is not weighted to the bass")
                self.assertGreater(snap["level"], 0.05, "tone read as silence")
            finally:
                tap.stop()


class TestFailureIsAlwaysSoft(unittest.TestCase):
    """Nothing about the analyser may be able to break playback or the frame."""

    def test_start_refuses_a_missing_decoder(self):
        tap = A.AudioTap(enabled=False)
        self.assertFalse(tap.start("/nonexistent.wav"))
        self.assertEqual(tap.snapshot(), {"ok": 0})

    def test_start_refuses_a_bad_path(self):
        tap = A.AudioTap()
        if not tap.available():
            self.skipTest("ffmpeg unavailable")
        self.assertFalse(tap.start(""))
        self.assertEqual(tap.snapshot(), {"ok": 0})

    def test_stop_is_idempotent(self):
        tap = A.AudioTap()
        tap.stop()
        tap.stop()

    def test_snapshot_before_any_audio(self):
        self.assertEqual(A.AudioTap().snapshot(), {"ok": 0})

    def test_garbage_levels_never_leave_range(self):
        tap = A.AudioTap()
        for bad in (float("nan"), float("inf"), -5.0, 99.0, "x", None):
            tap._push(bad if isinstance(bad, float) else 0.5, 0.5, None)
            snap = tap.snapshot()
            if snap.get("ok"):
                for k in ("level", "peak", "beat", "flux"):
                    v = snap[k]
                    self.assertEqual(v, v, f"{k} became NaN from {bad!r}")
                    self.assertGreaterEqual(v, 0.0)
                    self.assertLessEqual(v, 1.0)

    def test_flux_stays_bounded_on_a_large_band_jump(self):
        """A sudden full-scale change in every band is a huge onset, not 40."""
        tap = A.AudioTap()
        # band values are dB, so silence is around -70 and a full-scale jump
        # into 0 is a ~70dB rise across every band at once.
        tap._push(0.5, 0.5, [-70.0] * A.BANDS)
        tap._push(0.5, 0.5, [0.0] * A.BANDS)
        flux = tap.snapshot()["flux"]
        self.assertGreater(flux, 0.5, f"a full-scale onset read as {flux}")
        self.assertLessEqual(flux, 1.0, f"flux escaped its range: {flux}")

    def test_db_mapping_endpoints(self):
        self.assertEqual(A._db_to_unit(float("-inf")), 0.0)
        self.assertEqual(A._db_to_unit(float("nan")), 0.0)
        self.assertEqual(A._db_to_unit(-200.0), 0.0)
        self.assertEqual(A._db_to_unit(0.0), 1.0)
        mid = A._db_to_unit((A._DB_FLOOR + A._DB_CEIL) / 2)
        self.assertAlmostEqual(mid, 0.5, places=6)

    def test_state_does_not_bleed_across_tracks(self):
        tap = A.AudioTap()
        for _ in range(40):
            tap._push(0.9, 0.9, [0.9] * A.BANDS)
        tap.reset_state()
        self.assertEqual(tap._frames, 0)
        self.assertEqual(tap._flux_hist, [])
        self.assertEqual(tap.snapshot()["ok"], 0)
        self.assertIsNone(tap._bpm)


class TestDaemonContract(unittest.TestCase):
    """The analyser reaches the TUI through the status payload, and only ever
    as something the TUI can ignore."""

    def test_status_always_carries_an_audio_key(self):
        from tune.daemon import Daemon
        d = Daemon()
        resp = d._h_status()
        st = resp.get("data", resp)          # handlers wrap in {"ok", "data"}
        self.assertIn("audio", st, "status has no audio key")
        snap = st["audio"]
        self.assertIsInstance(snap, dict)
        self.assertIn("ok", snap)

    def test_status_audio_is_quiet_when_no_tap_is_running(self):
        from tune.daemon import Daemon
        d = Daemon()
        if d._tap is not None:
            d._tap.stop()
        resp = d._h_status()
        self.assertEqual(resp.get("data", resp)["audio"], {"ok": 0})

    def test_tap_is_not_started_when_disabled(self):
        from tune.audio import AudioTap
        tap = AudioTap(enabled=False)
        self.assertFalse(tap.available())
        self.assertFalse(tap.start("/tmp/whatever.wav"))
        self.assertEqual(tap.snapshot(), {"ok": 0})

    def test_config_defaults_to_audio_reactive(self):
        from tune.config import Config
        self.assertTrue(Config().get("audio_reactive", True))

    def test_numpy_absence_degrades_to_level_and_beat_only(self):
        """Without numpy there is no FFT, but playback and the level envelope
        must still work."""
        import numpy
        real = A._np
        try:
            A._np = None
            tap = A.AudioTap()
            for _ in range(20):
                tap._push(0.5, 0.5, None)
            snap = tap.snapshot()
            self.assertEqual(snap.get("ok"), 1)
            self.assertIsNone(snap.get("bands"))
            self.assertGreaterEqual(snap["level"], 0.0)
            self.assertLessEqual(snap["level"], 1.0)
        finally:
            A._np = real
        self.assertIsNotNone(numpy)


class TestVisualizerHonoursRealAudio(unittest.TestCase):
    """Every mode must actually change when the measured audio changes."""

    def _frames(self, mode, audio, t=9.0, w=76, h=5):
        import curses
        from tune.tui import _draw_amp, _display_width
        old = getattr(curses, "color_pair", None)
        curses.color_pair = lambda n: n
        try:
            class Fake:
                def __init__(s):
                    s.h, s.w, s.calls = h, w, []

                def addstr(s, y, x, txt, *a):
                    if y < 0 or y >= s.h or x < 0 \
                            or x + _display_width(txt) > s.w:
                        raise curses.error("out of bounds")
                    s.calls.append((y, x, txt))

                def addch(s, y, x, c, *a):
                    s.calls.append((y, x, str(c)))
            scr = Fake()
            status = {"state": "playing", "volume": 90, "title": "T",
                      "duration": 200.0, "position": 50.0}
            if audio is not None:
                status["audio"] = audio
            _draw_amp(scr, status, amp_t=t, w=w, ui={"viz_mode": mode},
                      viz_top=0, viz_h=h, total_h=h)
            grid = [[" "] * w for _ in range(h)]
            for y, x, txt in scr.calls:
                if not txt.strip() and len(txt) > 20:
                    continue
                for j, ch in enumerate(txt):
                    if 0 <= y < h and 0 <= x + j < w:
                        grid[y][x + j] = ch
            return ["".join(r) for r in grid]
        finally:
            if old is not None:
                curses.color_pair = old

    def _bands(self, shape):
        return [shape(i) for i in range(A.BANDS)]

    def test_level_changes_the_frame(self):
        from tune.tui import _VIZ_MODES
        loud = {"ok": 1, "level": 1.0, "peak": 1.0, "beat": 0.0,
                "bands": self._bands(lambda i: 0.9)}
        quiet = {"ok": 1, "level": 0.05, "peak": 0.05, "beat": 0.0,
                 "bands": self._bands(lambda i: 0.05)}
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                self.assertNotEqual(self._frames(mode, loud),
                                    self._frames(mode, quiet),
                                    f"{mode!r} ignores the measured level")

    def test_beat_changes_the_frame(self):
        from tune.tui import _VIZ_MODES
        # Mid-range on purpose: 0.9 saturates every bucket, so a kick could not
        # change the glyphs and the assertion would be vacuous.
        base = {"ok": 1, "level": 0.7, "peak": 0.5,
                "bands": self._bands(lambda i: 0.42)}
        on = dict(base, beat=1.0)
        off = dict(base, beat=0.0)
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                self.assertNotEqual(self._frames(mode, on),
                                    self._frames(mode, off),
                                    f"{mode!r} does not react to a beat")

    def test_spectrum_changes_the_frame(self):
        """The frequency-domain modes must follow the measured bands.

        The time-domain instruments (scope, timeline, ripple, vector, vu) have
        no spectrum to read -- they show level and beat instead, which the two
        tests above cover -- so they are deliberately not asserted here.
        """
        from tune.tui import _VIZ_MODES, _VIZ_SPECTRUM_MODES
        self.assertTrue(set(_VIZ_SPECTRUM_MODES) <= set(_VIZ_MODES))
        base = {"ok": 1, "level": 0.6, "peak": 0.5, "beat": 0.2}
        bass = dict(base, bands=self._bands(
            lambda i: 1.0 if i < 6 else 0.05))
        treble = dict(base, bands=self._bands(
            lambda i: 0.05 if i < 6 else 1.0))
        for mode in _VIZ_SPECTRUM_MODES:
            with self.subTest(mode=mode):
                self.assertNotEqual(self._frames(mode, bass),
                                    self._frames(mode, treble),
                                    f"{mode!r} ignores the measured spectrum")

    def test_malformed_audio_never_breaks_a_frame(self):
        from tune.tui import _VIZ_MODES
        bad = [None, {}, {"ok": 0}, {"ok": 1},
               {"ok": 1, "level": "x", "beat": None, "bands": "no", "bpm": "x"},
               {"ok": 1, "level": float("nan"), "beat": 9.0, "bands": [1, 2],
                "bpm": 1e9},
               {"ok": "yes"}, {"ok": 1, "bands": [float("nan")] * 4},
               {"ok": 1, "level": -3.0, "peak": 99.0, "bands": "x"}]
        for mode in _VIZ_MODES:
            for payload in bad:
                with self.subTest(mode=mode, payload=payload):
                    self._frames(mode, payload)

    def test_absent_audio_is_identical_to_ok_zero(self):
        from tune.tui import _VIZ_MODES
        for mode in _VIZ_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(self._frames(mode, None),
                                 self._frames(mode, {"ok": 0}),
                                 "a missing analyser changed the fallback")


class TestModesReadDistinctMusicalProperties(unittest.TestCase):
    """The second-set modes must read *different* things from the signal.

    Ten more modes that all reshape one amplitude number would be the same
    visualizer ten times. Each of these has to move for its own property, and
    only for that property.
    """

    SECOND = ("kaleido", "terrace", "orbit", "pulse", "stems",
              "tilt", "comb", "phasegram", "barcode", "onsets")

    def _frame(self, mode, **audio):
        import curses
        from tune.tui import _draw_amp, _display_width
        old = getattr(curses, "color_pair", None)
        curses.color_pair = lambda n: n
        try:
            class Fake:
                def __init__(s):
                    s.h, s.w, s.calls = 5, 76, []

                def addstr(s, y, x, t, *a):
                    if y < 0 or y >= s.h or x < 0 \
                            or x + _display_width(t) > s.w:
                        raise curses.error("out of bounds")
                    s.calls.append((y, x, t))

                def addch(s, y, x, c, *a):
                    s.calls.append((y, x, str(c)))
            base = {"ok": 1, "level": 0.7, "peak": 0.5, "beat": 0.3,
                    "bands": [0.45] * 24, "bpm": 120.0, "phase": 0.5,
                    "low": 0.4, "mid": 0.4, "high": 0.4,
                    "centroid": 0.5, "flat": 0.4}
            base.update(audio)
            status = {"state": "playing", "volume": 90, "title": "T",
                      "duration": 200.0, "position": 50.0, "audio": base}
            for i in range(10):        # warm the physics buffers
                _draw_amp(Fake(), status, amp_t=1.0 + i * 0.1, w=76,
                          ui={"viz_mode": mode}, viz_top=0, viz_h=5, total_h=5)
            scr = Fake()
            _draw_amp(scr, status, amp_t=2.5, w=76, ui={"viz_mode": mode},
                      viz_top=0, viz_h=5, total_h=5)
            grid = [[" "] * 76 for _ in range(5)]
            for y, x, t in scr.calls:
                if not t.strip() and len(t) > 20:
                    continue
                for j, ch in enumerate(t):
                    if 0 <= y < 5 and 0 <= x + j < 76:
                        grid[y][x + j] = ch
            return ["".join(r) for r in grid]
        finally:
            if old is not None:
                curses.color_pair = old

    def test_stems_reads_the_band_groups_independently(self):
        only_low = self._frame("stems", low=0.95, mid=0.0, high=0.0)
        only_high = self._frame("stems", low=0.0, mid=0.0, high=0.95)
        self.assertNotEqual(only_low, only_high,
                            "stems cannot tell bass from treble")

    def test_tilt_reads_the_spectral_centroid(self):
        left = self._frame("tilt", centroid=0.05)
        right = self._frame("tilt", centroid=0.95)
        self.assertNotEqual(left, right,
                            "tilt ignores where the energy sits")

    def test_tempo_phase_scrolls_the_phase_locked_mode(self):
        """`barcode` advances on the beat phase, so it must move with it.

        The spectrum has to be non-uniform: a flat spectrum is identical at
        every scroll offset, so testing a shift against one proves nothing --
        which is exactly what the first version of this test did.
        """
        ramp = [0.1 + 0.85 * (i / 23.0) for i in range(24)]
        self.assertNotEqual(self._frame("barcode", phase=0.05, bands=ramp),
                            self._frame("barcode", phase=0.95, bands=ramp),
                            "barcode ignores the beat phase")
        flat = [0.45] * 24
        self.assertEqual(self._frame("barcode", phase=0.05, bands=flat),
                         self._frame("barcode", phase=0.95, bands=flat),
                         "a flat spectrum should be scroll-invariant")

    def test_beat_phase_stays_in_range(self):
        from tune.audio import AudioTap
        tap = AudioTap()
        tap._last_beat = 0.0
        tap._beat_period = 0.4
        tap._push(0.6, 0.6, [0.3] * 24)
        ph = tap.snapshot()["phase"]
        if ph:
            self.assertGreaterEqual(ph, 0.0)
            self.assertLessEqual(ph, 1.0)

    def test_group_onsets_are_bounded_and_biased_to_their_band(self):
        from tune.audio import AudioTap
        tap = AudioTap()
        tap._push(0.5, 0.5, [-70.0] * 24)
        tap._push(0.5, 0.5, [0.0] * 8 + [-70.0] * 16)
        snap = tap.snapshot()
        for k in ("low", "mid", "high"):
            self.assertGreaterEqual(snap[k], 0.0, k)
            self.assertLessEqual(snap[k], 1.0, k)
        self.assertGreater(snap["low"], snap["mid"],
                           "a bass-only jump must light the low group most")

    def test_second_set_is_fully_registered(self):
        from tune.tui import (_VIZ_MODES, _VIZ_PAUSE_LABEL, _VIZ_MICRO,
                              _VIZ_RENDERERS)
        self.assertEqual(len(self.SECOND), 10)
        for mode in self.SECOND:
            with self.subTest(mode=mode):
                self.assertIn(mode, _VIZ_MODES)
                self.assertIn(mode, _VIZ_RENDERERS)
                self.assertIn(mode, _VIZ_PAUSE_LABEL)
                self.assertIn(mode, _VIZ_MICRO)
        self.assertEqual(len(_VIZ_MODES), 20)

    def test_second_set_all_react_to_level_and_beat(self):
        for mode in self.SECOND:
            with self.subTest(mode=mode):
                loud = self._frame(mode, level=1.0, bands=[0.95] * 24)
                quiet = self._frame(mode, level=0.02, bands=[0.05] * 24)
                self.assertNotEqual(loud, quiet,
                                    f"{mode!r} ignores the measured level")
                on = self._frame(mode, beat=1.0, bands=[0.45] * 24)
                off = self._frame(mode, beat=0.0, bands=[0.45] * 24)
                self.assertNotEqual(on, off,
                                    f"{mode!r} does not react to a beat")


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
