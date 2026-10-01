"""Replace the visualizer block in tune/tui.py with scratch/viz/{tables,modes}.py.

Kept as a script so the block can be regenerated in one step after editing the
sources, instead of hand-splicing ~700 lines of line-numbered edits.
"""
import pathlib
import sys

tui = pathlib.Path("tune/tui.py")
lines = tui.read_text().splitlines(keepends=True)

def find(pred, start=0):
    for i in range(start, len(lines)):
        if pred(lines[i]):
            return i
    raise SystemExit(f"marker not found: {pred}")

tables = pathlib.Path("scratch/viz/tables.py").read_text()
modes = pathlib.Path("scratch/viz/modes.py").read_text()

# tables: _VIZ_DEFAULT .. end of _VIZ_PAUSE_LABEL (last one in the file)
t0 = find(lambda l: l.startswith("_VIZ_DEFAULT = "))
last_pl = max(i for i, l in enumerate(lines)
              if l.startswith("_VIZ_SPECTRUM_MODES = ")
              or l.startswith("_VIZ_PAUSE_LABEL = {"))
t1 = last_pl
while lines[t1].rstrip() != "}":
    t1 += 1

# modes: from the shared-helpers banner through the end of the LAST
# _VIZ_RENDERERS dict. The original block ended at the first _VIZ_MICRO, which
# left every subsequent duplicated dict in place -- and since a later binding
# wins in Python, the stale ones pointing at deleted renderers took effect.
m0 = find(lambda l: l.startswith("# ── Shared instrument helpers"))
last_r = max(i for i, l in enumerate(lines) if l.startswith("_VIZ_RENDERERS = {"))
m1 = last_r
while lines[m1].rstrip() != "}":
    m1 += 1

# splice back-to-front so earlier indices stay valid
lines[m0:m1 + 1] = [modes]
lines[t0:t1 + 1] = [tables]
tui.write_text("".join(lines))
print(f"tables {t0+1}..{t1+1}   modes {m0+1}..{m1+1}   -> spliced")
