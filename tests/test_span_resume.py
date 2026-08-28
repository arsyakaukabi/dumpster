# tests/test_span_resume.py
"""Span yang terpotong harus lanjut dari posisi terakhir, bukan dari awal.

Gejala yang dilaporkan: run pertama berhenti di 22.7 GB/25.3 GB (89%), run
berikutnya MULAI dari 18.5 GB (73%). Angkanya seolah mundur 4.2 GB.

Dua cacat yang bekerja bersama:

1. `fetch_key_span` selalu mulai `cursor = None`. Checkpoint span (`done_kv`)
   baru ditulis SETELAH seluruh span habis, jadi span yang sedang berjalan saat
   proses berhenti diulang DARI AWAL. Semua barisnya ditarik lagi lewat Tor,
   lalu dibuang oleh INSERT IGNORE. Lane lain tak punya masalah ini: pk_range &
   key_range = satu request per checkpoint, keyset & offset punya resume_after /
   resume_offset. key_span justru lane untuk tabel-tabel TERBESAR.

2. Progres menghitung baris yang DITARIK, bukan yang benar-benar MASUK. Baris
   duplikat dari (1) ikut menambah bytes_done, jadi angka di layar naik melewati
   isi tujuan yang sebenarnya. Run berikutnya menghitung ulang dari
   COUNT(*) x AVG_ROW_LENGTH — jujur, dan karenanya lebih rendah.

Jadi progresnya tak pernah mundur; run pertama yang melar. Selisihnya persis
sebesar data yang ditarik dua kali.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P

COLS = [("ID_DESA", "varchar"), ("TAHUN", "int"), ("v", "varchar")]


def _task(lo, hi, resume_cursor=None):
    return P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=100, pk_col="ID_DESA",
                      pk_cols=["ID_DESA", "TAHUN"], lo=lo, hi=hi,
                      avg_row_len=10, resume_cursor=resume_cursor)


class _Pages:
    def __init__(self, pages):
        self.pages = list(pages)
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        return self.pages.pop(0) if self.pages else []


# --- 1. lanjut dari kursor yang tersimpan --------------------------------

def test_span_resumes_from_the_persisted_cursor():
    """Inti perbaikan: request PERTAMA sudah melewati baris yang sudah ada."""
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d", {"ID_DESA": "b7", "TAHUN": 3}),
                          100))
    assert "(`ID_DESA`, `TAHUN`) > ('b7', 3)" in c.queries[0], c.queries[0]


def test_resumed_span_stays_inside_its_own_territory():
    """Kursor tak boleh melebarkan wilayah worker ini.

    Batas ATAS wajib bertahan — tanpa itu worker ini menyerempet wilayah
    tetangganya. Batas BAWAH-nya kini nilai kursor, bukan `lo` span: kursor
    selalu berada DI DALAM span, jadi batasnya justru lebih ketat, bukan lebih
    longgar. Lihat test_span_sargable.py untuk alasan performanya."""
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d", {"ID_DESA": "b7", "TAHUN": 3}),
                          100))
    assert "`ID_DESA` >= 'b7'" in c.queries[0]      # >= 'b', jadi tetap di dalam
    assert "`ID_DESA` <= 'd'" in c.queries[0]


def test_span_without_a_cursor_still_starts_at_the_beginning():
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "TAHUN`) >" not in c.queries[0]


# --- 2. tiap halaman menitipkan posisinya --------------------------------

def test_each_page_carries_the_cursor_it_ends_at():
    pages = [[{"ID_DESA": "b1", "TAHUN": 1, "v": "x"},
              {"ID_DESA": "b1", "TAHUN": 2, "v": "x"}], []]
    items = list(P.fetch_key_span(_Pages(pages), _task("b", "d"), 100))
    data = [i for i in items if i.nrows]
    assert data[0].cursor == {"ID_DESA": "b1", "TAHUN": 2}
    assert data[0].span == ("b", "d")


def test_completion_marker_carries_the_span_so_the_cursor_can_be_cleared():
    items = list(P.fetch_key_span(_Pages([[]]), _task("b", "d"), 100))
    assert items[-1].done_key == ("b", "d")
    assert items[-1].span == ("b", "d")


# --- 3. writer menyimpan kursor SETELAH datanya masuk --------------------

class _Sink:
    """Sink palsu yang mencatat urutan panggilan — urutannya yang penting."""
    def __init__(self, affected=None):
        self.calls = []
        self.cursors = {}
        self.affected = affected

    def execute(self, sql):
        self.calls.append(("execute", sql[:6]))

    def rowcount(self):
        return self.affected

    def record_cursor(self, table, lo, hi, cur):
        self.calls.append(("cursor", (table, lo, hi)))
        self.cursors[(table, lo, hi)] = cur

    def clear_cursor(self, table, lo, hi):
        self.calls.append(("clear", (table, lo, hi)))
        self.cursors.pop((table, lo, hi), None)

    def record_done_kv(self, table, lo, hi, n):
        self.calls.append(("done_kv", (table, lo, hi)))

    def record_done(self, table, lo, hi, n):
        self.calls.append(("done", (table, lo, hi)))

    def load_cursor(self, table, lo, hi):
        return self.cursors.get((table, lo, hi))


def _drain(sink, items, on_bytes=None, on_rows=None):
    import queue
    q = queue.Queue()
    w = P.Writer(sink, q, on_bytes=on_bytes, on_rows=on_rows)
    w.start()
    for it in items:
        q.put(it)
    w.close()
    if w.error is not None:
        raise w.error
    return w


def test_cursor_is_written_only_after_the_data_lands():
    sink = _Sink()
    item = P.WriteItem("t", "INSERT IGNORE ...", 2,
                       cursor={"ID_DESA": "b1", "TAHUN": 2}, span=("b", "d"))
    _drain(sink, [item])
    assert sink.calls == [("execute", "INSERT"), ("cursor", ("t", "b", "d"))]


def test_finishing_a_span_clears_its_cursor():
    """Kalau tak dibersihkan, kursor basi bertahan; span itu memang dilewati
    lewat done_kv, tapi barisnya jadi sampah yang tumbuh tiap run."""
    sink = _Sink()
    end = P.WriteItem("t", "SELECT 1", 0, ("b", "d"), "kv", span=("b", "d"))
    _drain(sink, [end])
    assert ("clear", ("t", "b", "d")) in sink.calls
    assert sink.calls.index(("done_kv", ("t", "b", "d"))) < \
        sink.calls.index(("clear", ("t", "b", "d")))


def test_lanes_without_a_span_never_touch_the_cursor_table():
    sink = _Sink()
    _drain(sink, [P.WriteItem("t", "INSERT IGNORE ...", 5, (1, 100), "pk")])
    assert not any(c[0] in ("cursor", "clear") for c in sink.calls)


# --- 4. progres = yang tersimpan, bukan yang ditarik ---------------------

def test_progress_counts_rows_actually_stored_not_rows_fetched():
    """Justru selisih yang dilihat operator: 300 baris ditarik ulang, hanya
    100 yang baru. Yang boleh masuk progres cuma yang 100."""
    seen = []
    sink = _Sink(affected=100)
    item = P.WriteItem("t", "INSERT IGNORE ...", 300, src_bytes=3000,
                       wire_bytes=900)
    _drain(sink, [item], on_bytes=lambda s, w: seen.append((s, w)))
    assert seen == [(1000, 900)], "byte SUMBER harus ikut menyusut"


def test_rows_callback_also_reports_stored_rows():
    seen = []
    sink = _Sink(affected=100)
    item = P.WriteItem("t", "INSERT IGNORE ...", 300, src_bytes=3000)
    w = _drain(sink, [item], on_rows=seen.append)
    assert seen == [100]
    assert w.written == 100


def test_wire_bytes_are_never_discounted():
    """Kecepatan unduh mengukur JARINGAN. Byte duplikat tetap lewat kabel, jadi
    tetap dihitung — kalau tidak, resume terlihat lambat padahal tidak."""
    seen = []
    sink = _Sink(affected=0)
    item = P.WriteItem("t", "INSERT IGNORE ...", 300, src_bytes=3000,
                       wire_bytes=900)
    _drain(sink, [item], on_bytes=lambda s, w: seen.append((s, w)))
    assert seen == [(0, 900)]


def test_sink_without_rowcount_falls_back_to_batch_size():
    class _Old:
        def execute(self, sql):
            pass

    seen = []
    _drain(_Old(), [P.WriteItem("t", "INSERT ...", 300, src_bytes=3000)],
           on_bytes=lambda s, w: seen.append(s))
    assert seen == [3000]


def test_marker_rows_do_not_disturb_the_accounting():
    seen = []
    sink = _Sink(affected=1)          # SELECT 1 -> rowcount 1, bukan data
    end = P.WriteItem("t", "SELECT 1", 0, ("b", "d"), "kv", span=("b", "d"))
    _drain(sink, [end], on_bytes=lambda s, w: seen.append(s))
    assert seen == [0]
