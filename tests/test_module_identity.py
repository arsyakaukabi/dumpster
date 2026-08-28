# tests/test_module_identity.py
"""`blind_dump_http.py` adalah entry point SEKALIGUS library.

Dijalankan sebagai skrip, modulnya bernama `__main__`. Lalu `parallel.py`
melakukan `import blind_dump_http as D` — FILE YANG SAMA, nama modul berbeda —
sehingga Python memuatnya DUA KALI. Kelas dari dua pemuatan itu beda objek,
jadi `except D.QueryTimeout` di lane fetch TAK PERNAH cocok dengan
`QueryTimeout` yang dilempar `Tarik` milik `__main__`.

Akibatnya seluruh jalur "kecilkan batch lalu ulangi" mati diam-diam di mode
paralel: tiap timeout — soket maupun HTTP 504 — lolos ke handler umum
`worker_loop` dan MENGGUGURKAN tabelnya. Di run `katam` nyata terlihat sebagai
20 worker menunda `t2_katam` pada 504 PERTAMA, satu demi satu, padahal
barisnya sudah dicatat "batch akan dikecilkan".
"""
import importlib
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D
import parallel as P

COLS = [("ID", "varchar"), ("TAHUN", "int"), ("v", "varchar")]


def _task():
    return P.DumpTask(db="d", table="t", lane="key_span", columns=COLS,
                      est_rows=100, pk_col="ID", pk_cols=["ID", "TAHUN"],
                      lo="b", hi="d", avg_row_len=10)


# --- mekanismenya ---------------------------------------------------------

def test_a_foreign_querytimeout_escapes_the_shrink_handler():
    """Inti masalahnya: kelas dengan NAMA sama tapi objek beda tidak
    tertangkap, jadi batch tak pernah dikecilkan dan tabelnya digugurkan."""
    Foreign = type("QueryTimeout", (Exception,), {})

    class _C:
        def query(self, sql):
            raise Foreign("HTTP 504")

    with pytest.raises(Foreign):
        list(P.fetch_key_span(_C(), _task(), 100))


def test_the_native_querytimeout_is_caught_and_shrinks():
    """Kontras: kelas yang benar DIPAKAI untuk mengecilkan batch."""
    seen = []

    class _C:
        def __init__(self):
            self.n = 0

        def query(self, sql):
            import re
            self.n += 1
            seen.append(int(re.search(r"LIMIT (\d+)", sql).group(1)))
            if self.n == 1:
                raise D.QueryTimeout("HTTP 504")
            return []

    list(P.fetch_key_span(_C(), _task(), 1000))
    assert len(seen) == 2, "harus mencoba lagi, bukan menyerah"
    assert seen[1] < seen[0], f"batch harus mengecil: {seen}"


# --- alias yang memperbaikinya -------------------------------------------

def test_alias_registers_the_running_script_under_the_library_name(monkeypatch):
    fake_main = types.ModuleType("__main__")
    fake_main.QueryTimeout = type("QueryTimeout", (Exception,), {})
    monkeypatch.delitem(sys.modules, "blind_dump_http", raising=False)
    D.register_as_library("blind_dump_http", module=fake_main)
    assert sys.modules["blind_dump_http"] is fake_main


def test_alias_never_replaces_a_module_that_is_already_imported(monkeypatch):
    """Saat di-import normal (tes, atau `python -m`), jangan diutak-atik."""
    real = sys.modules["blind_dump_http"]
    D.register_as_library("blind_dump_http",
                          module=types.ModuleType("__main__"))
    assert sys.modules["blind_dump_http"] is real


def test_alias_defaults_to_its_own_module():
    assert D.register_as_library("blind_dump_http") is D


def test_module_calls_the_alias_on_import():
    """Alias harus terpasang saat modul DIMUAT — sebelum main() meng-import
    parallel. Kalau menunggu di dalam blok `if __name__ == '__main__'` di
    bagian bawah file, urutannya tetap benar, tapi harus benar-benar ada."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "dumpster",
                            "blind_dump_http.py"), encoding="utf-8").read()
    assert "register_as_library(" in src
    call = src.index("register_as_library(\"blind_dump_http\")")
    main_import = src.index("import parallel as PL")
    assert call < main_import, "alias harus dipasang SEBELUM parallel di-import"
