# tests/test_key_range.py
"""Lane `key_range`: memparalelkan tabel ber-PK komposit / non-numerik.

Sebelumnya semua PK selain 'satu kolom numerik' jatuh ke lane `keyset` = SATU
task per tabel = SATU worker per tabel. Dengan 64 tabel dan 20 worker, antrian
habis dalam hitungan menit lalu worker MATI (bukan menganggur), dan sisa dump
dikerjakan segelintir worker.

Batasnya: kita BUTA terhadap target. Batas partisi harus ditemukan saat runtime
lewat endpoint saja, tanpa asumsi tipe kolom, dan harus mundur dengan aman kalau
kardinalitasnya terlalu besar untuk dienumerasi.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D
import parallel as P


# --- partition_keys (murni) ----------------------------------------------

def test_chunks_sized_so_each_task_is_about_one_batch():
    values = [f"k{i:04d}" for i in range(1000)]
    # 10 baris per key, batch 100 -> 10 key per chunk -> 100 chunk
    chunks = P.partition_keys(values, src_rows=10000, batch=100)
    assert len(chunks) == 100
    assert all(len(c) == 10 for c in chunks)


def test_chunks_cover_every_key_exactly_once_in_order():
    values = [f"k{i}" for i in range(37)]
    chunks = P.partition_keys(values, src_rows=370, batch=100)
    flat = [v for c in chunks for v in c]
    assert flat == values


def test_dense_keys_still_give_at_least_one_key_per_chunk():
    """Kalau satu key saja sudah melebihi batch, chunk minimal tetap 1 key —
    pemecahan lebih lanjut jadi urusan AIMD."""
    values = [f"k{i}" for i in range(5)]
    chunks = P.partition_keys(values, src_rows=1_000_000, batch=10)
    assert len(chunks) == 5
    assert all(len(c) == 1 for c in chunks)


def test_empty_value_list_gives_no_chunks():
    assert P.partition_keys([], src_rows=0, batch=100) == []


# --- discovery batas partisi (buta, satu request, terbatas) --------------

class _DistinctClient:
    def __init__(self, values, cap_hit=False):
        self.values = values
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        import re
        lim = int(re.search(r"LIMIT (\d+)", sql).group(1))
        return [{"v": v} for v in self.values[:lim]]


def test_discovers_distinct_keys_in_one_bounded_request():
    c = _DistinctClient([f"k{i}" for i in range(50)])
    vals = D.discover_key_partitions(c, "db", "t", "ID_ADMIN", cap=1000)
    assert vals == [f"k{i}" for i in range(50)]
    assert len(c.queries) == 1
    q = c.queries[0]
    assert "DISTINCT" in q and "ORDER BY" in q
    assert "LIMIT 1001" in q, "minta cap+1 untuk mendeteksi luapan"


def test_returns_none_when_cardinality_exceeds_cap():
    """Terlalu banyak nilai berbeda untuk dienumerasi -> mundur ke keyset.
    Dikembalikan None supaya pemanggil bisa MELAPORKAN penurunan ini."""
    c = _DistinctClient([f"k{i}" for i in range(500)])
    assert D.discover_key_partitions(c, "db", "t", "ID", cap=100) is None


# --- fetch_key_range -----------------------------------------------------

COLS = [("ID_ADMIN", "varchar"), ("v", "varchar")]


def _kr_task(keys):
    return P.DumpTask(db="d", table="t", lane="key_range", columns=COLS,
                      est_rows=len(keys) * 10, pk_col="ID_ADMIN",
                      key_values=list(keys))


class _KeyClient:
    def __init__(self, timeout_above=None):
        self.timeout_above = timeout_above
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        import re
        m = re.search(r">= '([^']*)' AND `ID_ADMIN` <= '([^']*)'", sql)
        lo, hi = m.group(1), m.group(2)
        span = int(hi[1:]) - int(lo[1:]) + 1
        if self.timeout_above is not None and span > self.timeout_above:
            raise D.QueryTimeout(f"span {span} kebesaran")
        return [{"ID_ADMIN": lo, "v": "x"}]


def test_key_range_query_is_bounded_and_quoted():
    c = _KeyClient()
    list(P.fetch_key_range(c, _kr_task(["k1", "k2", "k3"]), batch=1000))
    q = c.queries[0]
    assert "`ID_ADMIN` >= 'k1' AND `ID_ADMIN` <= 'k3'" in q
    assert "ORDER BY `ID_ADMIN`" in q
    assert "INSERT IGNORE" not in q          # itu di sisi tulis, bukan select


def test_key_range_escapes_quotes_in_values():
    """Nilai kunci sembarang; jangan pernah menyambung string mentah."""
    c = _KeyClient()
    task = _kr_task(["k1", "k2"])
    task.key_values = ["O'Brien", "Zed"]
    c2 = type("C", (), {"queries": [], "query": lambda self, sql: (
        self.queries.append(sql), [{"ID_ADMIN": "O'Brien", "v": "x"}])[1]})()
    list(P.fetch_key_range(c2, task, batch=1000))
    assert "O''Brien" in c2.queries[0]


def test_key_range_splits_on_timeout():
    c = _KeyClient(timeout_above=2)
    keys = [f"k{i}" for i in range(1, 9)]       # k1..k8
    items = list(P.fetch_key_range(c, _kr_task(keys), batch=1000))
    # 8 -> 4 -> 2 : empat potongan selebar 2 kunci
    assert len(items) == 4
    assert all(it.done_kind == "kv" for it in items)


def test_single_key_that_still_times_out_is_reported():
    c = _KeyClient(timeout_above=0)
    with pytest.raises(D.QueryTimeout):
        list(P.fetch_key_range(c, _kr_task(["k1"]), batch=1000))


def test_key_range_checkpoint_uses_first_and_last_key():
    c = _KeyClient()
    items = list(P.fetch_key_range(c, _kr_task(["k1", "k2", "k3"]), batch=1000))
    assert items[0].done_key == ("k1", "k3")


# --- checkpoint: batas nilai butuh jalur sendiri -------------------------

import queue


class _Sink:
    def __init__(self):
        self.executed, self.done, self.done_kv = [], [], []

    def execute(self, sql):
        self.executed.append(sql)

    def record_done(self, table, lo, hi, n):
        self.done.append((table, lo, hi, n))

    def record_done_kv(self, table, lo, hi, n):
        self.done_kv.append((table, lo, hi, n))


def test_writer_routes_value_bounds_to_the_kv_checkpoint():
    """_dumpster_done menyimpan lo/hi sebagai BIGINT — batas varchar tak muat.
    Batas nilai punya tabel sendiri, jadi resume keduanya tetap benar."""
    q = queue.Queue()
    sink = _Sink()
    w = P.Writer(sink, q)
    w.start()
    q.put(P.WriteItem("t", "INSERT INTO t ...", 3, (0, 10), "pk"))
    q.put(P.WriteItem("t", "INSERT INTO t ...", 2, ("a", "z"), "kv"))
    w.close()
    assert sink.done == [("t", 0, 10, 3)]
    assert sink.done_kv == [("t", "a", "z", 2)]
    assert w.error is None


# --- build_plan menaikkan keyset -> key_range bila probe berhasil --------

def _meta(**kw):
    base = dict(db="d", table="t", pk_cols=["ID", "TAHUN"],
                col_types={"ID": "varchar", "TAHUN": "int"},
                columns=[("ID", "varchar"), ("TAHUN", "int")],
                rows=1000, min_pk=None, max_pk=None)
    base.update(kw)
    return base


def test_composite_pk_with_partitions_becomes_many_key_range_tasks():
    metas = [_meta(key_partitions=[f"k{i}" for i in range(100)], rows=1000)]
    plan = P.build_plan(metas, batch=100)
    assert len(plan) > 1, "inilah paralelisme yang hilang selama ini"
    assert all(t.lane == "key_range" for t in plan)
    assert [v for t in plan for v in t.key_values] == [f"k{i}" for i in range(100)]


def test_composite_pk_without_partitions_stays_one_whole_table_task():
    """Kardinalitas terlalu besar untuk dienumerasi -> tetap SATU task.

    Lane-nya `key_span` tak terbatas, bukan `keyset`: keyset berpaginasi dengan
    `lead > terakhir` dan MELEWATKAN baris pada PK komposit yang lead-nya tak
    unik. Lihat test_composite_keyset.py."""
    plan = P.build_plan([_meta(key_partitions=None)], batch=100)
    assert len(plan) == 1
    assert plan[0].lane == "key_span"
    assert (plan[0].lo, plan[0].hi) == (None, None)


def test_plan_sizes_chunks_per_table_from_avg_row_length():
    """Tabel lebar dapat potongan lebih kecil daripada tabel sempit, walau
    --batch operator sama. Itu inti byte-aware: yang timeout adalah byte."""
    wide = _meta(table="wide", avg_row_len=4000, rows=1000,
                 key_partitions=[f"k{i}" for i in range(100)])
    narrow = _meta(table="narrow", avg_row_len=40, rows=1000,
                   key_partitions=[f"k{i}" for i in range(100)])
    plan = P.build_plan([wide, narrow], batch=100000,
                        target_bytes=400_000)
    n_wide = len([t for t in plan if t.table == "wide"])
    n_narrow = len([t for t in plan if t.table == "narrow"])
    assert n_wide > n_narrow, (n_wide, n_narrow)


def test_run_task_dispatches_key_range():
    c = _KeyClient()
    task = _kr_task(["k1", "k2"])
    items = list(P._run_task(c, task, batch=1000))
    assert len(items) == 1
    assert "`ID_ADMIN` >= 'k1'" in c.queries[0]


def test_task_label_shows_key_range_span():
    task = _kr_task(["k1", "k2", "k3"])
    label = P.task_label(task)
    assert "t" in label and "k1" in label
