# tests/test_catalog_probe.py
"""build_catalog hanya boleh memprobe batas partisi untuk tabel yang MEMANG
membutuhkannya.

Ditemukan saat verifikasi: katalog seed_big_db melaporkan "5 tabel ber-PK
komposit dipartisi paralel" padahal kelima tabel itu ber-PK integer satu kolom
dan berjalan di lane pk_range — nol checkpoint key_range yang tercatat.
Sebabnya build_catalog memanggil choose_lane dengan col_types KOSONG, sehingga
tipe kolom tak terlihat dan semua PK satu-kolom dianggap 'keyset'.

Akibatnya: satu request probe terbuang per tabel, dan laporan ke operator
salah.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


class _Client:
    """Satu request per jenis query; catat mana yang dipanggil."""
    def __init__(self, cols_rows):
        self.cols_rows = cols_rows
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        if "information_schema.columns" in sql:
            return self.cols_rows
        if "avg_row_length" in sql:
            return [{"n": "num", "a": 50, "d": 500},
                    {"n": "txt", "a": 80, "d": 800}]
        if "COUNT(*)" in sql:
            return [{"c": 10}]
        if "index_name = 'PRIMARY'" in sql:
            return [{"n": "ID"}] if "`num`" in sql or "'num'" in sql \
                else [{"n": "KODE"}]
        if "SELECT DISTINCT" in sql:
            return [{"v": "a"}, {"v": "b"}]
        return []


COLS = [{"t": "num", "n": "ID", "d": "bigint"},
        {"t": "num", "n": "val", "d": "varchar"},
        {"t": "txt", "n": "KODE", "d": "varchar"},
        {"t": "txt", "n": "val", "d": "varchar"}]


def test_all_columns_fetched_in_one_request():
    c = _Client(COLS)
    got = D.discover_all_columns(c, "db")
    assert got == {"num": [("ID", "bigint"), ("val", "varchar")],
                   "txt": [("KODE", "varchar"), ("val", "varchar")]}
    assert len(c.queries) == 1


def test_numeric_single_pk_is_not_probed():
    """PK integer satu kolom -> lane pk_range -> batas partisi tak dipakai.
    Memprobenya membuang satu request DAN membuat laporan salah."""
    c = _Client(COLS)
    cat = D.build_catalog(c, "db", ["num"])
    assert cat["num"].key_partitions is None
    assert not any("SELECT DISTINCT" in q for q in c.queries)


def test_varchar_pk_is_probed():
    c = _Client(COLS)
    cat = D.build_catalog(c, "db", ["txt"])
    assert cat["txt"].key_partitions == ["a", "b"]
    assert any("SELECT DISTINCT" in q for q in c.queries)
