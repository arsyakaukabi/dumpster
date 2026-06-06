#!/usr/bin/env python3
"""Progress bar untuk dumpster: bar carriage-return saat TTY, baris berkala
saat non-TTY (background/log/pipe). Plus formatter murni."""
import math
import sys
import time


def human_count(n):
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def fmt_eta(seconds):
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "?"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def render_bar(done, total, width=20):
    frac = 0.0 if total <= 0 else max(0.0, min(1.0, done / total))
    fill = int(frac * width)
    return "|" + "#" * fill + " " * (width - fill) + f"| {frac * 100:4.1f}%"
