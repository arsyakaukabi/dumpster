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


def human_bytes(n):
    """Byte -> '512B' / '2.0KB' / '5.0MB' / '3.0GB'."""
    n = int(n or 0)
    for unit, size in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n}B"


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


class Progress:
    """Lacak progress per-tabel + overall. TTY -> bar \\r; non-TTY -> baris."""
    def __init__(self, grand_total, done_already=0, out=None, tty=None,
                 min_interval=2.0):
        self.grand = max(0, int(grand_total))
        self.overall = int(done_already)
        self.base = int(done_already)
        self.out = out or sys.stderr
        self.tty = self.out.isatty() if tty is None else tty
        self.min_interval = min_interval
        self.start = time.monotonic()
        self.last = 0.0
        self.cur = None
        self.cur_done = 0
        self.cur_total = 0

    def start_table(self, name, total, done):
        self.cur = name
        self.cur_total = int(total)
        self.cur_done = int(done)
        self._render(force=True)

    def update(self, delta):
        self.cur_done += delta
        self.overall += delta
        self._render()

    def finish_table(self):
        self._render(force=True)
        if self.tty:
            self.out.write("\n")
            self.out.flush()

    def paused(self):
        self.finish_table()

    def close(self):
        self._render(force=True)
        if self.tty:
            self.out.write("\n")
            self.out.flush()

    def _render(self, force=False):
        now = time.monotonic()
        gap = 0.1 if self.tty else self.min_interval
        if not force and now - self.last < gap:
            return
        self.last = now
        elapsed = now - self.start
        session = self.overall - self.base
        rate = session / elapsed if elapsed > 0 else 0
        eta = fmt_eta((self.grand - self.overall) / rate) if rate > 0 else "?"
        line = (f"[{(self.cur or '-'):<12}] "
                f"{human_count(self.cur_done)}/{human_count(self.cur_total)} "
                f"{render_bar(self.cur_done, self.cur_total, 10)}  "
                f"overall {render_bar(self.overall, self.grand, 8)}  "
                f"{human_count(int(rate))}/s ETA {eta}")
        if self.tty:
            self.out.write("\r" + line + "    ")
            self.out.flush()
        else:
            self.out.write(line + "\n")
            self.out.flush()
