# tests/test_adaptive_batch.py
"""Target asing tak bisa disuruh mengompresi, jadi ukuran payload dikendalikan
dari SISI KITA: mengecil cepat saat timeout, tumbuh pelan saat lancar (AIMD).

Untuk lane pk_range jendela [lo,hi) adalah satuan checkpoint, jadi 'mengecil'
berarti MEMBELAH jendela — tiap belahan dicatat sendiri di _dumpster_done.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D
import parallel as P


# --- BatchController (murni) ---------------------------------------------

def test_starts_at_configured_batch():
    assert D.BatchController(10000).current() == 10000


def test_timeout_halves_batch():
    c = D.BatchController(10000)
    assert c.on_timeout() == 5000
    assert c.current() == 5000
    assert c.on_timeout() == 2500


def test_shrink_stops_at_minimum():
    c = D.BatchController(1000, minimum=500)
    c.on_timeout()                      # 500
    assert c.on_timeout() == 500        # tidak turun lagi
    assert c.current() == 500


def test_grows_back_only_after_sustained_success():
    c = D.BatchController(10000, minimum=500, grow_after=3)
    c.on_timeout()                      # 5000
    c.on_success()
    c.on_success()
    assert c.current() == 5000, "dua sukses belum cukup"
    c.on_success()
    assert c.current() == 6250          # 5000 * 1.25


def test_growth_never_exceeds_configured_batch():
    c = D.BatchController(1000, minimum=500, grow_after=1)
    for _ in range(50):
        c.on_success()
    assert c.current() == 1000


def test_timeout_resets_success_streak():
    c = D.BatchController(10000, minimum=500, grow_after=3)
    c.on_timeout()                      # 5000
    c.on_success()
    c.on_success()
    c.on_timeout()                      # 2500, streak hangus
    c.on_success()
    c.on_success()
    assert c.current() == 2500


# --- split_window (murni) ------------------------------------------------

def test_split_window_halves_range():
    assert P.split_window(0, 10) == [(0, 5), (5, 10)]


def test_split_window_odd_range():
    assert P.split_window(10, 21) == [(10, 15), (15, 21)]


def test_split_window_minimum_splittable():
    assert P.split_window(0, 2) == [(0, 1), (1, 2)]


def test_single_value_window_cannot_split():
    assert P.split_window(0, 1) is None
    assert P.split_window(5, 5) is None


# --- fetch_pk_range: belah jendela saat timeout --------------------------

class _TimeoutWideClient:
    """Timeout untuk jendela lebih lebar dari `limit`; sukses bila cukup sempit."""
    def __init__(self, limit):
        self.limit = limit
        self.widths = []

    def query(self, sql):
        import re
        m = re.search(r">= (\d+) AND `\w+` < (\d+)", sql)
        lo, hi = int(m.group(1)), int(m.group(2))
        self.widths.append(hi - lo)
        if hi - lo > self.limit:
            raise D.QueryTimeout(f"terlalu lebar: {hi - lo}")
        return [{"id": lo, "v": "x"}]


def _pk_task(lo, hi):
    return P.DumpTask(db="d", table="t", lane="pk_range",
                      columns=[("id", "bigint"), ("v", "varchar")],
                      est_rows=100, pk_col="id", lo=lo, hi=hi)


def test_pk_range_splits_window_on_timeout():
    client = _TimeoutWideClient(limit=25)
    items = list(P.fetch_pk_range(client, _pk_task(0, 100)))
    # 100 -> 50 -> 25 : empat jendela selebar 25 yang akhirnya berhasil
    assert [it.done_key for it in items] == [(0, 25), (25, 50), (50, 75), (75, 100)]
    assert client.widths[0] == 100, "coba lebar penuh dulu"


def test_each_split_window_is_checkpointed_separately():
    """Resume harus bisa melewati belahan yang sudah selesai."""
    client = _TimeoutWideClient(limit=50)
    items = list(P.fetch_pk_range(client, _pk_task(0, 100)))
    assert all(it.done_key is not None for it in items)
    assert len(items) == 2


def test_unsplittable_window_propagates_timeout():
    """Satu nilai PK tunggal yang tetap timeout = masalah nyata, jangan ditelan."""
    client = _TimeoutWideClient(limit=0)
    with pytest.raises(D.QueryTimeout):
        list(P.fetch_pk_range(client, _pk_task(0, 1)))


# --- fetch_keyset / fetch_offset: kecilkan LIMIT saat timeout ------------

class _TimeoutBigLimitClient:
    def __init__(self, limit, rows_total):
        self.limit = limit
        self.rows_total = rows_total
        self.limits_seen = []
        self.served = 0

    def query(self, sql):
        import re
        n = int(re.search(r"LIMIT (\d+)", sql).group(1))
        self.limits_seen.append(n)
        if n > self.limit:
            raise D.QueryTimeout(f"LIMIT {n} kebesaran")
        if self.served >= self.rows_total:
            return []
        take = min(n, self.rows_total - self.served)
        rows = [{"id": self.served + i, "v": "x"} for i in range(take)]
        self.served += take
        return rows


def test_keyset_shrinks_limit_on_timeout_and_completes():
    client = _TimeoutBigLimitClient(limit=250, rows_total=500)
    task = P.DumpTask(db="d", table="t", lane="keyset",
                      columns=[("id", "bigint"), ("v", "varchar")],
                      est_rows=500, pk_col="id", pk_cols=["id"])
    items = list(P.fetch_keyset(client, task, batch=1000))
    assert sum(it.nrows for it in items) == 500
    assert client.limits_seen[0] == 1000
    assert min(client.limits_seen) <= 250


def test_offset_shrinks_limit_on_timeout_and_completes():
    client = _TimeoutBigLimitClient(limit=250, rows_total=400)
    task = P.DumpTask(db="d", table="t", lane="offset",
                      columns=[("id", "bigint"), ("v", "varchar")],
                      est_rows=400)
    items = list(P.fetch_offset(client, task, batch=1000))
    assert sum(it.nrows for it in items) == 400
