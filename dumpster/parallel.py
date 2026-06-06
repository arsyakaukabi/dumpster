#!/usr/bin/env python3
"""Paralelisme dumpster: perencanaan kerja (murni) + mesin konkurensi.

Perencanaan murni (mudah diuji tanpa Tor/DB): choose_lane, pk_windows,
build_plan, remaining_windows. Mesin konkurensi (Writer, worker_loop,
run_parallel) memakai dependency-injection sehingga bisa diuji dengan fake.
"""
import queue
import threading

# DATA_TYPE numerik yang aman dibagi sebagai rentang integer.
PK_NUMERIC_TYPES = {"int", "bigint", "smallint", "tinyint", "mediumint"}


def choose_lane(pk_cols, col_types):
    """Tentukan jalur dump untuk satu tabel.
    - 'pk_range' : PK satu kolom & numerik -> partisi rentang (paralel dalam-tabel)
    - 'keyset'   : PK ada tapi komposit/non-numerik -> keyset sekuensial
    - 'offset'   : tanpa PK -> OFFSET sekuensial
    """
    if not pk_cols:
        return "offset"
    if len(pk_cols) == 1:
        dt = (col_types.get(pk_cols[0], "") or "").lower()
        if dt in PK_NUMERIC_TYPES:
            return "pk_range"
    return "keyset"
