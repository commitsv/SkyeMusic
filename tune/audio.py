"""Live audio analysis, so the visualizer responds to the music being played.

Why this is a separate process
------------------------------
The TUI never sees the audio: mpv decodes it and hands it to the output device.
Everything the visualizers displayed was synthesised from a hash of the track
title plus a wall clock, so the picture was decorative and every track animated
alike.

Getting real numbers out of mpv itself was tried first and does not work. Three
routes were measured on mpv 0.41 / ffmpeg 8.1:

  * `astats` + `ametadata=mode=print:file=...` produces correct values, but the
    file is written through a plain sequential stdio handle: over a 20s probe,
    all 19364 bytes appeared only when mpv exited. Nothing live.
  * `ametadata=mode=print:direct=1` (log output) is suppressed by mpv entirely.
  * mpv exposes no audio-level property, and `--af` is a strictly linear chain,
    so libavfilter's `asplit` cannot fan the signal into parallel band
    analysers without re-routing the audio the listener hears.

So the analyser decodes the same source in parallel at a low sample rate and
throws the samples away. It never touches the playback path: if ffmpeg is
missing, the URL is unresolvable, or the decoder dies, `snapshot()` reports
`ok: 0` and the visualizer falls back to its previous behaviour. Playback does
not depend on any of this.

What is measured
----------------
    level   RMS of the window, mapped to 0..1 with fast attack / slow release,
            so peaks hold and decays show -- this is the "amplify as the song
            plays" curve
    bands   a real log-spaced spectrum (numpy FFT), falling back to the previous
            modelled envelope when numpy is unavailable
    beat    spectral-flux onset detection with an adaptive threshold, so the
            detector follows each track instead of needing a per-song constant
    bpm     median of recent beat intervals
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import threading
from pathlib import Path

try:                                  # optional: bands need it, level does not
    import numpy as _np
except Exception:                     # pragma: no cover - exercised by absence
    _np = None

RATE = 11025          # analysis sample rate; ample for level and beat work
FFT_SIZE = 1024
HOP = 512              # ~46ms between frames, so beats are well resolved
BANDS = 24
HISTORY = 4           # FFT frames averaged, to steady the display

_BAND_LO_HZ = 40.0
_BAND_HI_HZ = 5000.0

# Beat-detection tuning.
_FLUX_HISTORY = 48
_MIN_BEAT_GAP = 0.11
_BEAT_SIGMA = 1.1
_BEAT_MIN_FLUX = 0.012

_DB_FLOOR = -62.0
_DB_CEIL = -12.0

_WIN = None            # Hann window, built once
_EDGE_BINS = None      # FFT bin index of each band's lower edge


def _db_to_unit(db: float) -> float:
    if db != db or db == float("-inf"):
        return 0.0
    v = (db - _DB_FLOOR) / (_DB_CEIL - _DB_FLOOR)
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _unit(v) -> float:
    """Coerce anything to a finite 0..1, treating NaN and inf as silence."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v <= 0.0:
        return 0.0
    return 1.0 if v >= 1.0 else v


def _median(xs: list) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) * 0.5


class AudioTap:
    """A parallel decoder feeding level, spectrum and beat detection.

    One instance for the daemon's lifetime; `start` is called on track change.
    Every public method is safe to call from any thread and never blocks on the
    decoder.
    """

    def __init__(self, enabled: bool = True, ffmpeg: str | None = None):
        self.enabled = bool(enabled)
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg")
        self.proc: subprocess.Popen | None = None
        self.url = ""
        self._lock = threading.Lock()
        self._snap = {"ok": 0, "level": 0.0, "peak": 0.0, "beat": 0.0,
                      "flux": 0.0, "bpm": None, "bands": None}
        self._buf = bytearray()
        self._level = 0.0
        self._beat_env = 0.0
        self._flux_hist: list = []
        self._intervals: list = []
        self._bpm = None
        self._last_beat = -10.0
        self._frames = 0
        self._last_flux = None
        self._prev_flux = None
        self._prev_spec = None
        self._band_hist: list = []
        self._band_gain = 1.0
        self._failed = False
        # Per-group onset envelopes (low / mid / high) so a mode can react to a
        # kick separately from a hi-hat -- three numbers a listener can hear
        # apart, where a single broadband level cannot tell them.
        self._group_env = [0.0, 0.0, 0.0]
        self._group_peak = [1e-6, 1e-6, 1e-6]
        self._centroid = 0.0
        self._flat = 0.0
        self._beat_period = 0.5
        global _WIN, _EDGE_BINS
        if _np is not None and _WIN is None:
            _WIN = _np.hanning(FFT_SIZE)
            _EDGE_BINS = []
            for b in range(BANDS):
                f0 = _BAND_LO_HZ * (_BAND_HI_HZ / _BAND_LO_HZ) ** (b / BANDS)
                f1 = _BAND_LO_HZ * (_BAND_HI_HZ / _BAND_LO_HZ) ** ((b + 1) / BANDS)
                lo = max(1, int(f0 * FFT_SIZE / RATE))
                hi = max(lo + 1, int(f1 * FFT_SIZE / RATE))
                _EDGE_BINS.append((lo, min(hi, FFT_SIZE // 2)))

    # -- lifecycle --------------------------------------------------------
    def available(self) -> bool:
        return self.enabled and bool(self.ffmpeg) and not self._failed

    def start(self, url: str) -> bool:
        """Begin analysing `url`. Returns True if a decoder is now running."""
        self.stop()
        if not url or not self.available():
            return False
        # -re paces the decoder at real time. Without it ffmpeg decodes a
        # local file as fast as it can, so the analysis ran the whole song's
        # beats through in the first second while playback was still on bar 1.
        # Streaming sources are paced by the network, but -re costs nothing
        # there and keeps one code path.
        argv = [self.ffmpeg, "-nostdin", "-v", "error", "-nostats", "-re",
                "-i", url, "-vn", "-ac", "1", "-ar", str(RATE),
                "-f", "s16le", "-"]
        try:
            self.proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, bufsize=0)
        except (OSError, ValueError):
            self.proc = None
            self._failed = True
            return False
        self.url = url
        self.reset_state()
        threading.Thread(target=self._reader, args=(self.proc,),
                         daemon=True).start()
        return True

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self.url = ""

    def reset_state(self) -> None:
        """Clear per-track analysis state so nothing bleeds across songs."""
        with self._lock:
            self._level = 0.0
            self._beat_env = 0.0
            self._flux_hist = []
            self._intervals = []
            self._bpm = None
            self._last_beat = -10.0
            self._frames = 0
            self._last_flux = None
            self._prev_flux = None
            self._prev_spec = None
            self._band_hist = []
            self._group_env = [0.0, 0.0, 0.0]
            self._group_peak = [1e-6, 1e-6, 1e-6]
            self._centroid = 0.0
            self._flat = 0.0
            self._beat_period = 0.5
            self._snap = {"ok": 0, "level": 0.0, "peak": 0.0, "beat": 0.0,
                          "flux": 0.0, "bpm": None, "bands": None}

    # -- decoding ---------------------------------------------------------
    def _reader(self, proc: subprocess.Popen) -> None:
        """Pull s16le mono from the decoder and reduce it to measurements.

        A sliding window: one FFT frame every HOP samples, each covering the
        previous FFT_SIZE samples. Consuming non-overlapping FFT_SIZE windows
        while advancing the beat clock by HOP ran the analysis clock at half
        speed, which halved the reported tempo.
        """
        buf = bytearray()
        leftover = b""
        need = FFT_SIZE * 2
        step = HOP * 2
        idle = 0
        while True:
            try:
                # Small reads: stdout is unbuffered, so read(n) blocks until it
                # has n bytes. At real time 8192 bytes is ~0.37s of audio, which
                # delayed the first frame by two seconds -- long enough that the
                # display sat on its fallback for the opening bars of a track.
                chunk = proc.stdout.read(2048)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            # A read can split a 16-bit sample: carry the odd byte forward
            # rather than dropping it, or every later sample is misaligned.
            leftover += chunk
            whole = len(leftover) & ~1
            if not whole:
                continue
            buf += leftover[:whole]
            leftover = leftover[whole:]
            while len(buf) >= need:
                window = bytes(buf[:need])
                del buf[:step]
                if self._consume(window):
                    idle = 0
                else:
                    idle += 1
                    if idle > 400:          # ~18s of nothing: give up
                        proc.kill()
                        break
        with self._lock:
            self._snap = dict(self._snap, ok=0)
        self.proc = None

    def _consume(self, raw: bytes) -> bool:
        """One FFT window. Returns False if the audio is effectively silent."""
        if _np is None:
            return True
        samples = _np.frombuffer(raw, dtype=_np.int16).astype(_np.float32) / 32768.0
        if samples.size < FFT_SIZE:
            return False
        rms = float(_np.sqrt(_np.mean(samples * samples)))
        peak = float(_np.max(_np.abs(samples)))
        if rms <= 1e-5 and peak <= 1e-5:
            self._push(_db_to_unit(-70.0), _db_to_unit(-70.0 - _db_to_unit(-70.0)),
                       None)
            return False

        spec = _np.abs(_np.fft.rfft(samples * _WIN))
        band_db = []
        for lo, hi in _EDGE_BINS:
            m = spec[lo:hi].mean()
            band_db.append(20.0 * math.log10(m + 1e-9))

        self._push(_db_to_unit(20.0 * math.log10(rms + 1e-9)),
                   _db_to_unit(20.0 * math.log10(peak + 1e-9)),
                   band_db)
        return True

    # -- analysis ---------------------------------------------------------
    def _push(self, level: float, peak: float, band_db) -> None:
        with self._lock:
            self._frames += 1
            # `_consume` normalises before calling, but a non-finite or
            # out-of-range value here would poison the envelope and, through
            # it, every renderer. Clamp at this boundary rather than trusting
            # the caller.
            level = _unit(level)
            peak = _unit(peak)

            # Ballistics: snap up, fall away slowly.
            if level > self._level:
                self._level += (level - self._level) * 0.55
            else:
                self._level = max(0.0, self._level - (self._level * 0.14 + 0.003))

            bands = None
            flux = 0.0
            if band_db is not None:
                mx = max(band_db)
                self._band_gain = max(self._band_gain * 0.995, mx) \
                    if mx > 0 else 1.0
                ref = max(-60.0, self._band_gain - 42.0)
                raw = [_db_to_unit(min(0.0, db - ref)) for db in band_db]
                self._band_hist.append(raw)
                if len(self._band_hist) > HISTORY:
                    del self._band_hist[0]
                smoothed = [
                    sum(f[i] for f in self._band_hist) / len(self._band_hist)
                    for i in range(BANDS)
                ]
                bands = smoothed
                # Spectral flux: total positive change in the spectrum. This is
                # the standard onset function and is what makes a kick or a
                # snare register as a beat.
                # Spectral centroid: where the energy sits, normalised so 0 is
                # all bass and 1 is all treble. This is the "brightness" a mix
                # engineer reads off a meter.
                tot = sum(smoothed) + 1e-9
                self._centroid = sum(i * v for i, v in enumerate(smoothed)) / tot \
                    / max(1, BANDS - 1)
                # Spectral flatness: geometric over arithmetic mean. Near 1 is
                # noise-like (a hi-hat, a cymbal), near 0 is tonal (a bass note).
                n = len(smoothed)
                am = tot / n
                gm = math.exp(sum(math.log(v + 1e-6) for v in smoothed) / n)
                self._flat = 0.0 if am <= 1e-9 else min(1.0, gm / am)

                # Group onsets. Splitting the spectrum into low/mid/high and
                # measuring the rise in each group separately is what lets a
                # visualizer snap on the kick while staying still on the hats.
                prevg = self._prev_spec
                if prevg is not None:
                    edges = (0, BANDS // 3, 2 * (BANDS // 3), BANDS)
                    for g in range(3):
                        a, b = edges[g], edges[g + 1]
                        rise = sum(max(0.0, band_db[k] - prevg[k])
                                   for k in range(a, b)) / 8.0
                        self._group_peak[g] = max(self._group_peak[g] * 0.9985,
                                                  rise)
                        pk = self._group_peak[g]
                        hit = 0.0 if pk <= 1e-6 else min(1.0, rise / pk)
                        env = self._group_env[g]
                        # Fast decay: a long tail made every group overlap the
                        # next event, so a mode reading "low" could not tell a
                        # kick from the hat that followed it half a beat later.
                        self._group_env[g] = (hit if hit > env
                                              else max(0.0, env * 0.55))
                prev = self._prev_spec
                self._prev_spec = band_db
                if prev is not None:
                    flux = sum(max(0.0, band_db[i] - prev[i])
                               for i in range(BANDS)) / 40.0
                    flux = 0.0 if flux != flux else min(1.0, flux)
            else:
                flux = max(0.0, level - (sum(self._flux_hist) / len(self._flux_hist)
                                          if self._flux_hist else level))

            self._flux_hist.append(flux)
            if len(self._flux_hist) > _FLUX_HISTORY:
                del self._flux_hist[0]

            if len(self._flux_hist) >= 12:
                med = _median(self._flux_hist)
                var = sum((f - med) ** 2 for f in self._flux_hist) / len(self._flux_hist)
                thr = med + _BEAT_SIGMA * math.sqrt(var)
            else:
                thr = 1.0

            # Peak-pick one frame late. Testing the newest sample directly
            # misses onsets once the flux history has filled with regular
            # spikes -- which is exactly what steady-tempo music looks like,
            # and it dropped half the beats in testing. A beat is a *local*
            # maximum, so judge the previous frame once its successor is known.
            t = self._frames * (HOP / RATE)
            cand = self._last_flux
            gap = t - self._last_beat
            if cand is not None and self._prev_flux is not None \
                    and cand > self._prev_flux and cand >= flux \
                    and cand >= _BEAT_MIN_FLUX and cand > thr \
                    and gap >= _MIN_BEAT_GAP and self._level > 0.08:
                self._last_beat = t
                self._beat_env = 1.0
                if gap < 2.0:
                    self._intervals.append(gap)
                    if len(self._intervals) > 12:
                        del self._intervals[0]
                    med = _median(self._intervals)
                    if med > 0.0:
                        self._bpm = 60.0 / med
                        self._beat_period = med
            else:
                self._beat_env = max(0.0, self._beat_env - 0.14)
            self._prev_flux = self._last_flux
            self._last_flux = flux

            self._snap = {
                "ok": 1,
                "level": round(self._level, 4),
                "peak": round(min(1.0, max(0.0, peak) + self._level * 0.4), 4),
                "beat": round(self._beat_env, 4),
                "flux": round(flux, 4),
                "bpm": round(self._bpm, 1) if self._bpm else None,
                "bands": [round(b, 4) for b in bands] if bands else None,
                # Position within the current beat, 0 at the onset and rising to
                # 1 just before the next. Lets a mode lock its motion to the
                # track's own tempo instead of a wall clock.
                "phase": round(min(1.0, (t - self._last_beat)
                                   / max(1e-3, self._beat_period)), 4)
                if self._bpm else 0.0,
                "low": round(self._group_env[0], 4),
                "mid": round(self._group_env[1], 4),
                "high": round(self._group_env[2], 4),
                "centroid": round(self._centroid, 4),
                "flat": round(self._flat, 4),
            }

    # -- consumer ---------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            snap = dict(self._snap)
        if not snap.get("ok"):
            return {"ok": 0}
        return snap


_TAP: AudioTap | None = None


def get_tap(enabled: bool = True) -> AudioTap:
    """Process-wide tap, created on first use."""
    global _TAP
    if _TAP is None:
        _TAP = AudioTap(enabled=enabled)
    return _TAP