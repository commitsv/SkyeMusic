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
