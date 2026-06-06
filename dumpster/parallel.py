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


def pk_windows(min_pk, max_pk, batch):
    """Bagi rentang PK [min_pk, max_pk] jadi jendela half-open [lo, hi) selebar
    `batch` nilai. hi selalu eksklusif & menutup max_pk. Bounds None -> []."""
    if min_pk is None or max_pk is None:
        return []
    min_pk, max_pk, batch = int(min_pk), int(max_pk), max(1, int(batch))
    wins = []
    lo = min_pk
    while lo <= max_pk:
        hi = lo + batch
        if hi > max_pk:
            hi = max_pk + 1          # tutup nilai terakhir
        wins.append((lo, hi))
        lo = hi
    return wins
