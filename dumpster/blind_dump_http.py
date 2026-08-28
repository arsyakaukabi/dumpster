#!/usr/bin/env python3
"""
DUMPSTER — hit endpoint /tarik & blind dump.

Bisa jalan DENGAN atau TANPA layer security:
  - tanpa  : koneksi langsung, header minimal (default).
  - dengan : pakai modul `security.py` (proxy + UA rotation + jitter) lewat
             flag --secure (atau otomatis bila --proxy/--jitter diberikan).

Mulai dari nol: tidak tahu ada database/tabel/kolom apa pun. Semua ditemukan
lewat query `information_schema` ke endpoint, lalu tiap tabel di-SELECT dan
dirakit jadi INSERT. Karena endpoint sudah meng-convert tipe ke JSON, literal
SQL direkonstruksi memakai DATA_TYPE kolom hasil discovery.

Tujuan tulis: MariaDB destination (DEST_DB_* di .env). Konfigurasi endpoint
via .env: TARIK_ENDPOINT/KUNCI/VERIFY.

Contoh:
    python3 blind_dump_http.py --list                      # tanpa security
    python3 blind_dump_http.py --db seed_random_db          # -> MariaDB tujuan
    python3 blind_dump_http.py --secure --db seed_random_db # pakai layer security
    python3 blind_dump_http.py --proxy socks5h://127.0.0.1:9050 --jitter 0.3,1.5
    python3 blind_dump_http.py --secure --anon-selftest     # intip konfig security
"""

import argparse
import dataclasses
import datetime
import hashlib
import http.client
import json
import os
import re
import signal
import ssl
import sys
import threading
import time
import urllib.request
import urllib.error


def register_as_library(name="blind_dump_http", module=None):
    """Daftarkan modul ini di `sys.modules` dengan nama LIBRARY-nya.

    File ini adalah entry point sekaligus library. Dijalankan sebagai skrip
    namanya `__main__`; lalu `parallel.py` melakukan `import blind_dump_http`
    — file yang SAMA, nama berbeda — dan Python memuatnya DUA KALI. Kelas dari
    dua pemuatan itu BEDA OBJEK, jadi `except D.QueryTimeout` di lane fetch tak
    pernah cocok dengan QueryTimeout yang dilempar `Tarik` milik `__main__`.

    Efeknya seluruh jalur "kecilkan batch lalu ulangi" mati diam-diam di mode
    paralel: tiap timeout (soket maupun HTTP 504) lolos ke handler umum
    worker_loop dan MENGGUGURKAN tabelnya. Di run `katam` nyata: 20 worker
    menunda `t2_katam` pada 504 PERTAMA, tepat setelah mencatat "batch akan
    dikecilkan".

    setdefault, bukan penugasan: kalau modul ini memang di-import normal
    (tes, `python -m`), yang asli tak boleh diganggu."""
    mod = module if module is not None else sys.modules[__name__]
    sys.modules.setdefault(name, mod)
    return sys.modules[name]


register_as_library("blind_dump_http")


# ---------------------------------------------------------------------------
# Logging deskriptif: tiap baris bercap waktu + level + indent. Semua ke stderr
# (stdout dipakai --list). _STAGE menyimpan "posisi sedang apa" untuk konteks
# error bila ada kegagalan.
# ---------------------------------------------------------------------------
_T0 = time.monotonic()
_STAGE = {"desc": "inisialisasi"}


def log(msg, level="*", indent=0):
    if LIVE is not None:
        LIVE.clear_line()          # bersihkan baris heartbeat dulu biar rapi
    el = time.monotonic() - _T0
    sys.stderr.write(f"[{el:6.1f}s][{level}] {'  ' * indent}{msg}\n")
    sys.stderr.flush()


def stage(desc, indent=0):
    """Tandai posisi kerja saat ini (untuk konteks error) lalu umumkan."""
    _STAGE["desc"] = desc
    log(desc + " ...", "*", indent)


def sql_brief(sql, n=64):
    s = " ".join(str(sql).split())
    return s[:n] + ("…" if len(s) > n else "")


# ---------------------------------------------------------------------------
# ReqLog — transcript SEMUA request/response ke file (JSONL, realtime, flush
# tiap baris). Menyimpan juga exchange TERAKHIR untuk ditampilkan saat gagal.
# Tidak menafsirkan apa pun — hanya merekam fakta mentah.
# ---------------------------------------------------------------------------
class ReqLog:
    def __init__(self, path=None, max_resp=100_000):
        self.path = path
        self.max_resp = max_resp           # 0 = tanpa batas
        self.n = 0
        self.last = None
        self._lock = threading.Lock()
        self._fh = open(path, "a", encoding="utf-8") if path else None

    def _trunc(self, s):
        if s is None or not self.max_resp or len(s) <= self.max_resp:
            return s
        return s[:self.max_resp] + f"…<+{len(s) - self.max_resp} char dipotong>"

    def record(self, method, url, payload, status=None, latency=None,
               response=None, error=None, phase=None):
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "replace")
        # Ukuran ASLI, diukur SEBELUM _trunc(): dipasangkan dengan latency_s,
        # transcript JSONL jadi bisa langsung dipakai menghitung throughput
        # (byte/detik) per request tanpa instrumentasi tambahan.
        resp_bytes = (len(response.encode("utf-8"))
                      if response is not None else None)
        with self._lock:
            self.n += 1
            rec = {
                "ts": datetime.datetime.now().isoformat(timespec="milliseconds"),
                "n": self.n, "method": method, "url": url, "status": status,
                "latency_s": round(latency, 3) if latency is not None else None,
                "phase": phase, "payload": payload,
                "resp_bytes": resp_bytes,
                "response": self._trunc(response), "error": error,
            }
            self.last = rec
            if self._fh:
                self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                self._fh.flush()

    def close(self):
        if self._fh:
            try:
                self._fh.close()
            except Exception:
                pass


REQLOG = ReqLog()   # diganti di main() bila transcript aktif


def dump_last_exchange():
    """Cetak exchange endpoint TERAKHIR apa adanya: payload, response,
    metadata (status/latency/fase). Tanpa tafsiran."""
    rec = REQLOG.last
    if not rec:
        log("(belum ada request ke endpoint)", "ERR")
        return
    stat = rec["status"] if rec["status"] is not None else "(TAK ADA RESPONS)"
    log(f"--- exchange endpoint terakhir (#{rec['n']}) ---", "ERR")
    log(f"url     : {rec['url']}", "ERR")
    log(f"status  : {stat} | latency: {rec['latency_s']}s | fase: {rec['phase']}",
        "ERR")
    log(f"payload : {rec['payload']}", "ERR")
    if rec["error"]:
        log(f"error   : {rec['error']}", "ERR")
    resp = rec["response"]
    if resp is None:
        log("response: (tidak ada — request gagal sebelum dapat jawaban)", "ERR")
    else:
        shown = resp if len(resp) <= 600 else (
            resp[:600] + f"…<+{len(resp) - 600} char; lengkap di transcript>")
        log(f"response: {shown}", "ERR")


# ---------------------------------------------------------------------------
# Live monitor — heartbeat 1 baris yang menunjukkan: sedang di SISI KITA (LOKAL)
# atau MENUNGGU ENDPOINT (NET), berapa lama, dan total request. Daemon thread.
# Selalu menghitung request (walau tampilan --live off) untuk ringkasan akhir.
# ---------------------------------------------------------------------------

def _fmt_mmss_live(seconds):
    """Format seconds as '2m14s' (or '45s' if < 60). Used by Live."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m{s % 60:02d}s"


class Live:
    def __init__(self, enabled=False):
        self.enabled = enabled
        self.phase = "LOKAL"
        self.op = "inisialisasi"
        self.req_count = 0
        self.net_total = 0.0
        self.local_total = 0.0
        self._t0 = time.monotonic()
        self._op_start = self._t0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._last_len = 0

        # --- parallel mode state ---
        self.parallel = False
        self.tty = sys.stderr.isatty()
        self.workers = {}          # wid -> dict(phase, op, op_start, req, has_task_label)
        self.ident_map = {}        # thread ident -> wid
        self.grand_total = 0
        self.rows_done = 0
        # Byte SUMBER (posisi) dan byte KAWAT (kecepatan) dihitung terpisah.
        self.grand_bytes = 0
        self.bytes_done = 0
        self.wire_bytes = 0
        # Sudah ada di tujuan dari run SEBELUMNYA. Masuk hitungan posisi,
        # tidak masuk hitungan kecepatan.
        self.rows_base = 0
        self.bytes_base = 0
        self.retries = 0
        self.deferred = 0
        self.title = ""
        self._nworkers = 0
        self._last_block = 0      # lines painted in last parallel repaint
        self._last_plain_ts = 0.0 # timestamp of last non-TTY plain line

    def enable_parallel(self, title, nworkers):
        """Switch to parallel dashboard mode. Aman dipanggil SETELAH start():
        render loop mengecek self.parallel tiap tick."""
        with self._lock:
            # bersihkan sisa heartbeat 1-baris (mode sekuensial) bila ada,
            # supaya dashboard mengambil alih layar dengan bersih.
            if self._last_len:
                sys.stderr.write("\r" + " " * self._last_len + "\r")
                sys.stderr.flush()
                self._last_len = 0
            self.parallel = True
            self.title = title
            self._nworkers = nworkers

    def register_worker(self, wid):
        """Bind calling thread's ident to wid; create worker slot. Call from worker thread."""
        ident = threading.get_ident()
        with self._lock:
            self.ident_map[ident] = wid
            self.workers[wid] = {
                "phase": "IDLE",
                "op": "-",
                "op_start": time.monotonic(),
                "req": 0,
                "has_task_label": False,
            }

    def set_task(self, wid, label):
        """Set a nice task label for a worker before it starts fetching."""
        with self._lock:
            w = self.workers.get(wid)
            if w is None:
                return
            w["op"] = label
            w["op_start"] = time.monotonic()
            w["has_task_label"] = True

    def set_idle(self, wid):
        """Mark worker as idle (between tasks)."""
        with self._lock:
            w = self.workers.get(wid)
            if w is None:
                return
            w["phase"] = "IDLE"
            w["op"] = "-"
            w["op_start"] = time.monotonic()
            w["has_task_label"] = False

    def add_rows(self, n):
        """Accumulate rows written (used as on_rows in parallel mode)."""
        with self._lock:
            self.rows_done += n

    def set_total(self, grand):
        """Set grand total rows (call before run_parallel)."""
        with self._lock:
            self.grand_total = grand

    def set_total_bytes(self, grand):
        """Penyebut progres: total byte sumber (SUM(DATA_LENGTH))."""
        with self._lock:
            self.grand_bytes = grand

    def seed_done(self, rows, src_bytes):
        """Pekerjaan yang sudah ada di tujuan sebelum sesi ini dimulai."""
        with self._lock:
            self.rows_base = int(rows or 0)
            self.bytes_base = int(src_bytes or 0)

    def add_bytes(self, src, wire):
        """Akumulasi byte sumber (posisi) dan byte kawat (kecepatan)."""
        with self._lock:
            self.bytes_done += int(src or 0)
            self.wire_bytes += int(wire or 0)

    def note_retry(self):
        """Record a transient retry."""
        with self._lock:
            self.retries += 1

    def note_deferred(self):
        """Record a deferred table."""
        with self._lock:
            self.deferred += 1

    def start(self):
        if self.enabled and self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.5)
        self.flush()
        self.clear_line()

    def _accumulate(self, now):
        dt = now - self._op_start
        if self.phase == "NET":
            self.net_total += dt
        else:
            self.local_total += dt
        self._op_start = now

    def _set(self, phase, op):
        with self._lock:
            self._accumulate(time.monotonic())
            self.phase = phase
            self.op = op

    def flush(self):
        with self._lock:
            self._accumulate(time.monotonic())

    def begin_net(self, op):
        with self._lock:
            self.req_count += 1
        self._set("NET", op)
        # Parallel: update the calling worker's state
        if self.parallel:
            ident = threading.get_ident()
            with self._lock:
                wid = self.ident_map.get(ident)
                if wid is not None:
                    w = self.workers.get(wid)
                    if w is not None:
                        w["phase"] = "NET"
                        w["op_start"] = time.monotonic()
                        w["req"] += 1
                        # Only overwrite op if no set_task label is active
                        if not w["has_task_label"]:
                            w["op"] = op

    def end_net(self):
        self._set("LOKAL", "memproses hasil")
        # Parallel: flip worker to LOCAL
        if self.parallel:
            ident = threading.get_ident()
            with self._lock:
                wid = self.ident_map.get(ident)
                if wid is not None:
                    w = self.workers.get(wid)
                    if w is not None:
                        w["phase"] = "LOCAL"
                        w["op_start"] = time.monotonic()

    def set_local(self, op):
        self._set("LOKAL", op)
        # Parallel: update worker phase based on op content
        if self.parallel:
            ident = threading.get_ident()
            with self._lock:
                wid = self.ident_map.get(ident)
                if wid is not None:
                    w = self.workers.get(wid)
                    if w is not None:
                        w["phase"] = "RETRY" if op.startswith("backoff") else "LOCAL"
                        w["op"] = op
                        w["op_start"] = time.monotonic()
                        w["has_task_label"] = False

    def _snapshot_locked(self, now):
        """Build state dict for render_dashboard \u2014 CALLER must hold self._lock."""
        import progress as _prog
        elapsed = now - self._t0
        rows_done = self.rows_done
        grand_total = self.grand_total
        rate = rows_done / elapsed if elapsed > 0 else 0.0
        remaining = grand_total - rows_done
        eta = _prog.fmt_eta(remaining / rate) if rate > 0 else "?"
        in_flight = sum(1 for w in self.workers.values() if w["phase"] == "NET")
        workers_list = [
            {
                "wid": wid,
                "phase": w["phase"],
                "op": w["op"],
                "op_elapsed": now - w["op_start"],
                "req": w["req"],
            }
            for wid, w in self.workers.items()
        ]
        return {
            "title": self.title,
            "nworkers": self._nworkers,
            "elapsed": elapsed,
            "rows_done": rows_done,
            "grand_total": grand_total,
            "bytes_done": self.bytes_done,
            "grand_bytes": self.grand_bytes,
            "wire_bytes": self.wire_bytes,
            "rows_base": self.rows_base,
            "bytes_base": self.bytes_base,
            "rate": rate,
            "eta": eta,
            "in_flight": in_flight,
            "retries": self.retries,
            "deferred": self.deferred,
            "workers": workers_list,
        }

    def _snapshot(self):
        """Build state dict for render_dashboard (acquires lock internally)."""
        now = time.monotonic()
        with self._lock:
            return self._snapshot_locked(now)

    def _paint_parallel(self):
        """Repaint the multi-line dashboard block on TTY \u2014 fully atomic under lock."""
        import parallel as _par
        now = time.monotonic()
        with self._lock:
            # sapu sisa heartbeat 1-baris bila transisi dari mode sekuensial
            if self._last_len:
                sys.stderr.write("\r" + " " * self._last_len + "\r")
                self._last_len = 0
            state = self._snapshot_locked(now)
            lines = _par.render_dashboard(state)
            block = "\n".join(lines) + "\n"
            if self._last_block > 0:
                sys.stderr.write(f"\x1b[{self._last_block}A\x1b[J")
            sys.stderr.write(block)
            sys.stderr.flush()
            self._last_block = len(lines)

    def _paint_plain_parallel(self):
        """Emit a single plain-text progress line for non-TTY parallel mode."""
        import progress as _prog
        now = time.monotonic()
        with self._lock:
            elapsed = now - self._t0
            rows_done = self.rows_done
            grand_total = self.grand_total
            rate = rows_done / elapsed if elapsed > 0 else 0.0
            in_flight = sum(1 for w in self.workers.values() if w["phase"] == "NET")
            retries = self.retries
        pct = 0 if grand_total <= 0 else int(rows_done / grand_total * 100)
        rate_h = _prog.human_count(int(rate))
        rows_h = _prog.human_count(rows_done)
        total_h = _prog.human_count(grand_total)
        mmss = _fmt_mmss_live(elapsed)
        remaining = grand_total - rows_done
        eta = _prog.fmt_eta(remaining / rate) if rate > 0 else "?"
        sys.stderr.write(
            f"[live {mmss}] {_prog.human_bytes(self.bytes_base + self.bytes_done)}/"
            f"{_prog.human_bytes(self.grand_bytes)}"
            f" | rows {rows_h}/{total_h} {pct}%"
            f" | {rate_h} rows/s ETA {eta}"
            f" | in-flight {in_flight} retries {retries}\n"
        )
        sys.stderr.flush()

    def _render(self):
        with self._lock:
            el = time.monotonic() - self._t0
            opdt = time.monotonic() - self._op_start
            tag = ("\u23f3 MENUNGGU ENDPOINT" if self.phase == "NET"
                   else "\u2699 SISI KITA")
            return (f"[live {el:5.0f}s] {tag} {opdt:4.1f}s | {self.op} "
                    f"| req#{self.req_count} "
                    f"net~{self.net_total:.0f}s lokal~{self.local_total:.0f}s")

    def _run(self):
        # Cek mode TIAP iterasi: start() bisa dipanggil saat masih sekuensial,
        # lalu enable_parallel() membalik ke dashboard di tengah jalan.
        while not self._stop.wait(0.5 if self.parallel else 1.0):
            if self.parallel:
                if not self.enabled:
                    continue
                if self.tty:
                    self._paint_parallel()
                else:
                    now = time.monotonic()
                    if now - self._last_plain_ts >= 5.0:
                        self._paint_plain_parallel()
                        self._last_plain_ts = now
            else:
                # Sequential single-line path (unchanged)
                self._paint(self._render())

    def _paint(self, line):
        if not self.enabled:
            return
        with self._lock:
            pad = max(0, self._last_len - len(line))
            sys.stderr.write("\r" + line + " " * pad)
            sys.stderr.flush()
            self._last_len = len(line)

    def clear_line(self):
        if not self.enabled:
            return
        if self.parallel:
            with self._lock:
                if self._last_block > 0:
                    sys.stderr.write(f"\x1b[{self._last_block}A\x1b[J")
                    sys.stderr.flush()
                    self._last_block = 0
        else:
            with self._lock:
                if self._last_len:
                    sys.stderr.write("\r" + " " * self._last_len + "\r")
                    sys.stderr.flush()
                    self._last_len = 0


LIVE = Live(enabled=False)   # diganti di main() sesuai flag --live


def load_dotenv():
    """Loader .env minimal (stdlib). Cari di cwd, dir script, lalu parent-nya."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(os.getcwd(), ".env"),
                 os.path.join(here, ".env"),
                 os.path.join(os.path.dirname(here), ".env")):
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        return path
    return None


def load_security_module():
    """Import modul security.py dari folder script (opsional)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import security
    return security


def load_progress_module():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import progress
    return progress


SYSTEM_SCHEMAS = {
    "information_schema", "performance_schema", "mysql", "sys",
}

BOOKKEEPING_PREFIX = "_dumpster"


def is_bookkeeping(table_name):
    """Tabel state milik dumpster sendiri (checkpoint) — jangan di-discover/dump."""
    return str(table_name).startswith(BOOKKEEPING_PREFIX)


def validate_workers(nworkers, has_remote):
    """Tegakkan aturan paralel: >1 worker WAJIB transport remote (Tor/proxy).
    Warn bila >8. SystemExit bila melanggar."""
    if nworkers <= 1:
        return None
    if not has_remote:
        log("--workers > 1 diblokir tanpa transport remote (Tor/proxy). "
            "Paralel = banyak request anonim; tanpa Tor/proxy itu burst dari "
            "satu IP. Pakai --tor/--proxy, atau --workers 1.", "ERR")
        sys.exit(2)
    if nworkers > 8:
        log(f"--workers {nworkers}: beban Tor + DB sumber + jejak {nworkers} "
            f"exit IP. Pastikan max_connections sumber cukup.", "!")
    return None


# klasifikasi DATA_TYPE (dari information_schema.columns.DATA_TYPE)
NUMERIC_TYPES = {
    "int", "bigint", "smallint", "tinyint", "mediumint",
    "decimal", "float", "double", "year", "bool", "boolean",
}
BINARY_TYPES = {
    "binary", "varbinary", "blob", "tinyblob", "mediumblob",
    "longblob", "bit", "geometry", "point", "linestring", "polygon",
}
DATETIME_TYPES = {"datetime", "timestamp"}


# ---------------------------------------------------------------------------
# Pause: Ctrl-C graceful. Handler set flag; loop dump berhenti di sela batch.
# Ctrl-C kedua -> KeyboardInterrupt (abort). autocommit: baris yang sudah
# commit tetap; resume aman karena offset diturunkan dari COUNT(*) dest.
# ---------------------------------------------------------------------------
_STOP = {"flag": False}


class Paused(Exception):
    pass


def install_pause_handler():
    def handler(signum, frame):
        if _STOP["flag"]:
            raise KeyboardInterrupt
        _STOP["flag"] = True
        sys.stderr.write("\n[pause] menyelesaikan batch berjalan lalu "
                         "berhenti... (Ctrl-C lagi = abort)\n")
    signal.signal(signal.SIGINT, handler)


# ---------------------------------------------------------------------------
# Klien endpoint — transport. Memakai SecurityLayer bila diberikan, kalau None
# jalan polos (opener langsung + header minimal).
# ---------------------------------------------------------------------------
def plain_opener(verify=True):
    if not verify:
        sys.stderr.write("[WARN] verifikasi TLS dimatikan (verify=False) — "
                         "rentan MITM.\n")
    ctx = (ssl.create_default_context() if verify
           else ssl._create_unverified_context())
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))


def rows_for_target_bytes(avg_row_len, target_bytes, ceiling, floor=100):
    """Berapa baris kira-kira mengisi `target_bytes`, dari AVG_ROW_LENGTH.

    `--batch` menghitung BARIS, tapi yang menyebabkan timeout adalah BYTE: satu
    angka baris yang sama menghasilkan payload 100x berbeda antara tabel sempit
    dan tabel lebar. AVG_ROW_LENGTH tersedia BUTA lewat information_schema, jadi
    bisa dipakai sebagai tebakan awal per tabel. 0/None (tabel kosong / engine
    tak melapor) -> pakai ceiling, biarkan koreksi byte nyata yang bekerja."""
    ceiling = max(1, int(ceiling))
    floor = max(1, min(int(floor), ceiling))
    if not avg_row_len or avg_row_len <= 0:
        return ceiling
    n = int(target_bytes // int(avg_row_len))
    return max(floor, min(ceiling, n))


class BatchController:
    """Ukuran batch adaptif (AIMD: additive increase, multiplicative decrease).

    Turun CEPAT saat timeout (bagi dua), naik PELAN saat lancar. Bentuknya sama
    dengan congestion control karena masalahnya sama: kapasitas jalur (Tor +
    server asing yang tak bisa kita suruh mengompresi) tidak diketahui, jadi
    diraba sambil jalan. `initial` sekaligus batas ATAS — kita tak pernah minta
    lebih besar dari yang dikonfigurasi operator."""

    # Lantai KERAS controller sengaja lebih rendah daripada lantai tebakan awal
    # di rows_for_target_bytes (100). Tabel lebar mendarat tepat di lantai
    # tebakan itu; kalau keduanya sama, at_floor() langsung True dan timeout
    # PERTAMA menggugurkan tabelnya tanpa pernah mengecilkan apa pun.
    def __init__(self, initial, minimum=25, grow_after=3, factor=1.25,
                 target_bytes=None, start=None):
        self.max_batch = max(1, int(initial))
        self.minimum = max(1, min(int(minimum), self.max_batch))
        self.grow_after = max(1, int(grow_after))
        self.factor = factor
        self.target_bytes = int(target_bytes) if target_bytes else None
        self._n = self.max_batch if start is None else max(
            self.minimum, min(self.max_batch, int(start)))
        self._streak = 0
        # Batas atas lunak setelah timeout — mencegah ukuran melompat balik ke
        # nilai yang baru saja gagal (osilasi). Analog 'ssthresh' TCP.
        self._ceiling = self.max_batch

    def current(self):
        return self._n

    def at_floor(self):
        return self._n <= self.minimum

    def on_timeout(self):
        self._streak = 0
        self._n = max(self.minimum, self._n // 2)
        self._ceiling = self._n
        return self._n

    def on_success(self, nrows=None, nbytes=None):
        # Jalur byte: ukuran nyata respons mengalahkan tebakan apa pun.
        # AVG_ROW_LENGTH itu byte on-disk; JSON dengan nama kolom berulang
        # biasanya lebih besar, jadi hanya pengukuran yang bisa dipercaya.
        if self.target_bytes and nrows and nbytes and nrows > 0:
            per_row = nbytes / float(nrows)
            if per_row > 0:
                ideal = int(self.target_bytes // per_row)
                self._n = max(self.minimum,
                              min(self.max_batch, self._ceiling, ideal))
                return self._n
        # Jalur lama: tumbuh pelan setelah sukses beruntun.
        self._streak += 1
        if self._streak >= self.grow_after and self._n < self.max_batch:
            self._streak = 0
            self._n = min(self.max_batch, int(self._n * self.factor))
        return self._n


class QueryTimeout(Exception):
    """Endpoint tak menjawab dalam batas waktu.

    Hampir selalu berarti RESPONSE TERLALU BESAR untuk timeout yang berlaku,
    bukan circuit rusak. Mengulang SQL yang sama = timeout lagi; pemanggil
    harus MENGECILKAN batch (lihat BatchController)."""


# Status yang dilaporkan PROXY di depan target, bukan aplikasinya. Semuanya
# transient: 504 = upstream kehabisan waktu (identik dengan timeout soket kita
# sendiri, cuma pelapornya beda), 502/503/429 = sibuk/overload. Sebelumnya
# semua HTTP >= 400 dianggap "jawaban server sungguhan = bug" dan mematikan
# SELURUH run — satu 504 membunuh 20 worker setelah 8 menit kerja.
_HTTP_TIMEOUT = {504}
_HTTP_BUSY = {502, 503, 429}


def http_failure_kind(status):
    """-> "timeout" (kecilkan batch) | "retry" (backoff) | None (fatal/OK)."""
    status = int(status or 0)
    if status in _HTTP_TIMEOUT:
        return "timeout"
    if status in _HTTP_BUSY:
        return "retry"
    return None


def classify_failure(exc):
    """Klasifikasi kegagalan transport -> 'timeout' | 'connection' | 'other'.

    Pembedaan ini yang menentukan reaksi: timeout -> kecilkan batch (identitas
    TETAP), connection -> socket baru (circuit TETAP), other -> rotasi
    identitas. Sebelumnya semuanya diperlakukan sebagai 'circuit rusak'.
    """
    cur = exc
    for _ in range(5):                     # batasi penelusuran .reason
        if cur is None:
            break
        name = type(cur).__name__.lower()
        msg = str(cur).lower()
        # timeout diperiksa DULU: 'ConnectTimeout' mengandung dua-duanya.
        if (isinstance(cur, TimeoutError) or "timeout" in name
                or "timed out" in msg):
            return "timeout"
        if (isinstance(cur, (ConnectionError, ssl.SSLError,
                             http.client.RemoteDisconnected))
                or "connection" in name or "disconnect" in name
                or "ssl" in name):
            return "connection"
        cur = getattr(cur, "reason", None) if isinstance(
            cur, urllib.error.URLError) else None
        if isinstance(cur, str):           # URLError.reason kadang string
            cur = None
    return "other"


class Tarik:
    def __init__(self, endpoint, kunci="direct", verify=True, timeout=60,
                 security=None, retries=2, retry_wait=3.0, rotate_on_retry=True):
        self.url = endpoint
        self.kunci = kunci
        self.timeout = timeout
        self.security = security
        self.retries = max(0, int(retries))     # jumlah percobaan ULANG
        self.retry_wait = float(retry_wait)      # backoff dasar (×nomor percobaan)
        self.rotate_on_retry = rotate_on_retry
        # Ukuran respons terakhir — dipakai BatchController untuk menyetel batch
        # dari byte NYATA. Per-instance (tiap worker punya Tarik sendiri), jadi
        # tak ada perebutan antar-thread seperti kalau membaca REQLOG global.
        self.last_resp_bytes = None
        # Mode secure: SecurityLayer.fetch() mengelola sesinya sendiri (rotasi
        # identitas, cookie jar bersih, OPSEC lint, jitter). Mode polos: opener.
        if not security:
            self.opener = plain_opener(verify)

    def _send(self, payload, headers):
        """Satu kali kirim. Return (status, text) bila DAPAT respons (termasuk
        4xx/5xx). Melempar exception bila tak ada respons (timeout/koneksi)."""
        if self.security:
            return self.security.fetch(
                "POST", self.url, data=payload, headers=headers,
                timeout=self.timeout)
        req = urllib.request.Request(
            self.url, data=payload, headers=headers, method="POST")
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return (getattr(resp, "status", 200),
                        resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def query(self, sql):
        """Kirim SQL, kembalikan hasil JSON. Retry HANYA untuk kegagalan
        transient (tak ada respons: timeout/koneksi) — dgn backoff + ganti
        circuit. HTTP 4xx/5xx = jawaban nyata server, TIDAK di-retry."""
        payload = json.dumps({"kunci": self.kunci, "sql": sql}).encode("utf-8")
        headers = {"Content-Type": "application/json"}

        attempt = 0
        while True:
            attempt += 1
            LIVE.begin_net(sql_brief(sql))
            t0 = time.monotonic()
            try:
                status, text = self._send(payload, headers)
            except Exception as e:  # noqa: BLE001 — tak ada respons
                lat = time.monotonic() - t0
                kind = classify_failure(e)
                REQLOG.record("POST", self.url, payload, status=None,
                              latency=lat, response=None,
                              error=f"[{kind}] {type(e).__name__}: {e}",
                              phase="NET")

                if kind == "timeout":
                    # Circuit-nya baik; payload-nya yang kebesaran. Mengulang
                    # SQL yang sama hanya membakar timeout berikutnya — serahkan
                    # ke pemanggil supaya batch dikecilkan.
                    LIVE.note_retry()
                    log(f"timeout setelah {lat:.0f}s — batch akan dikecilkan "
                        f"(identitas dipertahankan)", "!")
                    raise QueryTimeout(
                        f"timeout {lat:.0f}s pada SQL: {sql_brief(sql)}") from e

                if attempt > self.retries:
                    raise
                wait = self.retry_wait * attempt
                log(f"request gagal (percobaan {attempt}/{self.retries + 1}) "
                    f"[{kind}]: {type(e).__name__}: {e}", "!")
                if self.security:
                    try:
                        if kind == "connection":
                            # socket mati -> cukup socket baru; circuit sehat
                            # tak perlu dibuang.
                            self.security.reset_connection()
                            log("koneksi dibangun ulang (circuit tetap)", "*")
                        elif self.rotate_on_retry:
                            self.security.new_identity()
                            log("ganti circuit/identitas untuk percobaan ulang",
                                "*")
                    except Exception:  # noqa: BLE001
                        pass
                LIVE.note_retry()
                LIVE.set_local(f"backoff {wait:.0f}s sebelum retry")
                log(f"tunggu {wait:.0f}s lalu coba lagi...", "*")
                time.sleep(wait)
                continue

            lat = time.monotonic() - t0
            LIVE.end_net()
            self.last_resp_bytes = len(text.encode("utf-8"))
            REQLOG.record("POST", self.url, payload, status=status,
                          latency=lat, response=text, error=None, phase="LOKAL")
            if status >= 400:
                gw = http_failure_kind(status)
                if gw == "timeout":
                    # Sama persis dengan timeout soket: upstream kehabisan
                    # waktu, payload-nya yang kebesaran. Serahkan ke pemanggil
                    # supaya batch dikecilkan; identitas & circuit DIPERTAHANKAN.
                    LIVE.note_retry()
                    log(f"HTTP {status} dari gateway setelah {lat:.0f}s — "
                        f"batch akan dikecilkan (identitas dipertahankan)", "!")
                    raise QueryTimeout(
                        f"HTTP {status} pada SQL: {sql_brief(sql)}")
                if gw == "retry" and attempt <= self.retries:
                    wait = self.retry_wait * attempt
                    log(f"HTTP {status} (gateway sibuk) — percobaan "
                        f"{attempt}/{self.retries + 1}", "!")
                    if self.security and self.rotate_on_retry:
                        try:
                            self.security.new_identity()
                        except Exception:  # noqa: BLE001
                            pass
                    LIVE.note_retry()
                    LIVE.set_local(f"backoff {wait:.0f}s sebelum retry")
                    time.sleep(wait)
                    continue
                try:
                    detail = json.loads(text).get("detail", text)
                except Exception:
                    detail = text
                detail = str(detail)
                if len(detail) > 800:
                    detail = detail[:800] + f"… (+{len(detail) - 800} char dipotong)"
                raise RuntimeError(f"endpoint error [HTTP {status}] pada SQL:\n"
                                   f"  {sql}\n  -> {detail}")
            return json.loads(text)


# ---------------------------------------------------------------------------
# Util SQL
# ---------------------------------------------------------------------------
def sql_lit(s):
    """Literal string untuk dipakai di dalam WHERE discovery."""
    return "'" + str(s).replace("\\", "\\\\").replace("'", "''") + "'"


def quote_val(s):
    """Quote+escape nilai string jadi literal SQL untuk INSERT."""
    s = (str(s).replace("\\", "\\\\")
               .replace("'", "\\'")
               .replace("\n", "\\n")
               .replace("\r", "\\r")
               .replace("\x00", "\\0")
               .replace("\x1a", "\\Z"))
    return "'" + s + "'"


def fmt_value(val, data_type):
    """Rekonstruksi literal SQL dari nilai JSON + tipe kolom."""
    if val is None:
        return "NULL"

    dt = (data_type or "").lower()

    if dt in BINARY_TYPES:
        s = str(val)
        # endpoint mengirim "0x" + hex; "0x" kosong tak valid
        return s if s not in ("0x", "") else "''"

    if dt in NUMERIC_TYPES:
        if isinstance(val, bool):
            return "1" if val else "0"
        return str(val)

    if dt in DATETIME_TYPES:
        # datetime di-ISO-kan jadi "YYYY-MM-DDTHH:MM:SS" -> ganti T jadi spasi
        return quote_val(str(val).replace("T", " "))

    # date, time, char, varchar, text, enum, set, json, dll -> string
    return quote_val(str(val))


# ---------------------------------------------------------------------------
# Discovery (semua lewat information_schema, fully-qualified)
# ---------------------------------------------------------------------------
def discover_databases(t, include_system=False):
    stage("Discovery database (information_schema.schemata)")
    rows = t.query("SELECT schema_name AS s FROM information_schema.schemata "
                   "ORDER BY schema_name")
    dbs = [r["s"] for r in rows]
    if not include_system:
        dbs = [d for d in dbs if d not in SYSTEM_SCHEMAS]
    log(f"{len(dbs)} database: {', '.join(dbs) or '(kosong)'}", "+")
    return dbs


def discover_tables(t, db):
    stage(f"Discovery tabel di `{db}`", indent=1)
    rows = t.query(
        "SELECT table_name AS n, table_type AS tt "
        "FROM information_schema.tables "
        f"WHERE table_schema = {sql_lit(db)} "
        "ORDER BY FIELD(table_type,'BASE TABLE','VIEW'), table_name")
    res = [(r["n"], r["tt"]) for r in rows if not is_bookkeeping(r["n"])]
    nbase = sum(1 for _, tt in res if tt != "VIEW")
    log(f"{len(res)} objek: {nbase} tabel, {len(res) - nbase} view", "+", 1)
    return res


@dataclasses.dataclass
class CatalogEntry:
    """Hasil discovery satu tabel, disimpan di database TUJUAN.

    Discovery mahal (COUNT(*) per tabel + satu probe partisi per tabel ber-PK
    komposit) dan sebelumnya diulang seluruhnya tiap kali proses dijalankan
    ulang. Sumber diasumsikan STATIS, jadi hasilnya dicatat sekali dan dipakai
    ulang — resume langsung menarik data."""
    table: str
    src_rows: int
    avg_row_len: int
    data_length: int
    lead_col: str = None
    key_partitions: list = None      # None = sudah diprobe, kardinalitas > cap
    key_cap: int = 0                 # --key-cap yang berlaku saat diprobe
    key_bounds: list = None          # batas hasil sampling (lane key_span)

    def to_row(self):
        return {
            "tbl": self.table,
            "src_rows": int(self.src_rows or 0),
            "avg_row_len": int(self.avg_row_len or 0),
            "data_length": int(self.data_length or 0),
            "lead_col": self.lead_col,
            # None dan [] HARUS bisa dibedakan: None berarti 'diprobe, terlalu
            # banyak nilai' dan tak boleh diprobe ulang tiap resume.
            "keys_json": (json.dumps(self.key_partitions)
                          if self.key_partitions is not None else None),
            "key_cap": int(self.key_cap or 0),
            "bounds_json": (json.dumps(self.key_bounds)
                            if self.key_bounds is not None else None),
        }

    @classmethod
    def from_row(cls, row):
        raw = row.get("keys_json")
        return cls(table=row["tbl"], src_rows=row["src_rows"],
                   avg_row_len=row["avg_row_len"],
                   data_length=row["data_length"],
                   lead_col=row.get("lead_col"),
                   key_partitions=json.loads(raw) if raw else None,
                   key_cap=row.get("key_cap") or 0,
                   key_bounds=(json.loads(row["bounds_json"])
                               if row.get("bounds_json") else None))


def stale_probe(entry, key_cap):
    """True bila entri perlu diprobe ULANG karena --key-cap dinaikkan.

    Katalog menyimpan cap yang berlaku saat probe dilakukan. Tanpa ini,
    menaikkan --key-cap tak berefek apa pun pada resume: tabel yang dulu
    "tak terenumerasi" tetap keyset 1-worker, dan operator harus ingat
    --rediscover (yang membuang SELURUH katalog, jauh lebih mahal)."""
    if entry is None or entry.key_partitions is not None:
        return False
    return int(entry.key_cap or 0) < int(key_cap)


def catalog_covers(catalog, tables):
    """True bila katalog memuat SEMUA tabel yang akan didump. Kalau ada yang
    hilang (tabel baru di sumber), discovery diulang penuh — lebih baik lambat
    daripada diam-diam melewatkan tabel."""
    if not catalog or not tables:
        return False
    return all(name in catalog for name in tables)


def span_where(lead_col, pk_cols, lo, hi, upto=None, col_types=None):
    """WHERE untuk satu span, opsional dibatasi sampai tuple PK `upto`.

    SATU pembangun dipakai untuk sumber DAN tujuan: verifikasi frontier
    membandingkan jumlah baris di kedua sisi, dan perbedaan predikat sekecil
    apa pun akan membuat perbandingan itu tak berarti."""
    types = col_types or {}
    cond = []
    if lo is not None:
        cond.append(f"`{lead_col}` > {sql_lit(lo)}")
    if hi is not None:
        cond.append(f"`{lead_col}` <= {sql_lit(hi)}")
    if upto is not None:
        lhs = ", ".join(f"`{c}`" for c in pk_cols)
        rhs = ", ".join(fmt_value(upto[c], types.get(c)) for c in pk_cols)
        cond.append(f"({lhs}) <= ({rhs})")
    return ("WHERE " + " AND ".join(cond)) if cond else ""


def reconcile_span_cursor(t, db, sink, task, log=None):
    """Titik lanjut untuk satu span `key_span`.

    Checkpoint hanya tahu sejauh mana run YANG MENULIS KURSOR berjalan. Tujuan
    bisa memuat jauh lebih banyak — run-run lama mengulang tiap span dari awal
    dan tak pernah mencatat apa pun, tapi barisnya tetap masuk. Diukur pada
    katam_new: 113 juta baris tersimpan, 0 span tercatat selesai, tiap kursor
    tertinggal 0,3-2,7 juta baris; resume dari kursor = menarik ulang ~38 juta
    baris yang langsung dibuang INSERT IGNORE.

    Frontier tujuan dipakai HANYA setelah dibuktikan tak berlubang: jumlah
    baris (lo, frontier] harus sama di tujuan dan di sumber. Kalau beda,
    melompat ke frontier akan MELEWATI baris selamanya — jadi kursor lama yang
    dipakai dan span itu dijalani seperti biasa."""
    saved = sink.load_cursor(task.table, task.lo, task.hi)
    pk_cols = task.pk_cols or [task.pk_col]
    where = span_where(task.pk_col, pk_cols, task.lo, task.hi)
    front = sink.span_frontier(task.table, pk_cols, where)
    if front is None:
        return saved
    # Samakan bentuk dengan yang tersimpan (JSON) supaya bisa dibandingkan.
    front = json.loads(json.dumps(front, default=str))
    if front == saved:
        return saved                 # keadaan normal: tak ada yang perlu dicek
    types = {c: ty for c, ty in (task.columns or [])}
    w2 = span_where(task.pk_col, pk_cols, task.lo, task.hi,
                    upto=front, col_types=types)
    dest_n = sink.span_count(task.table, w2)
    try:
        src_n = int(t.query(f"SELECT COUNT(*) AS c FROM `{db}`.`{task.table}` "
                            f"{w2}")[0]["c"])
    except Exception as e:  # noqa: BLE001
        # COUNT(*) pembanding bisa mahal (tabel puluhan juta baris) dan kena
        # timeout gateway. Itu bukan alasan menjatuhkan SELURUH run di tahap
        # resume: tanpa bukti, jangan melompat — jalani span itu seperti biasa.
        if log:
            log(f"`{task.table}` span ({task.lo}, {task.hi}]: verifikasi "
                f"frontier gagal ({type(e).__name__}) — span dijalani ulang",
                "!", 2)
        return saved
    if dest_n != src_n:
        if log:
            log(f"`{task.table}` span ({task.lo}, {task.hi}]: tujuan {dest_n} "
                f"vs sumber {src_n} baris — ada lubang, span dijalani ulang",
                "!", 2)
        return saved
    sink.record_cursor(task.table, task.lo, task.hi, front)
    return front


def total_source_bytes(catalog, tables):
    """Total byte sumber untuk penyebut progres. DATA_LENGTH bila ada, kalau
    tidak jatuh ke rows x avg_row_len."""
    total = 0
    for name in tables:
        e = catalog.get(name)
        if e is None:
            continue
        total += int(e.data_length or 0) or int(e.src_rows or 0) * int(
            e.avg_row_len or 0)
    return total


def discover_table_stats(t, db):
    """AVG_ROW_LENGTH + DATA_LENGTH tiap tabel — SATU request untuk seluruh
    database. -> {nama: (avg_row_len, data_length)}

    avg_row_len jadi tebakan awal ukuran batch (rows_for_target_bytes);
    data_length jadi penyebut progres berbasis byte. Murni buta: hanya
    information_schema lewat endpoint."""
    rows = t.query(
        "SELECT table_name AS n, avg_row_length AS a, data_length AS d "
        "FROM information_schema.tables "
        f"WHERE table_schema = {sql_lit(db)} AND table_type = 'BASE TABLE'")
    return {r["n"]: (r["a"] or 0, r["d"] or 0) for r in rows}


def discover_all_columns(t, db):
    """Kolom + DATA_TYPE SEMUA tabel — SATU request. -> {tabel: [(nama, tipe)]}

    Selain hemat (menggantikan satu request per tabel), tipe kolom dibutuhkan
    build_catalog untuk memutuskan lane dengan BENAR: tanpa tipe, PK integer
    satu kolom salah dikira 'keyset' dan diprobe sia-sia."""
    rows = t.query(
        "SELECT table_name AS t, column_name AS n, data_type AS d "
        "FROM information_schema.columns "
        f"WHERE table_schema = {sql_lit(db)} "
        "ORDER BY table_name, ordinal_position")
    out = {}
    for r in rows:
        out.setdefault(r["t"], []).append((r["n"], r["d"]))
    return out


def ensure_catalog_entries(t, db, tables, sink, key_cap=10000, existing=None,
                           log=None):
    """Lengkapi katalog untuk `tables`; return (catalog, deferred).

    Dua sifat yang membuat discovery tahan interupsi:
      1. tiap entri DISIMPAN SEGERA setelah dibuat — proses yang mati keras di
         tengah tak membuang tabel-tabel yang sudah selesai;
      2. hanya tabel yang BELUM ada di katalog yang di-discovery — jadi katalog
         separuh jadi benar-benar berguna, bukan sekadar tersimpan.

    Discovery satu tabel yang gagal menunda tabel itu saja; sisanya lanjut."""
    log = log or (lambda *a, **k: None)
    catalog = dict(existing or {})
    missing = [n for n in tables
               if n not in catalog or stale_probe(catalog[n], key_cap)]
    deferred = []
    if not missing:
        return catalog, deferred
    all_cols = discover_all_columns(t, db)
    for i, name in enumerate(missing, 1):
        _STAGE["desc"] = f"katalog `{name}` ({i}/{len(missing)})"
        try:
            entry = build_catalog(t, db, [name], key_cap=key_cap,
                                  all_cols=all_cols)[name]
        except Exception as e:  # noqa: BLE001
            log(f"discovery `{name}` gagal setelah retry: "
                f"{type(e).__name__}: {e}", "!", 2)
            log("tabel ini DITUNDA (dicoba lagi saat resume).", "!", 2)
            deferred.append(name)
            continue
        sink.save_catalog([entry])      # durable SEBELUM tabel berikutnya
        catalog[name] = entry
    return catalog, deferred


def build_catalog(t, db, tables, key_cap=10000, all_cols=None):
    """Discovery penuh satu database -> {nama: CatalogEntry}.

    Dijalankan SEKALI; hasilnya disimpan di tujuan dan dipakai ulang oleh setiap
    resume. Partisi selalu diprobe di sini (sekali seumur katalog) supaya
    berpindah ke mode paralel nanti tak perlu discovery ulang."""
    stats = discover_table_stats(t, db)
    if all_cols is None:
        all_cols = discover_all_columns(t, db)
    catalog = {}
    for i, name in enumerate(tables, 1):
        _STAGE["desc"] = f"katalog `{name}` ({i}/{len(tables)})"
        avg, dlen = stats.get(name, (0, 0))
        rows_n = table_count(t, db, name)
        pk = discover_pk(t, db, name)
        lead = pk[0] if pk else None
        parts = None
        import parallel as PL
        col_types = {n: d for n, d in all_cols.get(name, [])}
        # Probe HANYA bila lane-nya benar-benar butuh batas nilai. Dengan
        # col_types kosong, PK integer satu kolom salah dikira 'keyset' dan
        # diprobe percuma — plus laporannya jadi salah.
        bounds = None
        if lead and PL.choose_lane(pk, col_types) == "keyset":
            try:
                parts = discover_key_partitions(t, db, name, lead, cap=key_cap)
            except QueryTimeout:
                parts = None
            if parts is None:
                # Kardinalitas terlalu besar untuk dienumerasi. Untuk membelah
                # jadi N bagian kita cuma butuh N-1 nilai batas.
                nparts = min(32, max(2, int(rows_n) // 50_000))
                try:
                    bounds = sample_key_boundaries(
                        t, db, name, lead, rows_n, nparts) or None
                except QueryTimeout:
                    bounds = None
        catalog[name] = CatalogEntry(
            table=name, src_rows=rows_n, avg_row_len=avg, data_length=dlen,
            lead_col=lead, key_partitions=parts, key_cap=key_cap,
            key_bounds=bounds)
    return catalog


def discover_columns(t, db, table):
    rows = t.query(
        "SELECT column_name AS n, data_type AS d "
        "FROM information_schema.columns "
        f"WHERE table_schema = {sql_lit(db)} AND table_name = {sql_lit(table)} "
        "ORDER BY ordinal_position")
    return [(r["n"], r["d"]) for r in rows]


def discover_pk(t, db, table):
    rows = t.query(
        "SELECT column_name AS n FROM information_schema.statistics "
        f"WHERE table_schema = {sql_lit(db)} AND table_name = {sql_lit(table)} "
        "AND index_name = 'PRIMARY' ORDER BY seq_in_index")
    return [r["n"] for r in rows]


def sample_key_boundaries(t, db, table, lead_col, rows, parts):
    """Ambil `parts-1` nilai batas untuk membelah tabel jadi `parts` bagian
    yang seimbang menurut JUMLAH BARIS.

    Kuncinya: tiap query melangkah maju dari batas sebelumnya
    (`WHERE lead > batas_terakhir ... OFFSET stride`), jadi masing-masing hanya
    memindai SATU langkah indeks — bukan dari awal tabel. Total biaya ≈ satu
    kali pindai indeks, dipecah jadi beberapa query, sekali seumur katalog.

    Ini menggantikan enumerasi seluruh nilai kunci, yang mentok begitu
    kardinalitasnya ratusan ribu."""
    parts = max(1, int(parts))
    if parts < 2:
        return []
    stride = max(1, int(rows) // parts)
    out, prev = [], None
    for _ in range(parts - 1):
        cond = "" if prev is None else f"WHERE `{lead_col}` > {sql_lit(prev)} "
        res = t.query(f"SELECT `{lead_col}` AS v FROM `{db}`.`{table}` "
                      f"{cond}ORDER BY `{lead_col}` "
                      f"LIMIT 1 OFFSET {stride - 1}")
        if not res:
            break                      # sisa baris lebih pendek dari satu langkah
        val = res[0]["v"]
        if prev is not None and val == prev:
            break                      # tak maju: nilai kembar mendominasi
        out.append(val)
        prev = val
    return out


def discover_key_partitions(t, db, table, lead_col, cap=10000):
    """Nilai DISTINCT kolom PK terdepan, TERURUT — batas partisi untuk lane
    key_range. Return None bila kardinalitas melebihi `cap`.

    Satu request, respons terbatas, dan ini loose index scan pada prefiks PK
    sehingga murah berapa pun besar tabelnya. Sepenuhnya BUTA: tak ada asumsi
    soal tipe kolom, penamaan, atau distribusi — hanya apa yang dijawab
    endpoint. Diminta cap+1 supaya luapan bisa DIDETEKSI, bukan diam-diam
    terpotong (partisi dari daftar terpotong akan melewatkan baris)."""
    rows = t.query(f"SELECT DISTINCT `{lead_col}` AS v "
                   f"FROM `{db}`.`{table}` ORDER BY `{lead_col}` "
                   f"LIMIT {int(cap) + 1}")
    if len(rows) > cap:
        return None
    return [r["v"] for r in rows]


def discover_pk_bounds(t, db, table, pk_col):
    """MIN/MAX PK numerik di sumber, untuk partisi pk_range. (None, None) bila kosong."""
    rows = t.query(f"SELECT MIN(`{pk_col}`) AS lo, MAX(`{pk_col}`) AS hi "
                   f"FROM `{db}`.`{table}`")
    r = rows[0]
    return r.get("lo"), r.get("hi")


def build_table_meta(t, db, name, src_rows, catalog=None):
    """Kumpulkan metadata satu tabel untuk parallel.build_plan.

    Batas partisi & statistik diambil dari CatalogEntry (hasil discovery yang
    sudah tersimpan), jadi resume tak memprobe ulang. Hanya kolom yang masih
    perlu ditanyakan — murah, dan dibutuhkan untuk merakit SQL."""
    columns = discover_columns(t, db, name)
    col_types = {c[0]: c[1] for c in columns}
    pk = discover_pk(t, db, name)
    meta = {"db": db, "table": name, "pk_cols": pk, "col_types": col_types,
            "columns": columns, "rows": src_rows, "min_pk": None,
            "max_pk": None,
            "key_partitions": catalog.key_partitions if catalog else None,
            "key_bounds": catalog.key_bounds if catalog else None,
            "avg_row_len": catalog.avg_row_len if catalog else 0}
    import parallel as PL
    if PL.choose_lane(pk, col_types) == "pk_range":
        meta["min_pk"], meta["max_pk"] = discover_pk_bounds(t, db, name, pk[0])
    elif pk and not meta["key_partitions"] and not meta["key_bounds"]:
        log(f"`{name}`: kunci `{pk[0]}` tak terpartisi — tetap 1 task "
            f"keyset, tabel ini TIDAK paralel.", "!", 2)
    return meta


def order_by_clause(pk_cols, n_cols):
    """ORDER BY deterministik: pakai PK bila ada, else semua kolom
    posisional (1..n). Syarat agar OFFSET-resume stabil antar-run."""
    if pk_cols:
        return ", ".join(f"`{c}`" for c in pk_cols)
    return ", ".join(str(i) for i in range(1, n_cols + 1))


# DEFINER=`user`@`host` — dengan backtick, kutip tunggal, atau polos.
_IDENT = r"(?:`(?:[^`]|``)*`|'(?:[^']|'')*'|[^\s@]+)"
_DEFINER_RE = re.compile(
    rf"\s*DEFINER\s*=\s*{_IDENT}\s*@\s*{_IDENT}\s*", re.IGNORECASE)


def strip_definer(ddl):
    """Buang klausa `DEFINER=user@host` dari DDL.

    User itu ada di server SUMBER; di tujuan biasanya tidak, dan MariaDB menolak
    membuat objeknya (butuh SUPER untuk menetapkan definer orang lain).
    mysqldump melakukan hal yang sama. Klausa `SQL SECURITY DEFINER` — yang
    kebetulan memuat kata yang sama — sengaja DIPERTAHANKAN."""
    return _DEFINER_RE.sub(" ", ddl, count=1).replace("CREATE  ", "CREATE ", 1)


def ddl_cached(sink, cache, obj, kind, fetch):
    """DDL satu objek: dari cache bila ada, kalau tidak ambil lalu SIMPAN.

    `SHOW CREATE` untuk tiap tabel/view/rutin diulang di setiap run — pada satu
    database nyata (64 tabel + 76 view) itu 140 request lewat Tor, ~116 detik
    sebelum sebaris data pun diambil. Sumber diasumsikan statis, jadi DDL cukup
    diambil sekali. `--rediscover` mengosongkan cache ini.

    Kegagalan pengambilan TIDAK disimpan: resume berikutnya harus mencoba lagi,
    bukan mewarisi kegagalan."""
    key = (obj, kind)
    if key in cache:
        return cache[key]
    ddl = fetch()
    cache[key] = ddl
    sink.save_ddl(obj, kind, ddl)
    return ddl


def pick_create_stmt(row, kind):
    """Ambil DDL dari satu baris `SHOW CREATE <kind>`.

    Nama kolomnya bervariasi antar versi server (kode lama sudah menangani
    `'Create View '` dengan spasi di belakang), jadi pencocokan dilakukan
    case-insensitive + abaikan spasi. Fallback HANYA mempertimbangkan string
    yang benar-benar dimulai `CREATE`: fallback lama 'string terpanjang' pernah
    memilih kolom `sql_mode` (89 char) di atas DDL fungsi pendek (63 char), lalu
    string itu dieksekusi apa adanya dan menghasilkan error 1064.

    Lebih baik gagal jelas daripada mengirim string sembarang ke server."""
    want = f"create {kind}".lower()
    for k, v in row.items():
        if isinstance(v, str) and str(k).strip().lower() == want:
            return v
    creates = [v for v in row.values()
               if isinstance(v, str) and v.lstrip().upper().startswith("CREATE")]
    if creates:
        return max(creates, key=len)
    raise RuntimeError(
        f"DDL {kind} tak ditemukan di hasil SHOW CREATE "
        f"(kolom: {sorted(map(str, row))})")


def discover_routines(t, db):
    """FUNCTION & PROCEDURE tersimpan di satu database.

    Tanpa ini, view mana pun yang memanggil stored function GAGAL dibuat di
    tujuan ('FUNCTION x does not exist') berapa pun worker yang dipakai."""
    rows = t.query(
        "SELECT routine_name AS n, routine_type AS t "
        "FROM information_schema.routines "
        f"WHERE routine_schema = {sql_lit(db)} "
        "ORDER BY FIELD(routine_type,'FUNCTION','PROCEDURE'), routine_name")
    return [(r["n"], r["t"]) for r in rows]


def get_create_routine(t, db, name, rtype):
    """DDL satu rutin, DEFINER di-strip."""
    kind = "FUNCTION" if str(rtype).upper() == "FUNCTION" else "PROCEDURE"
    rows = t.query(f"SHOW CREATE {kind} `{db}`.`{name}`")
    return strip_definer(pick_create_stmt(rows[0], kind))


def get_create(t, db, table, is_view):
    kind = "VIEW" if is_view else "TABLE"
    rows = t.query(f"SHOW CREATE {kind} `{db}`.`{table}`")
    stmt = pick_create_stmt(rows[0], kind)

    # Strip qualifier db sumber agar objek mendarat di db tujuan saat remap
    # (mis. VIEW `seed_random_db`.`latest` -> VIEW `latest`). Seperti mysqldump.
    # DEFINER juga dibuang: user sumber biasanya tak ada di server tujuan.
    return strip_definer(stmt.replace(f"`{db}`.", ""))


def table_count(t, db, table):
    rows = t.query(f"SELECT COUNT(*) AS c FROM `{db}`.`{table}`")
    return rows[0]["c"]


# ---------------------------------------------------------------------------
# Dump data (paginasi via LIMIT/OFFSET)
# ---------------------------------------------------------------------------
def dump_table_data(t, db, table, columns, sink, batch, progress, src_n=None,
                    avg_row_len=0, target_bytes=None):
    """Dump data satu tabel via OFFSET. Resume: offset awal = COUNT(*) dest.
    Pause: berhenti di sela batch bila _STOP diset (raise Paused)."""
    col_names = [c[0] for c in columns]
    col_types = {c[0]: c[1] for c in columns}
    col_list = ", ".join(f"`{c}`" for c in col_names)

    pk = discover_pk(t, db, table)
    order = order_by_clause(pk, len(col_names))

    if src_n is None:
        src_n = table_count(t, db, table)    # COUNT(*) eksak (denominator)
    done = sink.count_dest(table)            # resume offset (baris sudah di dest)
    progress.start_table(table, src_n, done)
    if done >= src_n:
        progress.finish_table()
        return

    start = (rows_for_target_bytes(avg_row_len, target_bytes, ceiling=batch)
             if target_bytes and avg_row_len else None)
    ctl = BatchController(batch, target_bytes=target_bytes, start=start)
    offset = done
    while offset < src_n:
        if _STOP["flag"]:
            progress.paused()
            raise Paused()
        _STAGE["desc"] = (f"dump `{db}`.`{table}` "
                          f"(batch offset {offset}/{src_n}, "
                          f"batch {ctl.current()})")
        try:
            rows = t.query(
                f"SELECT {col_list} FROM `{db}`.`{table}` "
                f"ORDER BY {order} LIMIT {ctl.current()} OFFSET {offset}")
        except QueryTimeout:
            if ctl.at_floor():
                raise           # batch terkecil pun timeout: bukan soal ukuran
            prev = ctl.current()
            new = ctl.on_timeout()
            log(f"timeout: batch `{table}` {prev} -> {new} baris "
                f"(offset {offset} diulang)", "!", 2)
            continue
        ctl.on_success(nrows=len(rows),
                       nbytes=getattr(t, "last_resp_bytes", None))
        if not rows:
            break
        values = ["(" + ", ".join(fmt_value(r[c], col_types[c])
                                  for c in col_names) + ")" for r in rows]
        sink.execute(f"INSERT INTO `{table}` ({col_list}) VALUES\n"
                     + ",\n".join(values))
        offset += len(rows)
        progress.update(len(rows))
    progress.finish_table()


# ---------------------------------------------------------------------------
# Sink — tujuan tulis hasil dump
# ---------------------------------------------------------------------------
def idempotent_ddl(ddl, is_view):
    """Ubah DDL hasil SHOW CREATE jadi idempotent (resume-safe, tanpa DROP)."""
    if is_view:
        return ddl.replace("CREATE ", "CREATE OR REPLACE ", 1)
    return ddl.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)


def create_views_with_retry(sink, ddl):
    """Buat view dgn ULANG-COBA sampai tak ada kemajuan, menyelesaikan
    dependensi antar-view tanpa parsing SQL. `ddl`: dict {nama_view: ddl_string}.
    Return (created_list, failed_dict). failed_dict kosong bila semua berhasil;
    bila buntu (tak ada kemajuan di satu putaran), berisi {nama: error_terakhir}."""
    pending = list(ddl.keys())
    created = []
    rnd = 0
    while pending:
        rnd += 1
        _STAGE["desc"] = f"buat view (putaran {rnd})"
        still, last_err = [], {}
        for name in pending:
            try:
                sink.execute(ddl[name])
                created.append(name)
            except Exception as e:  # noqa: BLE001
                still.append(name)
                last_err[name] = e
        log(f"putaran {rnd}: {len(pending) - len(still)} view dibuat, "
            f"{len(still)} tertunda", "+", 2)
        if len(still) == len(pending):
            return created, last_err          # buntu: tak ada kemajuan
        pending = still
    return created, {}


class MariaDBSink:
    """Tulis dump LANGSUNG ke MariaDB tujuan, resume-safe."""
    def __init__(self, conf):
        import pymysql
        self.label = f"{conf['user']}@{conf['host']}:{conf['port']}"
        self.conn = pymysql.connect(autocommit=True, **conf)
        self.cur = self.conn.cursor()
        self.cur.execute("SET FOREIGN_KEY_CHECKS=0")

    def execute(self, sql):
        self.cur.execute(sql)

    def ensure_database(self, db, fresh=False):
        if fresh:
            self.cur.execute(f"DROP DATABASE IF EXISTS `{db}`")
        self.cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db}` "
                         f"DEFAULT CHARACTER SET utf8mb4")
        self.cur.execute(f"USE `{db}`")

    def count_dest(self, table):
        self.cur.execute(f"SELECT COUNT(*) FROM `{table}`")
        return int(self.cur.fetchone()[0])

    def ensure_checkpoint(self):
        """Tabel bookkeeping per-DB tujuan. Dipanggil setelah USE <db>."""
        self.cur.execute(
            "CREATE TABLE IF NOT EXISTS `_dumpster_done` ("
            " tbl VARCHAR(255) NOT NULL,"
            " lo BIGINT NOT NULL,"
            " hi BIGINT NOT NULL,"
            " n  BIGINT NOT NULL,"
            " ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " PRIMARY KEY (tbl, lo, hi)) ENGINE=InnoDB")
        # Lane key_range memakai batas NILAI (varchar/tanggal/desimal), yang tak
        # muat di kolom BIGINT di atas. Tabel sendiri, dikunci hash supaya
        # panjang nilai apa pun aman sebagai primary key.
        self.cur.execute(
            "CREATE TABLE IF NOT EXISTS `_dumpster_done_kv` ("
            " k   CHAR(40) NOT NULL,"
            " tbl VARCHAR(255) NOT NULL,"
            " lo  TEXT, hi TEXT,"
            " n   BIGINT NOT NULL,"
            " ts  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " PRIMARY KEY (k), KEY tbl_idx (tbl)) ENGINE=InnoDB")
        # Posisi DI DALAM satu span key_span. done_kv baru ditulis saat span
        # habis; tanpa tabel ini, span yang sedang jalan saat proses berhenti
        # diulang dari awal -- pada tabel raksasa itu giga-byte yang ditarik
        # ulang lewat Tor hanya untuk dibuang INSERT IGNORE.
        self.cur.execute(
            "CREATE TABLE IF NOT EXISTS `_dumpster_cursor` ("
            " k   CHAR(40) NOT NULL,"
            " tbl VARCHAR(255) NOT NULL,"
            " lo  TEXT, hi TEXT,"
            " cur_json LONGTEXT NOT NULL,"
            " ts  TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
            "     ON UPDATE CURRENT_TIMESTAMP,"
            " PRIMARY KEY (k), KEY tbl_idx (tbl)) ENGINE=InnoDB")

    def ensure_catalog(self):
        """Katalog discovery per-DB tujuan. Dipanggil setelah USE <db>."""
        self.cur.execute(
            "CREATE TABLE IF NOT EXISTS `_dumpster_catalog` ("
            " tbl         VARCHAR(255) NOT NULL,"
            " src_rows    BIGINT,"
            " avg_row_len BIGINT,"
            " data_length BIGINT,"
            " lead_col    VARCHAR(255),"
            " keys_json   LONGTEXT,"
            " key_cap     BIGINT DEFAULT 0,"
            " bounds_json LONGTEXT,"
            " ts          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " PRIMARY KEY (tbl)) ENGINE=InnoDB")
        # katalog yang dibuat versi lama belum punya kolom ini
        try:
            self.cur.execute("ALTER TABLE `_dumpster_catalog` "
                             "ADD COLUMN key_cap BIGINT DEFAULT 0")
        except Exception:  # noqa: BLE001 — kolom sudah ada
            pass
        try:
            self.cur.execute("ALTER TABLE `_dumpster_catalog` "
                             "ADD COLUMN bounds_json LONGTEXT")
        except Exception:  # noqa: BLE001 — kolom sudah ada
            pass

    def ensure_ddl_cache(self):
        """Cache DDL per objek. Dipanggil setelah USE <db>."""
        self.cur.execute(
            "CREATE TABLE IF NOT EXISTS `_dumpster_ddl` ("
            " obj  VARCHAR(255) NOT NULL,"
            " kind VARCHAR(16)  NOT NULL,"
            " ddl  LONGTEXT,"
            " ts   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " PRIMARY KEY (obj, kind)) ENGINE=InnoDB")

    def load_ddl(self):
        self.cur.execute("SELECT obj, kind, ddl FROM `_dumpster_ddl`")
        return {(o, k): d for o, k, d in self.cur.fetchall()}

    def save_ddl(self, obj, kind, ddl):
        self.cur.execute(
            "REPLACE INTO `_dumpster_ddl` (obj, kind, ddl) VALUES (%s,%s,%s)",
            (obj, kind, ddl))

    def clear_ddl(self):
        self.cur.execute("DELETE FROM `_dumpster_ddl`")

    def load_catalog(self):
        self.cur.execute(
            "SELECT tbl, src_rows, avg_row_len, data_length, lead_col, "
            "keys_json, key_cap, bounds_json FROM `_dumpster_catalog`")
        out = {}
        for (tbl, rows_n, avg, dlen, lead, keys, cap,
             bounds) in self.cur.fetchall():
            out[tbl] = CatalogEntry.from_row(
                {"tbl": tbl, "src_rows": rows_n, "avg_row_len": avg,
                 "data_length": dlen, "lead_col": lead, "keys_json": keys,
                 "key_cap": cap, "bounds_json": bounds})
        return out

    def save_catalog(self, entries):
        for e in entries:
            r = e.to_row()
            self.cur.execute(
                "REPLACE INTO `_dumpster_catalog` (tbl, src_rows, avg_row_len,"
                " data_length, lead_col, keys_json, key_cap, bounds_json)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (r["tbl"], r["src_rows"], r["avg_row_len"], r["data_length"],
                 r["lead_col"], r["keys_json"], r["key_cap"],
                 r["bounds_json"]))

    @staticmethod
    def _kv_key(table, lo, hi):
        raw = f"{table}\x00{lo}\x00{hi}".encode("utf-8")
        return hashlib.sha1(raw).hexdigest()

    def record_done_kv(self, table, lo, hi, n):
        """Catat satu potongan nilai kunci selesai (dipanggil writer SETELAH
        data commit)."""
        self.cur.execute(
            "INSERT IGNORE INTO `_dumpster_done_kv` (k, tbl, lo, hi, n) "
            "VALUES (%s, %s, %s, %s, %s)",
            (self._kv_key(table, lo, hi), table, str(lo), str(hi), int(n)))

    def load_done_kv(self, table):
        """Set of (lo, hi) potongan nilai yang sudah tercatat untuk satu tabel."""
        self.cur.execute(
            "SELECT lo, hi FROM `_dumpster_done_kv` WHERE tbl=%s", (table,))
        return {(lo, hi) for lo, hi in self.cur.fetchall()}

    def record_cursor(self, table, lo, hi, cur):
        """Simpan posisi PK terakhir di dalam satu span (writer, SETELAH data
        commit). Di-UPSERT: satu baris per span, bukan satu per halaman."""
        self.cur.execute(
            "INSERT INTO `_dumpster_cursor` (k, tbl, lo, hi, cur_json) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE cur_json = VALUES(cur_json)",
            (self._kv_key(table, lo, hi), table, str(lo), str(hi),
             json.dumps(cur, default=str)))

    def load_cursor(self, table, lo, hi):
        """Posisi tersimpan untuk satu span; None bila belum pernah ditulis."""
        self.cur.execute(
            "SELECT cur_json FROM `_dumpster_cursor` WHERE k=%s",
            (self._kv_key(table, lo, hi),))
        row = self.cur.fetchone()
        return json.loads(row[0]) if row else None

    def clear_cursor(self, table, lo, hi):
        """Span selesai -> kursornya tak berguna lagi."""
        self.cur.execute("DELETE FROM `_dumpster_cursor` WHERE k=%s",
                         (self._kv_key(table, lo, hi),))

    def span_frontier(self, table, pk_cols, where):
        """Tuple PK TERBESAR yang tersimpan di dalam satu span; None bila span
        itu masih kosong. `ORDER BY pk DESC LIMIT 1` di bawah predikat rentang
        = satu seek ke ujung indeks, bukan pemindaian."""
        cols = ", ".join(f"`{c}`" for c in pk_cols)
        order = ", ".join(f"`{c}` DESC" for c in pk_cols)
        self.cur.execute(
            f"SELECT {cols} FROM `{table}` {where} ORDER BY {order} LIMIT 1")
        row = self.cur.fetchone()
        return dict(zip(pk_cols, row)) if row else None

    def span_count(self, table, where):
        self.cur.execute(f"SELECT COUNT(*) FROM `{table}` {where}")
        return int(self.cur.fetchone()[0])

    def rowcount(self):
        """Baris yang benar-benar terpengaruh statement terakhir. Untuk
        INSERT IGNORE = jumlah yang MASUK, duplikat tak dihitung."""
        return self.cur.rowcount

    def record_done(self, table, lo, hi, n):
        """Catat satu jendela PK selesai (dipanggil writer SETELAH data commit)."""
        self.cur.execute(
            "INSERT IGNORE INTO `_dumpster_done` (tbl, lo, hi, n) "
            "VALUES (%s, %s, %s, %s)", (table, int(lo), int(hi), int(n)))

    def load_done(self, table):
        """Set of (lo, hi) jendela yang sudah tercatat untuk satu tabel."""
        self.cur.execute(
            "SELECT lo, hi FROM `_dumpster_done` WHERE tbl=%s", (table,))
        return {(int(lo), int(hi)) for lo, hi in self.cur.fetchall()}

    def max_pk(self, table, pk_col):
        """MAX(pk) di tujuan untuk resume keyset; None bila kosong."""
        self.cur.execute(f"SELECT MAX(`{pk_col}`) FROM `{table}`")
        v = self.cur.fetchone()[0]
        return v

    def finish(self):
        self.cur.close()
        self.conn.close()
        sys.stderr.write(f"\nSelesai -> MariaDB {self.label}\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    load_dotenv()

    ap = argparse.ArgumentParser(
        description="Dumpster: hit endpoint /tarik & blind dump "
                    "(dengan/tanpa layer security)")
    # --- source (endpoint) ---
    ap.add_argument("--endpoint", default=os.environ.get("TARIK_ENDPOINT"),
                    help="URL lengkap endpoint /tarik (default dari TARIK_ENDPOINT)")
    ap.add_argument("--url", default=None,
                    help="base URL (alternatif --endpoint; ditambah '/tarik')")
    ap.add_argument("--kunci", default=os.environ.get("TARIK_KUNCI", "direct"))
    ap.add_argument("--verify", action="store_true",
                    default=str(os.environ.get("TARIK_VERIFY", "")).lower()
                    in ("1", "true", "yes", "on"),
                    help="verifikasi TLS (default dari TARIK_VERIFY)")
    ap.add_argument("--db", default=None, help="batasi ke satu database sumber")
    ap.add_argument("--include-system", action="store_true")
    ap.add_argument("--list", action="store_true", help="list saja, tanpa dump")
    ap.add_argument("--no-create", action="store_true")
    ap.add_argument("--batch", type=int, default=10000,
                    help="BATAS ATAS baris per request (default 10000). Ukuran "
                         "sebenarnya diturunkan dari --target-bytes lalu "
                         "disetel dari byte respons nyata.")
    ap.add_argument("--target-bytes", type=int,
                    default=int(os.environ.get("TARIK_TARGET_BYTES", "4000000")
                                or 4000000),
                    help="target ukuran payload per request, byte (default 4MB). "
                         "Yang menyebabkan timeout adalah BYTE, bukan jumlah "
                         "baris; 0 = matikan, pakai --batch apa adanya.")
    ap.add_argument("--key-cap", type=int, default=10000,
                    help="maksimum nilai kunci berbeda yang dienumerasi untuk "
                         "memparalelkan tabel ber-PK komposit/non-numerik "
                         "(default 10000). Di atas itu tabel jatuh ke keyset "
                         "1-worker.")
    # --- destination ---
    ap.add_argument("--dest-db", default=os.environ.get("DEST_DB_NAME"),
                    help="nama database tujuan (override; default dari DEST_DB_NAME)")
    ap.add_argument("--rediscover", action="store_true",
                    help="abaikan _dumpster_catalog dan jalankan discovery "
                         "ulang (pakai bila skema/isi sumber berubah)")
    ap.add_argument("--fresh", action="store_true",
                    help="DROP DATABASE tujuan dulu (mulai dari 0, bukan resume)")
    # --- layer security (opsional) ---
    sec = ap.add_argument_group("layer security (opsional)")
    sec.add_argument("--secure", action="store_true",
                     help="(now default; kept for backward compatibility; "
                          "security is always on unless --no-secure)")
    sec.add_argument("--no-secure", action="store_true",
                     help="paksa NONAKTIF walau --proxy/--jitter diberikan")
    sec.add_argument("--proxy", default=None,
                     help="socks5h://host:port | socks5:// | socks4a:// | http://"
                          " (implikasi: mengaktifkan --secure)")
    sec.add_argument("--tor", action="store_true",
                     help="rutekan lewat Tor (socks5h://127.0.0.1:9050); "
                          "implikasi: --secure")
    sec.add_argument("--tor-port", type=int, default=None,
                     help="port SOCKS Tor (default 9050)")
    sec.add_argument("--impersonate", default=None,
                     help="TLS-impersonation via curl_cffi (mis. chrome131, "
                          "safari17_0). DEFAULT sudah aktif: 'tor145' bila "
                          "pakai Tor, 'chrome' bila tidak — curl_cffi memberi "
                          "koneksi keep-alive + gzip, jauh lebih cepat daripada "
                          "urllib. Pakai 'off' untuk memaksa transport urllib.")
    sec.add_argument("--jitter", default=None,
                     help="jeda acak antar request 'min,max' detik (mis. 0.3,1.5)")
    sec.add_argument("--no-rotate-ua", action="store_true",
                     help="matikan rotasi User-Agent")
    sec.add_argument("--seed", type=int, default=None,
                     help="seed RNG (UA/jitter reproducible untuk validasi)")
    sec.add_argument("--debug", action="store_true",
                     help="cetak UA & sleep tiap request ke stderr")
    sec.add_argument("--anon-selftest", action="store_true",
                     help="tampilkan konfigurasi security lalu keluar")
    sec.add_argument("--anon-selftest-live", action="store_true",
                     help="self-test NYATA: tembak endpoint, cek IP exit & JA3")
    sec.add_argument("--rotate-every", type=int,
                     default=int(os.environ.get("TARIK_ROTATE_EVERY", "0") or 0),
                     help="ganti identitas (exit+cookie+UA) tiap N request "
                          "(0=off; default dari TARIK_ROTATE_EVERY)")
    sec.add_argument("--rotate-mode", choices=("isolate", "newnym"),
                     default=os.environ.get("TARIK_ROTATE_MODE", "isolate"),
                     help="cara rotasi: isolate (halus) | newnym (semua circuit)")
    sec.add_argument("--opsec-strict", action="store_true",
                     default=str(os.environ.get("TARIK_OPSEC_STRICT", "")).lower()
                     in ("1", "true", "yes", "on"),
                     help="TOLAK request yang membawa identifier "
                          "(auth/cookie/email/token panjang)")
    sec.add_argument("--jitter-dist", choices=("uniform", "exp"),
                     default=os.environ.get("TARIK_JITTER_DIST", "uniform"),
                     help="distribusi jitter (exp lebih menyerupai manusia)")
    sec.add_argument("--no-pretest", action="store_true",
                     help="lewati pretest anonimitas sebelum dump (tidak "
                          "disarankan saat pakai security)")
    sec.add_argument("--force", action="store_true",
                     help="lanjutkan dump walau pretest anonimitas GAGAL")
    # --- tampilan / diagnostik ---
    diag = ap.add_argument_group("tampilan & diagnostik")
    diag.add_argument("--live", action="store_true",
                      help="tampilkan status live 1-baris: fase (SISI KITA / "
                           "MENUNGGU ENDPOINT), durasi, jumlah request")
    diag.add_argument("--timeout", type=int,
                      default=int(os.environ.get("TARIK_TIMEOUT", "60") or 60),
                      help="timeout per-request ke endpoint, detik (default 60)")
    diag.add_argument("--retries", type=int,
                      default=int(os.environ.get("TARIK_RETRIES", "2") or 2),
                      help="jumlah percobaan ULANG saat request gagal transient "
                           "(timeout/koneksi); HTTP 4xx/5xx tidak di-retry "
                           "(default 2)")
    diag.add_argument("--retry-wait", type=float,
                      default=float(os.environ.get("TARIK_RETRY_WAIT", "3") or 3),
                      help="backoff dasar antar percobaan, detik (×nomor "
                           "percobaan; default 3)")
    diag.add_argument("--no-rotate-on-retry", action="store_true",
                      help="jangan ganti circuit/identitas Tor antar percobaan")
    diag.add_argument("--log-file", default=os.environ.get("TARIK_LOG_FILE"),
                      help="file transcript request/response (JSONL, realtime). "
                           "Default: auto dump_http_<timestamp>.jsonl")
    diag.add_argument("--no-log-file", action="store_true",
                      help="matikan transcript ke file")
    diag.add_argument("--log-max-resp", type=int,
                      default=int(os.environ.get("TARIK_LOG_MAX_RESP", "100000")
                                  or 100000),
                      help="batas char response yang ditulis ke transcript "
                           "(0 = tanpa batas; hati-hati ukuran file)")
    diag.add_argument("--workers", type=int,
                      default=int(os.environ.get("TARIK_WORKERS", "1") or 1),
                      help="jumlah worker paralel untuk fase dump (default 1). "
                           ">1 wajib Tor/proxy.")
    args = ap.parse_args()

    # resolusi endpoint
    endpoint = args.endpoint
    if not endpoint and args.url:
        endpoint = args.url.rstrip("/") + "/tarik"
    if not endpoint:
        endpoint = "https://localhost:8000/tarik"

    # --- tentukan apakah layer security dipakai ---
    # Security ON by default (opt-out --no-secure). Paralel & target sungguhan
    # mengandalkan ini; matikan eksplisit hanya untuk server lokal sendiri.
    use_secure = not args.no_secure

    security = None
    if use_secure:
        seclayer = load_security_module()
        tor_proxy = (f"socks5h://127.0.0.1:{args.tor_port}"
                     if args.tor_port else None)
        # JANGAN paksa verify=False (default consumer) ke SecurityLayer — itu
        # mematikan verifikasi sertifikat & membuka MITM exit-node. Kirim True
        # hanya bila operator eksplisit --verify / TARIK_VERIFY; selain itu
        # biarkan default SecurityLayer (verify=True).
        verify_override = True if args.verify else None
        security = seclayer.from_env(
            proxy=args.proxy, tor=args.tor, tor_proxy=tor_proxy,
            impersonate=args.impersonate, jitter=args.jitter,
            rotate_ua=not args.no_rotate_ua, seed=args.seed, debug=args.debug,
            verify=verify_override, rotate_every=args.rotate_every,
            rotate_mode=args.rotate_mode, opsec_strict=args.opsec_strict,
            jitter_dist=args.jitter_dist)

    if args.anon_selftest:
        print(security.selftest_text(endpoint))
        return
    if args.anon_selftest_live:
        text, ok = security.selftest_live()
        print(text)
        sys.exit(0 if ok else 1)

    global LIVE, REQLOG
    LIVE = Live(enabled=args.live)
    if args.no_log_file:
        REQLOG = ReqLog(None, max_resp=args.log_max_resp)
    else:
        log_path = args.log_file or time.strftime("dump_http_%Y%m%d_%H%M%S.jsonl")
        REQLOG = ReqLog(log_path, max_resp=args.log_max_resp)

    t = Tarik(endpoint, kunci=args.kunci, verify=args.verify,
              timeout=args.timeout, security=security,
              retries=args.retries, retry_wait=args.retry_wait,
              rotate_on_retry=not args.no_rotate_on_retry)

    if security:
        # Jangan mengaku "proxy" kalau tak ada proxy — baris ini dipakai
        # operator untuk memutuskan apakah aman menembak target.
        if getattr(security, "is_tor", False):
            bits = ["Tor"]
        elif security.proxy_url:
            bits = [security.proxy_url]
        else:
            bits = ["TANPA proxy — IP ASLI terlihat target"]
        bits.append(security.transport_name())
        if getattr(security, "rotate_every", 0):
            bits.append(f"rotate/{security.rotate_every}")
        sec_desc = "AKTIF (" + ", ".join(bits) + ")"
    else:
        sec_desc = "tidak (koneksi langsung)"
    log(f"Source    : {endpoint}")
    log(f"Security  : {sec_desc}")
    log(f"Timeout   : {args.timeout}s/request")
    if REQLOG.path:
        log(f"Transcript: {REQLOG.path} (realtime; `tail -f` untuk pantau)")

    # --- PRETEST anonimitas: tembak situs cek SEBELUM menyentuh endpoint asli,
    #     supaya kalau anonimitas bocor kita berhenti sebelum membocorkan diri.
    _REAL_IP = None
    if security and not args.no_pretest:
        stage("Pretest anonimitas (check.torproject.org, ipinfo.io, "
              "tls.browserleaks.com)")
        try:
            # IP asli diambil SEKALI di sini lalu dipakai ulang oleh semua
            # percobaan pretest DAN semua worker — tak membongkar diri berulang.
            _REAL_IP = seclayer.capture_real_ip()
            text, ok = seclayer.pretest_with_retry(
                security, real_ip=_REAL_IP, tries=3, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"pretest gagal: {type(e).__name__}: {e}", "ERR")
            if not args.force:
                log("berhenti (pakai --force untuk lanjut, --no-pretest untuk "
                    "lewati pretest).", "ERR")
                REQLOG.close()
                sys.exit(1)
            text, ok = "(pretest error, dilewati karena --force)", False
        for ln in text.splitlines():
            log(ln, "+", indent=1)
        if not ok and not args.force:
            log("Anonimitas BELUM aman setelah 3 exit node berbeda — dump "
                "dibatalkan agar kamu tak membocorkan diri. Cek Tor jalan & "
                "jaringan tak memblokirnya; --force hanya bila sengaja.", "ERR")
            REQLOG.close()
            sys.exit(2)
        if not ok:
            log("Anonimitas gagal tapi --force diberikan; lanjut.", "!")

    validate_workers(args.workers, has_remote=bool(security and security.proxy_url))
    if use_secure and args.workers > 1 and _REAL_IP is None:
        _REAL_IP = seclayer.capture_real_ip()

    sink = None
    LIVE.start()
    try:
        if args.db:
            dbs = [args.db]
            log(f"Database dibatasi ke: `{args.db}`")
        else:
            dbs = discover_databases(t, args.include_system)

        if args.list:
            stage("Listing tabel + hitung baris (tanpa dump)")
            for db in dbs:
                print(f"[{db}]")
                for name, ttype in discover_tables(t, db):
                    cnt = (table_count(t, db, name)
                           if ttype == "BASE TABLE" else "-")
                    print(f"   {name:<40} {ttype:<12} rows={cnt}")
            log("Listing selesai", "+")
            return

        progmod = load_progress_module()
        install_pause_handler()

        dest_conf = dict(
            host=os.environ.get("DEST_DB_HOST", "127.0.0.1"),
            port=int(os.environ.get("DEST_DB_PORT", "3306")),
            user=os.environ.get("DEST_DB_USER", "admin"),
            password=os.environ.get("DEST_DB_PASS", "admin"),
            charset="utf8mb4",
        )
        stage(f"Koneksi MariaDB tujuan "
              f"{dest_conf['user']}@{dest_conf['host']}:{dest_conf['port']}")
        sink = MariaDBSink(dest_conf)
        log(f"terhubung: {sink.label}", "+")

        if args.dest_db and len(dbs) > 1:
            log("--dest-db dengan banyak sumber; tabel digabung ke satu "
                "tujuan (rawan tabrakan nama)", "!")

        ensured = set()
        for db in dbs:
            target = args.dest_db or db
            sink.ensure_database(
                target, fresh=args.fresh and target not in ensured)
            ensured.add(target)
            log(f"=== DB `{db}` -> `{target}` ===")

            # Tabel bookkeeping disiapkan SEBELUM pass skema — pass itu sudah
            # memakai ddl_cache untuk menghindari SHOW CREATE berulang.
            sink.ensure_catalog()
            sink.ensure_ddl_cache()
            if args.rediscover:
                sink.clear_ddl()
            catalog = {} if (args.fresh or args.rediscover) \
                else sink.load_catalog()
            ddl_cache = sink.load_ddl()

            tables = discover_tables(t, db)
            base = [name for name, ttype in tables if ttype != "VIEW"]
            views = [name for name, ttype in tables if ttype == "VIEW"]

            # pass 1: schema (idempotent) supaya count_dest aman.
            if not args.no_create:
                # 1a) tabel dulu (FK checks sudah off di sink).
                stage(f"Buat {len(base)} tabel di `{target}`", indent=1)
                for name in base:
                    _STAGE["desc"] = f"buat tabel `{name}`"
                    raw = ddl_cached(sink, ddl_cache, name, "TABLE",
                                     lambda n=name: get_create(t, db, n, False))
                    sink.execute(idempotent_ddl(raw, False))

                # 1a2) stored routine SEBELUM view: view yang memanggil stored
                #      function tak bisa dibuat kalau fungsinya belum ada.
                routines = discover_routines(t, db)
                if routines:
                    stage(f"Buat {len(routines)} stored routine", indent=1)
                    r_failed = {}
                    for rname, rtype in routines:
                        _STAGE["desc"] = f"buat {rtype} `{rname}`"
                        try:
                            raw = ddl_cached(
                                sink, ddl_cache, rname, str(rtype).upper(),
                                lambda n=rname, k=rtype: get_create_routine(
                                    t, db, n, k))
                            sink.execute(f"DROP {rtype} IF EXISTS `{rname}`")
                            sink.execute(raw)
                        except Exception as e:  # noqa: BLE001
                            r_failed[rname] = e
                    log(f"{len(routines) - len(r_failed)} rutin dibuat"
                        + (f", {len(r_failed)} gagal" if r_failed else ""),
                        "+", 2)
                    for rname in list(r_failed)[:5]:
                        log(f"`{rname}`: {r_failed[rname]}", "!", 3)

                # 1b) view: ambil semua DDL dulu, lalu ULANG-COBA buat sampai
                #     tak ada kemajuan. View yg berhasil membuka jalan bagi yg
                #     bergantung padanya — menyelesaikan urutan dependensi
                #     antar-view tanpa parsing SQL.
                if views:
                    stage(f"Ambil DDL {len(views)} view", indent=1)
                    ddl = {}
                    for name in views:
                        _STAGE["desc"] = f"SHOW CREATE VIEW `{name}`"
                        raw = ddl_cached(sink, ddl_cache, name, "VIEW",
                                         lambda n=name: get_create(t, db, n, True))
                        ddl[name] = idempotent_ddl(raw, True)

                    _ok, failed = create_views_with_retry(sink, ddl)
                    if failed:
                        log(f"{len(failed)} view tak terselesaikan (dependensi "
                            f"tak terpenuhi/siklus). Dilewati; data tabel tetap "
                            f"di-dump. Contoh:", "!", 2)
                        for name in list(failed)[:5]:
                            log(f"`{name}`: {failed[name]}", "!", 3)
                log("schema siap", "+", 1)

            # --- KATALOG: discovery sekali, dipakai ulang tiap resume --------
            # Entri "tak terenumerasi" yang diprobe dengan --key-cap LEBIH
            # RENDAH dihitung sebagai belum ada, supaya menaikkan cap otomatis
            # memicu probe ulang tabel itu saja (bukan seluruh katalog).
            n_have = sum(1 for n in base
                         if n in catalog
                         and not stale_probe(catalog[n], args.key_cap))
            if n_have == len(base):
                log(f"katalog dipakai ulang untuk {len(base)} tabel — "
                    f"discovery dilewati (sumber diasumsikan statis; "
                    f"--rediscover untuk memaksa ulang)", "+", 1)
                deferred = []
            else:
                if n_have:
                    log(f"katalog sebagian: {n_have}/{len(base)} tabel sudah "
                        f"ada, {len(base) - n_have} perlu discovery", "+", 1)
                stage(f"Discovery {len(base) - n_have} tabel (disimpan per "
                      f"tabel; aman dari interupsi)", indent=1)
                catalog, deferred = ensure_catalog_entries(
                    t, db, base, sink, key_cap=args.key_cap,
                    existing=catalog, log=log)
                n_part = sum(1 for e in catalog.values() if e.key_partitions)
                log(f"katalog: {len(catalog)} tabel"
                    + (f", {n_part} diberi batas partisi nilai" if n_part
                       else ""), "+", 1)

            base = [n for n in base if n not in deferred]
            src_counts = {n: catalog[n].src_rows for n in base}
            avg_len = {n: catalog[n].avg_row_len for n in base}
            grand = sum(src_counts.values())
            grand_bytes = total_source_bytes(catalog, base)
            done0 = sum(sink.count_dest(n) for n in base)
            log(f"sumber={grand} baris, sudah di tujuan={done0}, "
                f"sisa={grand - done0}"
                + (f"; {len(deferred)} tabel ditunda" if deferred else ""),
                "+", 1)

            # pass 2: dump data
            import parallel as PL
            if args.workers <= 1:
                # --- jalur sekuensial (perilaku lama, tetap dipertahankan) ---
                progress = progmod.Progress(grand, done_already=done0)
                for i, name in enumerate(base, 1):
                    stage(f"Dump `{db}`.`{name}` ({i}/{len(base)}) "
                          f"~{src_counts[name]} baris", indent=1)
                    columns = discover_columns(t, db, name)
                    dump_table_data(t, db, name, columns, sink, args.batch,
                                    progress, src_counts[name],
                                    avg_row_len=avg_len.get(name, 0),
                                    target_bytes=args.target_bytes)
                progress.close()
            else:
                # --- jalur paralel (LIVE dashboard; tidak pakai Progress bar) ---
                stage(f"Dump paralel {len(base)} tabel, {args.workers} worker",
                      indent=1)
                # Aktifkan dashboard paralel (bila --live)
                LIVE.enable_parallel(f"{db} → {target}", args.workers)
                LIVE.set_total(grand)
                LIVE.set_total_bytes(grand_bytes)
                # Resume: apa yang SUDAH ada di tujuan ikut ditampilkan,
                # supaya run lanjutan tak terlihat mulai dari 0%.
                done_bytes0 = sum(
                    sink.count_dest(n) * (catalog[n].avg_row_len or 0)
                    for n in base)
                LIVE.seed_done(done0, done_bytes0)
                sink.ensure_checkpoint()
                metas = [build_table_meta(t, db, name, src_counts[name],
                                          catalog=catalog.get(name))
                         for name in base]
                plan = PL.build_plan(metas, args.batch,
                                     target_bytes=args.target_bytes)
                lanes = {}
                for _t in plan:
                    lanes[_t.lane] = lanes.get(_t.lane, 0) + 1
                serial = lanes.get("keyset", 0) + lanes.get("offset", 0)
                log(f"{len(plan)} task dari {len(base)} tabel "
                    + ", ".join(f"{k}={v}" for k, v in sorted(lanes.items()))
                    + (f" — {serial} tabel TIDAK paralel" if serial else ""),
                    "+", 1)
                # buang partisi yang sudah tercatat checkpoint (resume)
                resumed = []
                done_cache, done_kv_cache = {}, {}
                for task in plan:
                    if task.lane == "pk_range":
                        done = done_cache.get(task.table)
                        if done is None:
                            done = sink.load_done(task.table)
                            done_cache[task.table] = done
                        if (task.lo, task.hi) in done:
                            continue
                    elif task.lane in ("key_range", "key_span"):
                        dkv = done_kv_cache.get(task.table)
                        if dkv is None:
                            dkv = sink.load_done_kv(task.table)
                            done_kv_cache[task.table] = dkv
                        if task.lane == "key_span":
                            if (str(task.lo), str(task.hi)) in dkv:
                                continue
                        else:
                            keys = task.key_values or []
                            if keys and (str(keys[0]), str(keys[-1])) in dkv:
                                continue
                    resumed.append(task)

                def _make_client(_wid):
                    sec_w = seclayer.from_env(
                        proxy=args.proxy, tor=args.tor, tor_proxy=tor_proxy,
                        impersonate=args.impersonate, jitter=args.jitter,
                        rotate_ua=not args.no_rotate_ua, seed=args.seed,
                        debug=args.debug, verify=verify_override,
                        rotate_every=args.rotate_every, rotate_mode=args.rotate_mode,
                        opsec_strict=args.opsec_strict, jitter_dist=args.jitter_dist)
                    if not PL.pretest_worker(sec_w, real_ip=_REAL_IP,
                                             tries=3, log=log,
                                             enabled=not args.no_pretest):
                        raise RuntimeError(
                            f"worker {_wid}: pretest anonimitas gagal 3x")
                    return Tarik(endpoint, kunci=args.kunci, verify=args.verify,
                                 timeout=args.timeout, security=sec_w,
                                 retries=args.retries, retry_wait=args.retry_wait,
                                 rotate_on_retry=not args.no_rotate_on_retry)

                # Precompute resume cursors in the main thread (single-threaded here)
                # so workers never touch the sink (pymysql is not thread-safe).
                for task in resumed:
                    if task.lane == "keyset":
                        task.resume_after = sink.max_pk(task.table, task.pk_col)
                    elif task.lane == "offset":
                        task.resume_offset = sink.count_dest(task.table)
                    elif task.lane == "key_span":
                        task.resume_cursor = reconcile_span_cursor(
                            t, db, sink, task, log=log)

                summary = PL.run_parallel(
                    resumed, make_client=_make_client, sink=sink,
                    nworkers=args.workers, batch=args.batch,
                    on_rows=LIVE.add_rows, stop_flag=_STOP, log=log,
                    dash=LIVE, target_bytes=args.target_bytes,
                    on_bytes=LIVE.add_bytes)
                if summary["fatal"] is not None:
                    raise summary["fatal"]
                if summary["deferred"]:
                    log(f"{len(summary['deferred'])} tabel ditunda: "
                        + ", ".join(f"`{n}`" for n in summary["deferred"]), "!", 1)
                if summary["paused"]:
                    raise Paused()
            if deferred:
                log(f"{len(deferred)} tabel ditunda (COUNT gagal): "
                    + ", ".join(f"`{n}`" for n in deferred[:8])
                    + (" …" if len(deferred) > 8 else "")
                    + " — jalankan ulang perintah yang sama untuk lanjut.", "!", 1)

        sink.finish()
        LIVE.stop()
        REQLOG.close()
        log(f"SELESAI — {LIVE.req_count} request ke endpoint "
            f"(net ~{LIVE.net_total:.0f}s, sisi kita ~{LIVE.local_total:.0f}s)",
            "+")

    except Paused:
        LIVE.stop()
        REQLOG.close()
        if sink:
            sink.finish()
        log(f"berhenti setelah {LIVE.req_count} request; jalankan perintah "
            f"yang sama untuk lanjut.", "!")
        sys.exit(130)
    except Exception as e:  # noqa: BLE001
        LIVE.stop()
        # TANPA tafsiran. Cetak exception apa adanya + exchange endpoint
        # terakhir (payload, response, status/latency/fase). Diagnosis = milikmu.
        log(f"GAGAL saat: {_STAGE['desc']}", "ERR")
        log(f"{type(e).__name__}: {e}", "ERR")
        dump_last_exchange()
        if REQLOG.path:
            log(f"transcript lengkap (semua request/response): {REQLOG.path}", "*")
        log(f"total {LIVE.req_count} request terkirim sebelum gagal.", "*")
        REQLOG.close()
        if sink:
            try:
                sink.finish()
            except Exception:
                pass
        sys.exit(1)


if __name__ == "__main__":
    main()