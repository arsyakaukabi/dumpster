# tests/test_composite_keyset.py
"""PK komposit tanpa partisi TIDAK boleh jatuh ke lane `keyset`.

`keyset` berpaginasi dengan `WHERE lead > nilai_terakhir`, yang hanya benar
kalau kolom terdepan UNIK. Pada PK komposit itu salah: begitu satu halaman
berakhir di tengah sekelompok baris yang berbagi nilai lead, sisa kelompok itu
DILEWATI selamanya. Lebih buruk lagi saat resume — `MAX(lead)` di tujuan sudah
berada di ujung tabel, jadi `WHERE lead > MAX` tak mengembalikan apa pun dan
tabelnya terlihat SELESAI padahal bolong.

Terukur di `katam_new`.`t3_katam_lahan`: PK (ID_ADMIN,TAHUN,SEA,DSR), 47,7 juta
baris tapi hanya 1.337.857 nilai ID_ADMIN unik — rata-rata 35,7 baris per nilai.
Kurang 458.509 baris, dan angkanya PERSIS SAMA di beberapa run berturut-turut:
bukti bahwa resume-nya mandek, bukan sekadar lambat.

Perbaikannya memakai ulang `key_span` dengan rentang tak terbatas (None, None):
paginasi tuple PK penuh (benar untuk lead tak-unik), batas bawah sargable,
checkpoint kursor per halaman, dan rekonsiliasi frontier yang MENDETEKSI lubang
lalu menjalani ulang tabelnya.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D
import parallel as P


def _meta(pk_cols, types, **kw):
    base = dict(db="d", table="t", pk_cols=pk_cols, col_types=types,
                columns=[(c, types.get(c, "varchar")) for c in pk_cols] +
                        [("v", "varchar")],
                rows=1000, min_pk=None, max_pk=None,
                key_partitions=None, key_bounds=None, avg_row_len=100)
    base.update(kw)
    return base


COMPOSITE = ["ID_ADMIN", "TAHUN", "SEA", "DSR"]
CTYPES = {"ID_ADMIN": "varchar", "TAHUN": "int", "SEA": "int", "DSR": "int"}


def test_composite_pk_without_partitions_becomes_one_unbounded_span():
    plan = P.build_plan([_meta(COMPOSITE, CTYPES)], batch=1000)
    assert len(plan) == 1
    assert plan[0].lane == "key_span"
    assert (plan[0].lo, plan[0].hi) == (None, None)


def test_that_span_carries_the_whole_primary_key():
    """Kalau cuma kolom terdepan yang dibawa, paginasinya sama salahnya."""
    plan = P.build_plan([_meta(COMPOSITE, CTYPES)], batch=1000)
    assert plan[0].pk_cols == COMPOSITE


def test_single_column_pk_stays_on_keyset():
    """PK satu kolom itu unik, jadi keyset memang benar — jangan diubah."""
    plan = P.build_plan([_meta(["KODE"], {"KODE": "varchar"})], batch=1000)
    assert plan[0].lane == "keyset"


def test_enumerated_keys_still_win():
    plan = P.build_plan([_meta(COMPOSITE, CTYPES,
                               key_partitions=["a", "b"], rows=20)], batch=1000)
    assert all(t.lane == "key_range" for t in plan)


def test_sampled_bounds_still_win():
    plan = P.build_plan([_meta(COMPOSITE, CTYPES, key_bounds=["m"])],
                        batch=1000)
    assert [t.lane for t in plan] == ["key_span"] * 2


def test_unbounded_span_paginates_on_the_full_key():
    """Baris yang berbagi nilai lead melewati batas halaman TIDAK boleh hilang
    — inilah baris-baris yang selama ini menguap."""
    class _Rows:
        def __init__(self, total):
            self.total = total

        def query(self, sql):
            import re
            n = int(re.search(r"LIMIT (\d+)", sql).group(1))
            m = re.search(r"\) > \('x', (\d+)\)", sql)
            start = int(m.group(1)) + 1 if m else 0
            take = max(0, min(n, self.total - start))
            return [{"ID_ADMIN": "x", "TAHUN": i, "v": "y"}
                    for i in range(start, start + take)]

    task = P.DumpTask(db="d", table="t", lane="key_span",
                      columns=[("ID_ADMIN", "varchar"), ("TAHUN", "int"),
                               ("v", "varchar")],
                      est_rows=250, pk_col="ID_ADMIN",
                      pk_cols=["ID_ADMIN", "TAHUN"], lo=None, hi=None)
    items = list(P.fetch_key_span(_Rows(250), task, 100))
    assert sum(i.nrows for i in items) == 250


# --- verifikasi frontier tak boleh menjatuhkan run ------------------------

class _Sink:
    def __init__(self):
        self.recorded = []

    def load_cursor(self, t, lo, hi):
        return None

    def span_frontier(self, t, pk, where):
        return {"ID_ADMIN": "z", "TAHUN": 2026}

    def span_count(self, t, where):
        return 100

    def record_cursor(self, t, lo, hi, cur):
        self.recorded.append(cur)


def test_a_failed_verification_falls_back_instead_of_killing_the_run():
    """COUNT(*) pembanding pada tabel 48 juta baris bisa kena timeout gateway.
    Kalau exception-nya lolos, SELURUH run mati di tahap resume."""
    class _Src:
        def query(self, sql):
            raise D.QueryTimeout("HTTP 504")

    task = P.DumpTask(db="d", table="t", lane="key_span",
                      columns=[("ID_ADMIN", "varchar"), ("TAHUN", "int")],
                      est_rows=1, pk_col="ID_ADMIN",
                      pk_cols=["ID_ADMIN", "TAHUN"], lo=None, hi=None)
    sink = _Sink()
    assert D.reconcile_span_cursor(_Src(), "db", sink, task) is None
    assert sink.recorded == [], "frontier tak terbukti -> jangan disimpan"
