# tests/test_byte_progress.py
"""Progres dihitung dari BYTE, bukan baris.

271 juta baris tak berarti apa-apa bagi operator, dan baris berbeda ukurannya
sampai 100x — jadi persentase berbasis baris menyesatkan dan ETA-nya ikut salah.
Total byte sumber sudah diketahui saat discovery (DATA_LENGTH), jadi posisi,
kecepatan, dan sisa waktu bisa dihitung sungguhan.

Dua angka byte yang BERBEDA dan sengaja tidak dicampur:
  - byte SUMBER  -> posisi/persentase (penyebutnya DATA_LENGTH)
  - byte KAWAT   -> kecepatan unduh nyata (JSON di jaringan, jauh lebih besar)
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P
import progress as PR


def test_human_bytes_scales():
    assert PR.human_bytes(512) == "512B"
    assert PR.human_bytes(2048) == "2.0KB"
    assert PR.human_bytes(5 * 1024 ** 2) == "5.0MB"
    assert PR.human_bytes(3 * 1024 ** 3) == "3.0GB"


def test_human_bytes_handles_zero_and_none():
    assert PR.human_bytes(0) == "0B"
    assert PR.human_bytes(None) == "0B"


def _state(**kw):
    base = dict(title="katam → katam_new", nworkers=6, elapsed=600.0,
                rows_done=23_110_000, grand_total=271_720_000,
                bytes_done=2 * 1024 ** 3, grand_bytes=24 * 1024 ** 3,
                wire_bytes=6 * 1024 ** 3,
                rate=12100.0, eta="?", in_flight=5, retries=0, deferred=0,
                workers=[{"wid": 0, "phase": "NET", "op": "t3[110+800]",
                          "op_elapsed": 1.2, "req": 300}])
    base.update(kw)
    return base


def test_dashboard_shows_byte_position_not_row_position():
    lines = P.render_dashboard(_state())
    overall = next(l for l in lines if "overall" in l)
    assert "2.0GB" in overall and "24.0GB" in overall
    assert "8%" in overall


def test_dashboard_reports_wire_throughput():
    """Kecepatan unduh yang dilihat operator harus byte NYATA di jaringan."""
    lines = P.render_dashboard(_state())
    overall = next(l for l in lines if "overall" in l)
    # 6 GB dalam 600 s -> ~10.2 MB/s
    assert "MB/s" in overall


def test_dashboard_still_shows_rows_as_secondary():
    lines = P.render_dashboard(_state())
    assert any("23.11M" in l or "23.1M" in l for l in lines)


def test_eta_derives_from_byte_rate():
    """2 GB dari 24 GB dalam 600 s -> sisa 22 GB pada 3.41 MB/s ~= 1h47m."""
    lines = P.render_dashboard(_state())
    overall = next(l for l in lines if "overall" in l)
    assert "ETA" in overall
    assert "?" not in overall


def test_progress_counts_work_done_by_PREVIOUS_runs():
    """Resume yang sudah menulis 20 GB harus tampil ~79%, bukan 0%. Bar hanya
    menghitung byte sesi ini, jadi tiap resume terlihat seperti mulai dari nol
    padahal datanya sudah ada di tujuan."""
    lines = P.render_dashboard(_state(
        bytes_base=20 * 1024 ** 3,      # sudah ada di tujuan dari run sebelumnya
        bytes_done=1 * 1024 ** 3,       # sesi ini
        grand_bytes=26 * 1024 ** 3))
    overall = next(l for l in lines if "overall" in l)
    assert "80%" in overall or "81%" in overall, overall
    assert "21.0GB/26.0GB" in overall, overall


def test_rate_and_eta_ignore_work_inherited_from_previous_runs():
    """Kecepatan harus mencerminkan sesi INI. Kalau 20 GB warisan ikut dibagi
    elapsed, angka MB/s jadi fiksi dan ETA-nya ikut ngawur."""
    lines = P.render_dashboard(_state(
        elapsed=1000.0,
        bytes_base=20 * 1024 ** 3,
        bytes_done=1 * 1024 ** 3,
        wire_bytes=1 * 1024 ** 3,
        grand_bytes=26 * 1024 ** 3))
    overall = next(l for l in lines if "overall" in l)
    # 1 GB / 1000 s ~= 1.0 MB/s. Kalau base ikut terhitung -> ~21 MB/s.
    assert "1.0MB/s" in overall, overall


def test_rows_line_also_includes_previous_runs():
    lines = P.render_dashboard(_state(rows_base=20_000_000,
                                      rows_done=1_000_000))
    counters = next(l for l in lines if "in-flight" in l)
    assert "21.00M" in counters, counters


def test_zero_total_bytes_does_not_divide_by_zero():
    lines = P.render_dashboard(_state(grand_bytes=0, bytes_done=0))
    assert any("overall" in l for l in lines)


# --- akuntansi di WriteItem ----------------------------------------------

def test_write_item_carries_both_byte_counts():
    it = P.WriteItem("t", "INSERT ...", 100, None, "pk",
                     src_bytes=9600, wire_bytes=41000)
    assert it.src_bytes == 9600
    assert it.wire_bytes == 41000


def test_writer_reports_bytes_to_callback():
    import queue

    class _Sink:
        def execute(self, sql): pass
        def record_done(self, *a): pass
        def record_done_kv(self, *a): pass

    seen = []
    q = queue.Queue()
    w = P.Writer(_Sink(), q, on_rows=lambda n: None,
                 on_bytes=lambda src, wire: seen.append((src, wire)))
    w.start()
    q.put(P.WriteItem("t", "INSERT ...", 10, None, "pk",
                      src_bytes=960, wire_bytes=4100))
    w.close()
    assert seen == [(960, 4100)]
