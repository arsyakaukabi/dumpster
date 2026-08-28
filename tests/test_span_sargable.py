# tests/test_span_sargable.py
"""Batas bawah span harus MAJU mengikuti kursor.

Perbandingan tuple `(a,b,c,d) > (...)` itu benar secara logika tapi TIDAK
sargable: optimizer tak bisa memakainya untuk memposisikan indeks. Kalau batas
bawah span tetap dipatok di `lo`, server memindai dari awal span lalu membuang
semua baris sampai lewat kursor — biayanya sebanding JARAK kursor dari `lo`,
dan sama sekali tak dipengaruhi LIMIT.

Terukur di MariaDB 10.11, tabel 1 juta baris, PK (ID_LAHAN,TAHUN,SEA,DSR),
kursor 90% masuk ke dalam span, LIMIT 2808:

    lo dipatok di awal span : Handler_read_next = 902.802
    lo dimajukan ke kursor  : Handler_read_next =   2.812   (321x lebih sedikit)

Di run `katam` nyata gejalanya: LIMIT dikecilkan 16x (2808 -> 175) sementara
latensi TIDAK bergerak sama sekali (~61 detik, mentok di batas gateway 60s),
sehingga tiap halaman berakhir HTTP 504 dan tak ada data yang masuk.

`lead >= kursor` secara logika SUDAH tersirat oleh perbandingan tuple (baris
yang tuple-nya lebih besar pasti lead-nya >=), jadi ini murni petunjuk untuk
optimizer — cakupan datanya tak berubah sedikit pun.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P

COLS = [("ID", "varchar"), ("TAHUN", "int"), ("v", "varchar")]


def _task(lo, hi, cur=None):
    return P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=100, pk_col="ID", pk_cols=["ID", "TAHUN"],
                      lo=lo, hi=hi, avg_row_len=10, resume_cursor=cur)


class _Pages:
    def __init__(self, pages):
        self.pages, self.queries = list(pages), []

    def query(self, sql):
        self.queries.append(sql)
        return self.pages.pop(0) if self.pages else []


CUR = {"ID": "b7", "TAHUN": 3}


def test_lower_bound_moves_to_the_cursor():
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d", CUR), 100))
    assert "`ID` >= 'b7'" in c.queries[0], c.queries[0]


def test_the_stale_span_start_is_gone():
    """Justru baris yang membuat server memindai 900 ribu entri indeks."""
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d", CUR), 100))
    assert "`ID` > 'b'" not in c.queries[0], c.queries[0]


def test_the_tuple_comparison_is_still_there():
    """`>= 'b7'` saja akan MENGULANG baris yang lead-nya sama dengan kursor.
    Tuple-nya yang memutus ikatan itu — dua-duanya wajib ada."""
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d", CUR), 100))
    assert "(`ID`, `TAHUN`) > ('b7', 3)" in c.queries[0]


def test_upper_bound_is_never_dropped():
    """Kalau hilang, worker ini menyerempet wilayah worker lain."""
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d", CUR), 100))
    assert "`ID` <= 'd'" in c.queries[0]


def test_first_span_with_a_cursor_has_no_phantom_lower_bound():
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task(None, "d", CUR), 100))
    assert "`ID` >= 'b7'" in c.queries[0]
    assert "`ID` > " not in c.queries[0]


def test_last_span_with_a_cursor_keeps_only_the_cursor_bound():
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", None, CUR), 100))
    assert "`ID` >= 'b7'" in c.queries[0]
    assert "<=" not in c.queries[0].split("ORDER BY")[0]


def test_without_a_cursor_the_span_start_is_used_as_before():
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "`ID` > 'b'" in c.queries[0]
    assert ">=" not in c.queries[0].split("ORDER BY")[0]


def test_pages_after_the_first_also_advance_their_lower_bound():
    """Bukan cuma halaman resume — TIAP halaman harus memajukan batasnya,
    kalau tidak biaya pindainya tumbuh terus di dalam span."""
    pages = [[{"ID": "b1", "TAHUN": 1, "v": "x"},
              {"ID": "c5", "TAHUN": 9, "v": "x"}], []]
    c = _Pages(pages)
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "`ID` >= 'c5'" in c.queries[1], c.queries[1]
    assert "`ID` > 'b'" not in c.queries[1]


class _Rows:
    """Semua baris berbagi lead yang sama — kasus yang membuktikan `>=` tak
    boleh menggantikan perbandingan tuple."""
    def __init__(self, total):
        self.total = total

    def query(self, sql):
        import re
        n = int(re.search(r"LIMIT (\d+)", sql).group(1))
        m = re.search(r"\) > \('x', (\d+)\)", sql)
        start = int(m.group(1)) + 1 if m else 0
        take = max(0, min(n, self.total - start))
        return [{"ID": "x", "TAHUN": i, "v": "y"}
                for i in range(start, start + take)]


def test_coverage_is_unchanged_when_every_row_shares_one_lead_value():
    items = list(P.fetch_key_span(_Rows(250), _task(None, None), 100))
    assert sum(i.nrows for i in items) == 250
