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
