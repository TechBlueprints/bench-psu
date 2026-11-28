# SPDX-License-Identifier: Apache-2.0
"""``kiprim top``: a full-screen live display of the supply, for a screen at the bench.

Big volts and amps, a scrolling chart of both (volts on the left axis, amps on the
right, like the supply's own front screen), output and CV/CC state, the elapsed
output time, power, setpoints, protection limits and trip flags, the Wh / Ah
counters and the daemon's link health.

It is a client of ``bench-psud`` and reads ``GET /api/status`` only: it never
opens the tty and never sends a write. When the daemon cannot be reached, or
the daemon has lost the supply, a red banner says so and the last reading is
drawn in red with its age.

The drawing is done through a ``put(y, x, text, style)`` callback with style
names, so the layout can be rendered without curses (``--once``, the tests)
and with curses on a terminal or a Linux virtual console.
"""

from __future__ import annotations

import json
import locale
import math
import ipaddress
import signal
import socket
import sys
import urllib.parse
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime

# ---- big digits ------------------------------------------------------------
# 4x7 pixel glyphs; one pixel is drawn 2*scale columns wide and scale rows high,
# which is square on a terminal whose cells are twice as tall as they are wide.
GLYPHS = {
    "0": [".##.", "#..#", "#..#", "#..#", "#..#", "#..#", ".##."],
    "1": ["..#.", ".##.", "..#.", "..#.", "..#.", "..#.", ".###"],
    "2": [".##.", "#..#", "...#", "..#.", ".#..", "#...", "####"],
    "3": [".##.", "#..#", "...#", "..#.", "...#", "#..#", ".##."],
    "4": ["...#", "..##", ".#.#", "#..#", "####", "...#", "...#"],
    "5": ["####", "#...", "###.", "...#", "...#", "#..#", ".##."],
    "6": [".##.", "#...", "#...", "###.", "#..#", "#..#", ".##."],
    "7": ["####", "...#", "..#.", "..#.", ".#..", ".#..", ".#.."],
    "8": [".##.", "#..#", "#..#", ".##.", "#..#", "#..#", ".##."],
    "9": [".##.", "#..#", "#..#", ".###", "...#", "...#", ".##."],
    ".": [".", ".", ".", ".", ".", ".", "#"],
    "-": ["....", "....", "....", "####", "....", "....", "...."],
    " ": ["..", "..", "..", "..", "..", "..", ".."],
}
GLYPH_H = 7
BLOCK = "█"


def big_width(text: str, scale: int = 1) -> int:
    """Columns a big rendering of ``text`` takes (one pixel gap between glyphs)."""
    px = sum(len(GLYPHS[c][0]) + 1 for c in text) - 1 if text else 0
    return px * 2 * scale


def big_lines(text: str, scale: int = 1) -> list[str]:
    """``text`` as ``GLYPH_H * scale`` lines of block characters and spaces."""
    rows = []
    for r in range(GLYPH_H):
        line = " ".join(GLYPHS[c][r] for c in text)  # the space is the one-pixel gap
        cells = "".join((BLOCK if p == "#" else " ") * 2 * scale for p in line.replace(" ", "."))
        rows.extend([cells] * scale)
    return rows


def big_value(x, decimals: int = 3) -> str:
    return "--.---" if x is None else f"{x:.{decimals}f}"


# ---- formatting ------------------------------------------------------------
def fmt_hms(seconds) -> str:
    if seconds is None:
        return "--:--:--"
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def fmt_dur(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m" + (f"{s % 60:02d}s" if s % 60 else "")
    return f"{s // 3600}h" + (f"{s % 3600 // 60:02d}m" if s % 3600 // 60 else "")


def parse_window(text: str) -> float:
    """``90``, ``90s``, ``10m``, ``2h`` -> seconds."""
    t = text.strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600}.get(t[-1:], None)
    value = float(t[:-1] if mult else t) * (mult or 1)
    if value < 10:
        raise ValueError("window must be at least 10 s")
    return value


def nice_max(peak: float, floor: float) -> float:
    """Smallest 'nice' axis top above ``peak`` with some headroom."""
    target = max(peak * 1.15, floor)
    k = math.floor(math.log10(target))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        top = m * 10 ** k
        if top >= target - 1e-12:
            return round(top, 6)
    return 10 ** (k + 1)


def axis_label(v: float, top: float) -> str:
    if top >= 10:
        return f"{v:.0f}"
    if top >= 1:
        return f"{v:.1f}"
    return f"{v:.2f}"


def _n(x, unit, decimals=3):
    return f"{'-' if x is None else format(x, f'.{decimals}f')} {unit}"


def shown_url(url: str) -> str:
    """The address to print for people: a loopback URL (the display on the daemon's own
    host) is shown with the host's name instead, since 127.0.0.1 means nothing elsewhere."""
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname or ""
        loop = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return url
    if not loop:
        return url
    name = socket.getfqdn()
    if not name or name.startswith("localhost"):
        return url
    port = f":{u.port}" if u.port else ""
    return f"{u.scheme}://{name}{port}"


# ---- history ---------------------------------------------------------------
class History:
    """Samples kept by the display itself: (time, volts, amps, volts setpoint, current
    limit, mode, output)."""

    def __init__(self, keep_s: float = 6 * 3600):
        self.keep_s = keep_s
        self.samples: deque = deque()

    def add(self, t: float, v, a, sv=None, sa=None, mode=None, out=None) -> None:
        self.samples.append((t, v, a, sv, sa, mode, out))
        while self.samples and self.samples[0][0] < t - self.keep_s:
            self.samples.popleft()

    def columns(self, now: float, window: float, ncols: int, max_gap: float = 3.0) -> dict:
        """Per column over the last ``window`` seconds, newest at the right: mean volts and
        amps (``v``, ``a``) and the newest setpoints, mode and output in the column (``sv``,
        ``sa``, ``mode``, ``out``). A column narrower than the read interval that got no
        sample carries the one before it on, if that is less than ``max_gap`` seconds older;
        otherwise it is ``None`` (a gap in the line)."""
        start = now - window
        width = window / ncols
        sums = [[0.0, 0, 0.0, 0] for _ in range(ncols)]
        last = [None] * ncols
        newest_t = [None] * ncols
        for t, v, a, sv, sa, mode, out in reversed(self.samples):
            if t < start:
                break
            i = min(ncols - 1, int((t - start) / width))
            if last[i] is None:
                last[i] = (sv, sa, mode, out)
                newest_t[i] = t
            if v is not None:
                sums[i][0] += v
                sums[i][1] += 1
            if a is not None:
                sums[i][2] += a
                sums[i][3] += 1
        cols = {"v": [s[0] / s[1] if s[1] else None for s in sums],
                "a": [s[2] / s[3] if s[3] else None for s in sums]}
        for k, name in enumerate(("sv", "sa", "mode", "out")):
            cols[name] = [None if x is None else x[k] for x in last]
        prev_t = None
        for i in range(ncols):
            if newest_t[i] is not None:
                prev_t = newest_t[i]
            elif prev_t is not None and i > 0 and start + (i + 1) * width - prev_t <= max_gap:
                for name in cols:
                    cols[name][i] = cols[name][i - 1]
        return cols


TREND_MAX_S = 600.0  # trends fit at most the last 10 minutes
TREND_MIN_S = 30.0   # and need this much data since the output went on or a setpoint changed


def slope(points) -> float | None:
    """Least-squares slope of (t, y) points, per second."""
    pts = [(t, y) for t, y in points if y is not None]
    if len(pts) < 3:
        return None
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    my = sum(y for _, y in pts) / n
    den = sum((t - mt) ** 2 for t, _ in pts)
    if den == 0:
        return None
    return sum((t - mt) * (y - my) for t, y in pts) / den


def fmt_rate(per_s: float, unit: str) -> str:
    per_min = per_s * 60
    if abs(per_min) >= 1:
        return f"{per_min:+.2f} {unit}/min"
    return f"{per_min * 1000:+.1f} m{unit}/min"


# ---- state -----------------------------------------------------------------
class View:
    """What the display knows: the last status document, when it came, the last error."""

    def __init__(self, url: str, window: float = 600.0, stale_after: float = 3.0,
                 history: History | None = None):
        self.url = url
        self.shown_url = shown_url(url)
        self.window = window
        self.stale_after = stale_after
        self.history = history or History()
        self.status: dict | None = None
        self.last_ok: float | None = None  # wall clock of the last good fetch
        self.error: str | None = None
        self.error_since: float | None = None
        # trends run while the output is on and restart at every setpoint change
        self.trend_start: float | None = None
        self._last_sp = None

    def update(self, status: dict | None, error: str | None, now: float) -> None:
        if status is not None:
            self.status, self.last_ok, self.error, self.error_since = status, now, None, None
            if self.alert(now) is None:
                m = status.get("measured") or {}
                sp = status.get("setpoints") or {}
                out = status.get("output")
                spv = (sp.get("voltage"), sp.get("current"))
                self.history.add(now, m.get("voltage"), m.get("current"), spv[0], spv[1],
                                 status.get("mode"), out)
                if not out:
                    self.trend_start = None
                elif self.trend_start is None or spv != self._last_sp:
                    self.trend_start = now
                self._last_sp = spv
        else:
            if self.error_since is None:
                self.error_since = now
            self.error = error or "no answer"

    def trend(self, now: float):
        """``None`` while the output is off (or the reading is not fresh); else a dict with
        ``span`` (seconds of data used) and ``v`` / ``a`` slopes per second, which are
        ``None`` until ``TREND_MIN_S`` of data has come in since the output went on or a
        setpoint changed."""
        if self.trend_start is None or self.alert(now) is not None:
            return None
        since = max(self.trend_start, now - TREND_MAX_S)
        pts = [s for s in self.history.samples if s[0] >= since and s[6]]
        span = (pts[-1][0] - pts[0][0]) if pts else 0.0
        if span < TREND_MIN_S:
            return {"span": span, "v": None, "a": None}
        return {"span": span, "v": slope((s[0], s[1]) for s in pts),
                "a": slope((s[0], s[2]) for s in pts)}

    def alert(self, now: float):
        """``None`` while the reading is fresh, else ``(label, detail)``."""
        st = self.status
        if st is None:
            if self.error:
                return "NO LINK", f"bench-psud unreachable at {self.url}: {self.error}"
            return "WAITING", f"no answer from bench-psud at {self.url} yet"
        if self.error and now - (self.last_ok or now) > self.stale_after:
            age = now - self.last_ok
            return "NO LINK", (f"bench-psud unreachable for {fmt_dur(age)}: {self.error}; "
                               f"last reading {datetime.fromtimestamp(self.last_ok):%H:%M:%S}")
        link = st.get("link") or {}
        state = str(link.get("state", "?"))
        if not link.get("ok"):
            detail = f"bench-psud has no fresh reading from the supply (link {state})"
            if link.get("last_error"):
                detail += f": {link['last_error']}"
            return ("STALE" if state == "stale" else "NO LINK"), detail
        age = link.get("age_s")
        if age is not None and age > self.stale_after:
            return "STALE", f"last poll of the supply {age:.1f} s ago"
        return None


# ---- drawing ---------------------------------------------------------------
MODE_STYLE = {"cv": "mode_cv", "cc": "mode_cc", "fault": "stale"}


def _row(val, ymax, inner_bot, rows):
    return inner_bot - round(min(max(val, 0.0), ymax) / ymax * (rows - 1))


def draw_chart(put, y0, x0, height, width, history: History, now: float, window: float):
    """Box chart with volts (left axis) and amps (right axis), one column per time bucket,
    newest at the right. Measured values are solid lines, the setpoints dotted ones (only
    while the output is on), a marker on the top border shows a setpoint change, and the
    row under the box shows the mode (CV green, CC amber, output off grey, fault red).
    Takes rows y0 .. y0+height-1 (the last row is the time axis)."""
    lab = 6
    plot_w = width - 2 * lab - 2
    top, bottom = y0, y0 + height - 3
    strip = bottom + 1
    inner_top, inner_bot = top + 1, bottom - 1
    rows = inner_bot - inner_top + 1
    if rows < 2 or plot_w < 10:
        return
    px0 = x0 + lab
    inner_x = px0 + 1
    cols = history.columns(now, window, plot_w)
    on = [bool(o) for o in cols["out"]]
    svs = [sv if o else None for sv, o in zip(cols["sv"], on)]
    sas = [sa if o else None for sa, o in zip(cols["sa"], on)]
    vmax = nice_max(max([v for v in cols["v"] + svs if v is not None] or [0.0]), 1.0)
    amax = nice_max(max([a for a in cols["a"] + sas if a is not None] or [0.0]), 0.1)

    put(top, px0, "┌" + "─" * plot_w + "┐", "border")
    # setpoint changes: a marker on the top border (drawn before the legend, which wins)
    prev = (None, None)
    for i, (sv, sa) in enumerate(zip(svs, sas)):
        if sv is None:
            prev = (None, None)
            continue
        if prev[0] is not None and (sv, sa) != prev:
            put(top, inner_x + i, "▼", "v_set" if sv != prev[0] else "a_set")
        prev = (sv, sa)
    x = px0 + 2
    for text, style in ((f" last {fmt_dur(window)} ", "border"), (" ━ volts (V) ", "v"),
                        (" ━ amps (A) ", "a"), (" ┄ set ", "dim")):
        if x + len(text) < px0 + plot_w:
            put(top, x, text, style)
            x += len(text)
    for r in range(inner_top, inner_bot + 1):
        put(r, px0, "│", "border")
        put(r, px0 + plot_w + 1, "│", "border")
    put(bottom, px0, "└" + "─" * plot_w + "┘", "border")
    used = set()
    for frac in (1.0, 0.0, 0.5, 0.75, 0.25):
        r = inner_bot - round(frac * (rows - 1))
        if r in used:
            continue
        used.add(r)
        put(r, x0, axis_label(vmax * frac, vmax).rjust(lab - 1), "v")
        put(r, px0 + plot_w + 2, axis_label(amax * frac, amax), "a")

    # mode strip
    put(strip, x0, "mode".rjust(lab - 1), "dim")
    for i, (mode, o) in enumerate(zip(cols["mode"], cols["out"])):
        if mode is None and o is None:
            continue
        if not o and mode != "fault":
            put(strip, inner_x + i, "─", "dim")
        else:
            put(strip, inner_x + i, "━", MODE_STYLE.get(mode, "dim"))
    put(strip, px0 + plot_w + 2, "CV", "mode_cv")
    put(strip, px0 + plot_w + 5, "CC", "mode_cc")

    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        c = round(frac * (plot_w - 1))
        label = "now" if frac == 1.0 else f"-{fmt_dur(window * (1 - frac))}"
        cx = px0 + 1 + c - len(label) // 2
        put(strip + 1, max(x0, min(cx, x0 + width - len(label) - 1)), label, "dim")

    # setpoints first (dotted), then the measured lines over them, volts on top
    for vals, ymax, style in ((sas, amax, "a_set"), (svs, vmax, "v_set")):
        prev = None
        for i, val in enumerate(vals):
            if val is None:
                prev = None
                continue
            r = _row(val, ymax, inner_bot, rows)
            if prev is not None and prev != r:
                for rr in range(min(prev, r) + 1, max(prev, r)):
                    put(rr, inner_x + i, "┊", style)
            put(r, inner_x + i, "┄", style)
            prev = r
    for vals, ymax, style in ((cols["a"], amax, "a"), (cols["v"], vmax, "v")):
        prev = None
        for i, val in enumerate(vals):
            if val is None:
                prev = None
                continue
            r = _row(val, ymax, inner_bot, rows)
            c = inner_x + i
            if prev is None or prev == r:
                put(r, c, "─", style)
            else:
                lo, hi = min(prev, r), max(prev, r)
                put(prev, c, "┐" if r > prev else "┘", style)
                for rr in range(lo + 1, hi):
                    put(rr, c, "│", style)
                put(r, c, "└" if r > prev else "┌", style)
            prev = r


def big_scale(w: int, h: int) -> int:
    """Largest big-digit scale that fits two readouts side by side and leaves the
    chart room; 0 means draw the readouts as plain text."""
    for scale in (3, 2, 1):
        need_w = 2 * (big_width("88.888", scale) + 4)
        need_h = GLYPH_H * scale + 16 + 6
        if w >= need_w and h >= need_h:
            return scale
    return 0


def render(put, h: int, w: int, view: View, now: float) -> None:
    st = view.status or {}
    alert = view.alert(now)
    ident = st.get("identity") or {}
    prot = st.get("protection") or {}
    meas = st.get("measured") or {}
    sp = st.get("setpoints") or {}
    energy = st.get("energy") or {}
    link = st.get("link") or {}
    daemon = st.get("daemon") or {}
    fresh = alert is None

    # row 0: header, like nvtokentop's
    name = f"{ident.get('manufacturer', 'bench-psu')} {ident.get('model', '')}".strip()
    put(0, 0, name + " ", "title")
    x = len(name) + 1
    if ident:
        tag = f"[#{ident.get('serial', '?')} fw {ident.get('firmware', '?')}]"
        put(0, x, tag, "ident")
        x += len(tag)
    right = f"kiprim top {datetime.fromtimestamp(now):%H:%M:%S}  q quit  +/- window"
    put(0, max(x + 2, w - len(right) - 1), right, "dim")

    # row 1: chips, like the supply's top band
    chips = []
    out = st.get("output")
    chips.append((" ON " if out else " OFF " if out is False else " ? ", "chip_on" if out else "chip_dim"))
    mode = str(st.get("mode", "?"))
    chips.append((f" {mode.upper()} ", {"cv": "chip_on", "cc": "chip_cc", "fault": "bad"}.get(mode, "chip_dim")))
    chips.append((f" T {fmt_hms(energy.get('output_on_s'))} ", "chip_info"))
    chips.append((f" {_n(meas.get('power'), 'W')} ", "chip_info"))
    for key, label in (("ovp_tripped", "OVP"), ("ocp_tripped", "OCP"), ("otp_tripped", "OTP")):
        chips.append((f" {label} ", "bad" if prot.get(key) else "chip_dim"))
    if alert:
        chips.append((f" {alert[0]} ", "bad"))
    else:
        chips.append((f" LINK {link.get('state', '?')} {link.get('poll_hz') or 0:.1f} Hz ", "chip_on"))
    x = 0
    for text, style in chips:
        put(1, x, text, style)
        x += len(text) + 1

    # row 2: alert banner, a trip, or the daemon's warnings
    tripped = [lab for k, lab in (("ovp_tripped", "OVP"), ("ocp_tripped", "OCP"), ("otp_tripped", "OTP"))
               if prot.get(k)]
    if alert:
        put(2, 0, f" {alert[0]}: {alert[1]} ".ljust(w - 1), "bad")
    elif tripped:
        put(2, 0, f" {' '.join(tripped)} TRIPPED: the supply's protection switched the output off ".ljust(w - 1), "bad")
    elif st.get("warnings"):
        put(2, 0, "warning: " + "; ".join(st["warnings"]), "warn")

    # big readouts
    y = 3
    scale = big_scale(w, h)
    vstyle, astyle = ("v", "a") if fresh else ("stale", "stale")
    vtext, atext = big_value(meas.get("voltage")), big_value(meas.get("current"))
    half = w // 2
    if scale:
        slot = big_width("88.888", scale)
        for col0, text, unit, style in ((0, vtext, "V", vstyle), (half, atext, "A", astyle)):
            pad = max(0, (half - slot - 2) // 2)
            bx = col0 + pad + slot - big_width(text, scale)  # right-aligned: the point stays put
            for i, line in enumerate(big_lines(text, scale)):
                put(y + i, bx, line, style)
            put(y + GLYPH_H * scale - 1, col0 + pad + slot + 1, unit, style)
        trend_y, trend_x = y + GLYPH_H * scale, [max(0, pad), half + max(0, pad)]
        y += GLYPH_H * scale + 1
    else:
        put(y, 0, f"{vtext} V", vstyle)
        put(y, half, f"{atext} A", astyle)
        trend_y, trend_x = y + 1, [0, half]
        y += 2

    # trends, under each readout, while the output is on
    tr = view.trend(now)
    if tr is not None:
        if tr["v"] is None:
            put(trend_y, trend_x[0], f"trend: settling, {fmt_dur(tr['span'])} of {fmt_dur(TREND_MIN_S)}", "dim")
        else:
            for x0_, val, unit, style in ((trend_x[0], tr["v"], "V", "v"), (trend_x[1], tr["a"], "A", "a")):
                if val is None:
                    continue
                arrow = "▲" if val > 0 else "▼" if val < 0 else "━"
                put(trend_y, x0_, f"{arrow} {fmt_rate(val, unit)}", style)
                put(trend_y, x0_ + 2 + len(fmt_rate(val, unit)) + 2, f"over {fmt_dur(tr['span'])}", "dim")

    # bottom block: set / limit panel, energy, link, footer
    bottom_rows = 5
    chart_h = h - y - bottom_rows
    if chart_h >= 7:
        draw_chart(put, y, 0, chart_h, w, view.history, now, view.window)
        y += chart_h
    else:
        y = max(y, h - bottom_rows)

    put(y, 0, " " * (w - 1), "panel")
    put(y, max(0, half // 2 - 2), "Set", "panel")
    put(y, half + max(0, half // 2 - 3), "Limit", "panel")
    y += 1
    put(y, 2, _n(sp.get("voltage"), "V"), "v")
    put(y, 2 + max(14, half // 2), _n(sp.get("current"), "A"), "a")
    put(y, half + 2, "OVP " + _n(prot.get("ovp_limit"), "V"), "v")
    put(y, half + 2 + max(18, half // 2), "OCP " + _n(prot.get("ocp_limit"), "A"), "a")
    y += 1
    ceil = st.get("ceilings") or {}
    since = energy.get("since")
    since_txt = ""
    if since:
        try:
            since_txt = f"  since {datetime.fromisoformat(since).astimezone():%Y-%m-%d %H:%M}"
        except ValueError:
            since_txt = f"  since {since}"
    put(y, 0, f"energy {energy.get('wh', 0):.4f} Wh  {energy.get('ah', 0):.4f} Ah  "
              f"output on {fmt_hms(energy.get('output_on_s'))}{since_txt}" if energy else "energy -", "normal")
    if ceil:
        txt = f"host ceilings {ceil.get('max_voltage', 0):g} V {ceil.get('max_current', 0):g} A"
        put(y, max(0, w - len(txt) - 1), txt, "dim")
    y += 1
    link_txt = (f"link {link.get('state', '-')}  {link.get('poll_hz') or 0:.2f} Hz  "
                f"age {link.get('age_s')} s  reconnects {link.get('reconnects', '-')}")
    if link.get("ok") and link.get("connected_since"):
        try:
            link_txt += f"  up since {datetime.fromisoformat(link['connected_since']).astimezone():%Y-%m-%d %H:%M}"
        except ValueError:
            pass
    elif link.get("last_error"):  # the daemon keeps it after a recovery; show it only while down
        link_txt += f"  last error: {link['last_error']}"
    put(y, 0, link_txt, "normal" if fresh else "stale")
    y += 1
    foot = f"{view.shown_url}  read-only  bench-psud {daemon.get('version', '?')}"
    if view.last_ok:
        foot += f"  last reading {datetime.fromtimestamp(view.last_ok):%H:%M:%S}"
    put(h - 1, 0, foot, "dim")


# ---- text rendering (--once, tests) ----------------------------------------
class Grid:
    def __init__(self, h: int, w: int):
        self.h, self.w = h, w
        self.chars = [[" "] * w for _ in range(h)]
        self.styles = [[None] * w for _ in range(h)]

    def put(self, y, x, text, style="normal"):
        # like curses: clip, and never write the last column (bottom-right cell)
        if not (0 <= y < self.h and 0 <= x < self.w):
            return
        for i, ch in enumerate(text[: max(0, self.w - x - 1)]):
            self.chars[y][x + i] = ch
            self.styles[y][x + i] = style

    def text(self) -> str:
        return "\n".join("".join(row).rstrip() for row in self.chars)


# ---- fetching --------------------------------------------------------------
def fetch_status(url: str, timeout: float):
    """GET /api/status. Returns ``(status, None)`` or ``(None, error text)``. Reads only."""
    req = urllib.request.Request(url.rstrip("/") + "/api/status", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read()), None
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return None, str(exc.reason)
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


# ---- curses ----------------------------------------------------------------
WINDOWS = [60, 300, 600, 1800, 3600, 3 * 3600, 6 * 3600]


def _styles(curses):
    has = curses.has_colors()
    pairs = {
        "title": (curses.COLOR_CYAN, -1, curses.A_BOLD),
        "ident": (curses.COLOR_YELLOW, -1, 0),
        "v": (curses.COLOR_YELLOW, -1, curses.A_BOLD),
        "a": (curses.COLOR_CYAN, -1, curses.A_BOLD),
        "stale": (curses.COLOR_RED, -1, curses.A_BOLD),
        "warn": (curses.COLOR_YELLOW, -1, 0),
        "v_set": (curses.COLOR_YELLOW, -1, 0),
        "a_set": (curses.COLOR_CYAN, -1, 0),
        "mode_cv": (curses.COLOR_GREEN, -1, curses.A_BOLD),
        "mode_cc": (curses.COLOR_YELLOW, -1, 0),
        "bad": (curses.COLOR_WHITE, curses.COLOR_RED, curses.A_BOLD),
        "chip_on": (curses.COLOR_BLACK, curses.COLOR_GREEN, 0),
        "chip_cc": (curses.COLOR_BLACK, curses.COLOR_YELLOW, 0),
        "chip_dim": (curses.COLOR_BLACK, curses.COLOR_WHITE, 0),
        "chip_info": (curses.COLOR_BLACK, curses.COLOR_CYAN, 0),
        "panel": (curses.COLOR_BLACK, curses.COLOR_CYAN, 0),
    }
    out = {"normal": 0, "dim": curses.A_DIM, "border": 0}
    if has:
        curses.use_default_colors()
    for i, (name, (fg, bg, attr)) in enumerate(pairs.items(), start=1):
        if has:
            curses.init_pair(i, fg, bg)
            out[name] = curses.color_pair(i) | attr
        else:
            out[name] = curses.A_REVERSE if bg != -1 else attr
    return out


def run_tui(stdscr, view: View, interval: float, timeout: float):
    import curses
    curses.curs_set(0)
    styles = _styles(curses)
    while True:
        t0 = time.time()
        status, err = fetch_status(view.url, timeout)
        now = time.time()
        view.update(status, err, now)
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        def put(y, x, text, style="normal"):
            if 0 <= y < h and 0 <= x < w:
                try:
                    stdscr.addstr(y, x, text[: max(0, w - x - 1)], styles.get(style, 0))
                except curses.error:
                    pass

        render(put, h, w, view, now)
        stdscr.refresh()
        stdscr.timeout(max(10, int((interval - (time.time() - t0)) * 1000)))
        ch = stdscr.getch()
        if ch in (ord("q"), ord("Q")):
            return 0
        if ch in (ord("+"), ord("=")):
            view.window = next((x for x in WINDOWS if x > view.window), view.window)
        elif ch in (ord("-"), ord("_")):
            view.window = next((x for x in reversed(WINDOWS) if x < view.window), view.window)


def run(url: str, interval: float = 0.5, window: float = 600.0, stale_after: float = 3.0,
        timeout: float = 2.0, once: bool = False, size: tuple[int, int] = (120, 37)) -> int:
    view = View(url, window=window, stale_after=stale_after)
    if once:
        status, err = fetch_status(url, timeout)
        now = time.time()
        view.update(status, err, now)
        w, h = size
        grid = Grid(h, w)
        render(grid.put, h, w, view, now)
        print(grid.text())
        return 0 if view.alert(now) is None else 1
    import curses
    locale.setlocale(locale.LC_ALL, "")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        return curses.wrapper(run_tui, view, interval, timeout)
    except KeyboardInterrupt:
        return 0
