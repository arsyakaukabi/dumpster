# tests/test_catalog.py
"""Discovery mahal dan diulang tiap resume.

Satu run atas 64 tabel menghabiskan ~143 detik SEBELUM sebaris data diambil:
COUNT(*) per tabel, DDL, lalu (sejak lane key_range) satu probe partisi per
tabel ber-PK komposit. Semua itu dibuang saat proses berhenti.

Sumber diasumsikan STATIS, jadi hasil discovery disimpan di database TUJUAN
(`_dumpster_catalog`) dan dipakai ulang: resume langsung menarik data.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


# --- bentuk entri katalog (murni) ----------------------------------------

def test_catalog_entry_roundtrips_through_serialisation():
    entry = D.CatalogEntry(table="t3_climate_norm", src_rows=2263737,
                           avg_row_len=96, data_length=217_000_000,
                           lead_col="ID_ADMIN",
                           key_partitions=["1101012001", "1101012002"])
    row = entry.to_row()
    back = D.CatalogEntry.from_row(row)
    assert back == entry


def test_entry_without_partitions_roundtrips():
    """key_partitions=None berarti 'diprobe, kardinalitas terlalu besar' —
    harus BEDA dari [] supaya tak diprobe ulang tiap resume."""
    e = D.CatalogEntry(table="t", src_rows=10, avg_row_len=5, data_length=50,
                       lead_col="ID", key_partitions=None)
    back = D.CatalogEntry.from_row(e.to_row())
    assert back.key_partitions is None
    assert back == e


def test_row_stores_partitions_as_json():
    e = D.CatalogEntry(table="t", src_rows=1, avg_row_len=1, data_length=1,
                       lead_col="ID", key_partitions=["a", "b"])
    assert json.loads(e.to_row()["keys_json"]) == ["a", "b"]


# --- keputusan pakai-ulang -----------------------------------------------

def _entry(name):
    return D.CatalogEntry(table=name, src_rows=5, avg_row_len=2,
                          data_length=10, lead_col="ID", key_partitions=["a"])


def test_catalog_is_used_when_it_covers_every_table():
    cat = {n: _entry(n) for n in ("a", "b")}
    assert D.catalog_covers(cat, ["a", "b"]) is True


def test_catalog_is_rejected_when_a_table_is_missing():
    """Tabel baru di sumber -> katalog tak lengkap -> discovery ulang penuh,
    daripada diam-diam melewatkan tabel itu."""
    cat = {"a": _entry("a")}
    assert D.catalog_covers(cat, ["a", "b"]) is False


def test_empty_catalog_is_rejected():
    assert D.catalog_covers({}, ["a"]) is False


# --- total byte untuk progres --------------------------------------------

def test_total_source_bytes_sums_data_length():
    cat = {"a": D.CatalogEntry("a", 10, 100, 1000, "ID", None),
           "b": D.CatalogEntry("b", 5, 200, 1000, "ID", None)}
    assert D.total_source_bytes(cat, ["a", "b"]) == 2000


def test_total_source_bytes_ignores_tables_not_being_dumped():
    cat = {"a": D.CatalogEntry("a", 10, 100, 1000, "ID", None),
           "skip": D.CatalogEntry("skip", 5, 200, 9999, "ID", None)}
    assert D.total_source_bytes(cat, ["a"]) == 1000


def test_falls_back_to_rows_times_avg_when_data_length_missing():
    """DATA_LENGTH bisa 0 di engine tertentu; rows x avg_row_len tetap memberi
    penyebut yang masuk akal."""
    cat = {"a": D.CatalogEntry("a", 10, 100, 0, "ID", None)}
    assert D.total_source_bytes(cat, ["a"]) == 1000
