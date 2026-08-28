# tests/test_span_frontier.py
"""Kursor resume direkonsiliasi dengan ISI TUJUAN, bukan cuma checkpoint.

Checkpoint hanya tahu sejauh mana run YANG MENULIS KURSOR berjalan. Tujuan bisa
memuat jauh lebih banyak: run-run lama mengulang tiap span dari awal dan tak
pernah mencatat apa pun, tapi barisnya tetap masuk. Diukur pada katam_new: 113
juta baris `t2_katam` tersimpan, 0 span tercatat selesai, dan tiap kursor
tertinggal 0,3-2,7 JUTA baris di belakang isi tujuan. Resume dari kursor berarti
menarik ulang ~38 juta baris (±4 jam) yang semuanya dibuang INSERT IGNORE.

Frontier tujuan (tuple PK terbesar di dalam span) adalah titik lanjut yang
benar — TAPI hanya kalau isi span itu betul-betul prefiks tanpa lubang. Itu
dibuktikan, bukan diasumsikan: jumlah baris (lo, frontier] di tujuan harus sama
dengan di sumber. Kalau beda, kursor lama yang dipakai.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D

PK = ["ID", "TAHUN"]
COLS = [("ID", "varchar"), ("TAHUN", "int"), ("v", "varchar")]


# --- span_where: satu pembangun predikat untuk KEDUA sisi -----------------

def test_where_covers_both_bounds():
    w = D.span_where("ID", PK, "b", "d")
    assert w == "WHERE `ID` > 'b' AND `ID` <= 'd'"


def test_open_ended_spans():
    assert D.span_where("ID", PK, None, "d") == "WHERE `ID` <= 'd'"
    assert D.span_where("ID", PK, "b", None) == "WHERE `ID` > 'b'"
    assert D.span_where("ID", PK, None, None) == ""


def test_upto_clamps_on_the_full_pk_tuple():
    """Membandingkan kolom terdepan saja salah kalau banyak baris berbagi
    nilai itu — batasnya harus tuple PK penuh."""
    w = D.span_where("ID", PK, "b", "d", upto={"ID": "c", "TAHUN": 2025},
                     col_types={"ID": "varchar", "TAHUN": "int"})
    assert "(`ID`, `TAHUN`) <= ('c', 2025)" in w


def test_values_are_quoted_safely():
    assert "O''Brien" in D.span_where("ID", PK, "O'Brien", None)


# --- reconcile_span_cursor ------------------------------------------------

class _Sink:
    def __init__(self, frontier=None, count=0, saved=None):
        self._frontier, self._count, self._saved = frontier, count, saved
        self.recorded = []

    def load_cursor(self, table, lo, hi):
        return self._saved

    def span_frontier(self, table, pk_cols, where):
        return dict(self._frontier) if self._frontier else None

    def span_count(self, table, where):
        return self._count

    def record_cursor(self, table, lo, hi, cur):
        self.recorded.append((table, lo, hi, cur))


class _Src:
    def __init__(self, count):
        self.count, self.queries = count, []

    def query(self, sql):
        self.queries.append(sql)
        return [{"c": self.count}]


def _task():
    import parallel as P
    return P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=10, pk_col="ID", pk_cols=PK, lo="b", hi="d")


def test_frontier_is_used_when_source_and_dest_agree():
    sink = _Sink(frontier={"ID": "c9", "TAHUN": 2026}, count=500)
    cur = D.reconcile_span_cursor(_Src(500), "db", sink, _task())
    assert cur == {"ID": "c9", "TAHUN": 2026}


def test_verified_frontier_is_persisted_so_it_is_checked_only_once():
    sink = _Sink(frontier={"ID": "c9", "TAHUN": 2026}, count=500)
    D.reconcile_span_cursor(_Src(500), "db", sink, _task())
    assert sink.recorded == [("t", "b", "d", {"ID": "c9", "TAHUN": 2026})]


def test_a_hole_falls_back_to_the_saved_cursor():
    """Tujuan punya 500 baris tapi sumber punya 900 di rentang yang sama —
    ada yang bolong. Melompat ke frontier akan MELEWATI baris selamanya."""
    saved = {"ID": "b3", "TAHUN": 2025}
    sink = _Sink(frontier={"ID": "c9", "TAHUN": 2026}, count=500, saved=saved)
    assert D.reconcile_span_cursor(_Src(900), "db", sink, _task()) == saved
    assert sink.recorded == [], "frontier tak terbukti -> jangan disimpan"


def test_empty_destination_span_keeps_the_saved_cursor():
    sink = _Sink(frontier=None, saved=None)
    src = _Src(0)
    assert D.reconcile_span_cursor(src, "db", sink, _task()) is None
    assert src.queries == [], "tak ada yang perlu diverifikasi"


def test_steady_state_costs_no_request_at_all():
    """Kalau frontier SAMA dengan kursus tersimpan (keadaan normal setelah
    writer mencatat), tak boleh ada request verifikasi sama sekali."""
    same = {"ID": "c9", "TAHUN": 2026}
    sink = _Sink(frontier=dict(same), count=500, saved=dict(same))
    src = _Src(500)
    assert D.reconcile_span_cursor(src, "db", sink, _task()) == same
    assert src.queries == []
    assert sink.recorded == []


def test_verification_asks_source_about_the_same_range_as_dest():
    sink = _Sink(frontier={"ID": "c9", "TAHUN": 2026}, count=500)
    src = _Src(500)
    D.reconcile_span_cursor(src, "db", sink, _task())
    q = src.queries[0]
    assert "COUNT(*)" in q and "`db`.`t`" in q
    assert "`ID` > 'b'" in q and "`ID` <= 'd'" in q
    assert "(`ID`, `TAHUN`) <= ('c9', 2026)" in q
