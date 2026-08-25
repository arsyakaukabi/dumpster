# tests/test_catalog_incremental.py
"""Katalog disimpan PER TABEL, dan katalog SEBAGIAN bisa dipakai ulang.

Sebelumnya save_catalog dipanggil sekali setelah seluruh 64 tabel selesai
di-discovery. Kalau proses mati di tengah (bukan Ctrl-C), semua hasil hilang dan
run berikutnya mengulang dari nol — di atas Tor itu hitungan menit.

Menyimpan per tabel saja tidak cukup: catalog_covers menuntut SEMUA tabel ada,
jadi katalog separuh jadi tetap memicu discovery ulang penuh. Keduanya harus
diperbaiki bersama.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


class _Sink:
    def __init__(self):
        self.saves = []          # satu entri per panggilan save_catalog

    def save_catalog(self, entries):
        self.saves.append([e.table for e in entries])


class _Client:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on or set()
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        if "information_schema.columns" in sql:
            return [{"t": n, "n": "KODE", "d": "varchar"}
                    for n in ("a", "b", "c")]
        if "avg_row_length" in sql:
            return [{"n": n, "a": 50, "d": 500} for n in ("a", "b", "c")]
        if "COUNT(*)" in sql:
            for bad in self.fail_on:
                if f"`{bad}`" in sql:
                    raise RuntimeError(f"endpoint error pada {bad}")
            return [{"c": 10}]
        if "index_name = 'PRIMARY'" in sql:
            return [{"n": "KODE"}]
        if "SELECT DISTINCT" in sql:
            return [{"v": "k1"}, {"v": "k2"}]
        return []


def test_each_entry_is_saved_immediately():
    """Satu panggilan save per tabel, bukan satu panggilan di akhir."""
    sink, client = _Sink(), _Client()
    cat, deferred = D.ensure_catalog_entries(
        client, "db", ["a", "b", "c"], sink, key_cap=100)
    assert sink.saves == [["a"], ["b"], ["c"]]
    assert sorted(cat) == ["a", "b", "c"]
    assert deferred == []


def test_only_missing_tables_are_discovered():
    """Katalog sebagian dari run yang terpotong harus dipakai ulang."""
    existing = {"a": D.CatalogEntry("a", 10, 50, 500, "KODE", ["k1"])}
    sink, client = _Sink(), _Client()
    cat, _ = D.ensure_catalog_entries(
        client, "db", ["a", "b", "c"], sink, key_cap=100, existing=existing)
    assert sink.saves == [["b"], ["c"]], "tabel `a` tak boleh di-discovery ulang"
    assert sorted(cat) == ["a", "b", "c"]
    assert cat["a"].key_partitions == ["k1"]


def test_nothing_to_do_when_catalog_is_complete():
    existing = {n: D.CatalogEntry(n, 10, 50, 500, "KODE", ["k1"])
                for n in ("a", "b")}
    sink, client = _Sink(), _Client()
    cat, _ = D.ensure_catalog_entries(
        client, "db", ["a", "b"], sink, key_cap=100, existing=existing)
    assert sink.saves == []
    assert client.queries == [], "tak ada request sama sekali"


def test_work_done_before_a_failure_is_already_persisted():
    """Inti dari perubahan ini: `a` sudah tersimpan sebelum `b` meledak."""
    sink, client = _Sink(), _Client(fail_on={"b"})
    cat, deferred = D.ensure_catalog_entries(
        client, "db", ["a", "b", "c"], sink, key_cap=100)
    assert ["a"] in sink.saves
    assert deferred == ["b"]
    assert sorted(cat) == ["a", "c"], "tabel lain tetap diproses"


# --- menaikkan --key-cap harus otomatis memprobe ulang -------------------

def test_raising_key_cap_reprobes_tables_that_previously_failed():
    """Katalog menyimpan 'tak terenumerasi' beserta cap yang berlaku saat itu.
    Menaikkan --key-cap tanpa memprobe ulang membuat flag-nya tak berefek —
    tabel tetap keyset 1-worker, dan operator harus ingat --rediscover."""
    old = D.CatalogEntry("a", 10, 50, 500, "KODE", None, key_cap=10000)
    assert D.stale_probe(old, 200000) is True


def test_same_key_cap_is_not_reprobed():
    old = D.CatalogEntry("a", 10, 50, 500, "KODE", None, key_cap=200000)
    assert D.stale_probe(old, 200000) is False


def test_lowering_key_cap_does_not_reprobe():
    old = D.CatalogEntry("a", 10, 50, 500, "KODE", None, key_cap=200000)
    assert D.stale_probe(old, 10000) is False


def test_table_with_partitions_is_never_reprobed():
    """Sudah berhasil dipartisi — cap yang lebih tinggi tak mengubah apa pun."""
    ok = D.CatalogEntry("a", 10, 50, 500, "KODE", ["k1"], key_cap=10000)
    assert D.stale_probe(ok, 200000) is False


def test_stale_entries_are_rediscovered_and_resaved():
    existing = {"a": D.CatalogEntry("a", 10, 50, 500, "KODE", None,
                                    key_cap=100)}
    sink, client = _Sink(), _Client()
    cat, _ = D.ensure_catalog_entries(
        client, "db", ["a"], sink, key_cap=100000, existing=existing)
    assert sink.saves == [["a"]], "entri basi harus di-discovery ulang"
    assert cat["a"].key_partitions == ["k1", "k2"]
    assert cat["a"].key_cap == 100000


def test_partial_catalog_is_accepted_for_the_tables_it_covers():
    """catalog_covers dipakai hanya untuk melaporkan jalur cepat; keputusan
    sebenarnya per-tabel."""
    cat = {"a": D.CatalogEntry("a", 1, 1, 1, "K", None)}
    assert D.catalog_covers(cat, ["a"]) is True
    assert D.catalog_covers(cat, ["a", "b"]) is False
