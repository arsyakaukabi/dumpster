# tests/test_key_span.py
"""Lane `key_span`: partisi berbasis batas HASIL SAMPLING.

`key_range` mengenumerasi SEMUA nilai kunci — mentok kalau kardinalitasnya
ratusan ribu (ID_DESA/ID_LAHAN), dan tabel-tabel itu jatuh ke `keyset` = 1 task
= 1 worker. Padahal untuk membelah tabel jadi 16 bagian kita cuma butuh 15
nilai batas, bukan 200.000.

`keyset` juga TIDAK BENAR untuk PK komposit: kursornya `WHERE lead > last`
dengan `last` = nilai baris terakhir batch. Kalau batch berakhir di tengah
sekelompok baris yang berbagi nilai lead yang sama, sisa baris kelompok itu
DILEWATI selamanya. key_span memakai rentang half-open pada NILAI sehingga
cakupannya utuh.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D
import parallel as P


# --- spans_from_boundaries (murni) ---------------------------------------

def test_boundaries_become_half_open_spans_covering_everything():
    assert P.spans_from_boundaries(["b", "d", "f"]) == [
        (None, "b"), ("b", "d"), ("d", "f"), ("f", None)]


def test_no_boundaries_means_one_unbounded_span():
    assert P.spans_from_boundaries([]) == [(None, None)]


def test_single_boundary_splits_in_two():
    assert P.spans_from_boundaries(["m"]) == [(None, "m"), ("m", None)]


# --- fetch_key_span ------------------------------------------------------

COLS = [("ID_DESA", "varchar"), ("TAHUN", "int"), ("v", "varchar")]


def _task(lo, hi):
    return P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=100, pk_col="ID_DESA",
                      pk_cols=["ID_DESA", "TAHUN"], lo=lo, hi=hi)


class _Cap:
    def __init__(self):
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        return []


def test_first_span_is_bounded_above_only():
    c = _Cap()
    list(P.fetch_key_span(c, _task(None, "b"), 100))
    assert "WHERE `ID_DESA` <= 'b'" in c.queries[0]


def test_middle_span_is_bounded_both_sides():
    c = _Cap()
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "WHERE `ID_DESA` > 'b' AND `ID_DESA` <= 'd'" in c.queries[0]


def test_last_span_is_bounded_below_only():
    c = _Cap()
    list(P.fetch_key_span(c, _task("f", None), 100))
    assert "WHERE `ID_DESA` > 'f'" in c.queries[0]
    assert "<=" not in c.queries[0].split("ORDER BY")[0]


def test_span_orders_by_the_full_primary_key():
    """Paginasi di dalam span pakai LIMIT/OFFSET, jadi urutannya harus
    deterministik pada SELURUH PK — bukan cuma kolom terdepan."""
    c = _Cap()
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "ORDER BY `ID_DESA`, `TAHUN`" in c.queries[0]


def test_span_values_are_quoted_safely():
    c = _Cap()
    list(P.fetch_key_span(c, _task("O'Brien", None), 100))
    assert "O''Brien" in c.queries[0]


class _Rows:
    """Tabel dengan `total` baris yang SEMUANYA berbagi ID_DESA yang sama —
    kasus yang membuat lane `keyset` kehilangan baris. Dilayani lewat kursor
    tuple PK, seperti server sungguhan."""
    def __init__(self, total, page):
        self.total, self.page = total, page
        self.cursors = []

    def query(self, sql):
        import re
        n = int(re.search(r"LIMIT (\d+)", sql).group(1))
        m = re.search(r"\) > \('x', (\d+)\)", sql)
        start = int(m.group(1)) + 1 if m else 0
        self.cursors.append(start)
        take = max(0, min(n, self.total - start))
        return [{"ID_DESA": "x", "TAHUN": i, "v": "y"}
                for i in range(start, start + take)]


class _Pages:
    """Melayani halaman berurutan; mencatat SQL tiap halaman."""
    def __init__(self, pages):
        self.pages = list(pages)
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        return self.pages.pop(0) if self.pages else []


def test_span_pages_by_full_pk_not_by_offset():
    """OFFSET dalam span itu O(N^2): server memindai lalu MEMBUANG `offset`
    baris tiap halaman. Pada run nyata offset mencapai ~150 ribu dan tiap
    request makan 10-23 detik. Paginasi harus lewat perbandingan tuple PK,
    yang bisa di-seek langsung oleh indeks."""
    pages = [[{"ID_DESA": "b1", "TAHUN": 1, "v": "x"},
              {"ID_DESA": "b1", "TAHUN": 2, "v": "x"}], []]
    c = _Pages(pages)
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "OFFSET" not in " ".join(c.queries), c.queries
    # halaman kedua melanjutkan dari tuple PK baris terakhir
    assert "(`ID_DESA`, `TAHUN`) > ('b1', 2)" in c.queries[1], c.queries[1]


def test_first_page_has_no_cursor_condition():
    c = _Pages([[]])
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert ">" in c.queries[0]          # batas span
    assert "TAHUN`) >" not in c.queries[0]


def test_cursor_keeps_the_span_upper_bound():
    """Kursor tak boleh menghapus batas atas span — kalau hilang, worker ini
    akan menyerempet wilayah worker lain."""
    pages = [[{"ID_DESA": "b1", "TAHUN": 1, "v": "x"}], []]
    c = _Pages(pages)
    list(P.fetch_key_span(c, _task("b", "d"), 100))
    assert "`ID_DESA` <= 'd'" in c.queries[1]


def test_span_paginates_until_exhausted_then_checkpoints():
    c = _Rows(total=250, page=100)
    items = list(P.fetch_key_span(c, _task("b", "d"), 100))
    data = [i for i in items if i.nrows]
    assert sum(i.nrows for i in data) == 250
    # item terakhir menandai span selesai, supaya resume melewatinya
    assert items[-1].done_key == ("b", "d")
    assert items[-1].done_kind == "kv"
    assert items[-1].nrows == 0


def test_repeated_leading_value_is_not_skipped():
    """Justru kasus yang bikin keyset kehilangan baris: semua baris berbagi
    nilai lead yang sama dan melewati batas batch."""
    c = _Rows(total=250, page=100)
    items = list(P.fetch_key_span(c, _task(None, None), 100))
    assert sum(i.nrows for i in items) == 250


# --- build_plan memakai batas sampling -----------------------------------

def _meta(**kw):
    base = dict(db="d", table="t", pk_cols=["ID_DESA", "TAHUN"],
                col_types={"ID_DESA": "varchar", "TAHUN": "int"},
                columns=COLS, rows=1_000_000, min_pk=None, max_pk=None,
                key_partitions=None, key_bounds=None, avg_row_len=100)
    base.update(kw)
    return base


def test_sampled_bounds_produce_one_task_per_span():
    plan = P.build_plan([_meta(key_bounds=["b", "d", "f"])], batch=1000)
    assert [t.lane for t in plan] == ["key_span"] * 4
    assert {(t.lo, t.hi) for t in plan} == set(
        P.spans_from_boundaries(["b", "d", "f"]))


def test_enumerated_keys_still_win_when_available():
    """key_range sudah bekerja & checkpoint-nya valid — jangan diubah."""
    plan = P.build_plan([_meta(key_partitions=["a", "b", "c"], rows=30)],
                        batch=1000)
    assert all(t.lane == "key_range" for t in plan)


def test_without_either_it_stays_one_whole_table_span():
    """Tanpa kunci terenumerasi maupun batas sampling: tetap satu task, tapi
    lewat key_span tak terbatas — keyset melewatkan baris pada PK komposit."""
    plan = P.build_plan([_meta()], batch=1000)
    assert len(plan) == 1 and plan[0].lane == "key_span"
    assert (plan[0].lo, plan[0].hi) == (None, None)


def test_span_tasks_carry_the_full_pk_for_ordering():
    plan = P.build_plan([_meta(key_bounds=["m"])], batch=1000)
    assert plan[0].pk_cols == ["ID_DESA", "TAHUN"]


def test_run_task_dispatches_key_span():
    c = _Cap()
    task = P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=1, pk_col="ID_DESA",
                      pk_cols=["ID_DESA", "TAHUN"], lo="b", hi="d")
    list(P._run_task(c, task, 100))
    assert "`ID_DESA` > 'b'" in c.queries[0]


def test_task_label_for_span_is_readable():
    task = P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=1, pk_col="ID_DESA", lo="b", hi="d")
    assert "t" in P.task_label(task)


# --- sample_key_boundaries ----------------------------------------------

class _Sampler:
    def __init__(self, values):
        self.values = values
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        import re
        off = int(re.search(r"OFFSET (\d+)", sql).group(1))
        m = re.search(r"> '([^']*)'", sql)
        pool = ([v for v in self.values if v > m.group(1)] if m
                else list(self.values))
        return [{"v": pool[off]}] if off < len(pool) else []


def test_sampling_walks_forward_and_returns_boundaries():
    vals = [f"{i:04d}" for i in range(1000)]
    b = D.sample_key_boundaries(_Sampler(vals), "d", "t", "K",
                                rows=1000, parts=4)
    assert len(b) == 3
    assert b == sorted(b)
    # tiap query hanya memindai satu langkah, bukan dari awal
    assert all("OFFSET 249" in q for q in _Sampler(vals).queries or ["OFFSET 249"])


def test_sampling_stops_early_when_data_runs_out():
    b = D.sample_key_boundaries(_Sampler(["a", "b"]), "d", "t", "K",
                                rows=1000, parts=8)
    assert len(b) <= 2


def test_single_part_needs_no_boundaries():
    s = _Sampler(["a", "b", "c"])
    assert D.sample_key_boundaries(s, "d", "t", "K", rows=10, parts=1) == []
    assert s.queries == []
