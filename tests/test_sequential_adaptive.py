# tests/test_sequential_adaptive.py
"""Jalur sekuensial (--workers 1) sama rentannya terhadap timeout seperti jalur
paralel, jadi ia memakai BatchController yang sama."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


class _FakeProgress:
    def __init__(self):
        self.updates = []
        self.started = None

    def start_table(self, name, total, done):
        self.started = (name, total, done)

    def update(self, n):
        self.updates.append(n)

    def finish_table(self):
        pass

    def paused(self):
        pass


class _FakeSink:
    def __init__(self, dest_rows=0):
        self.executed = []
        self.dest_rows = dest_rows

    def count_dest(self, table):
        return self.dest_rows

    def execute(self, sql):
        self.executed.append(sql)


class _AdaptiveClient:
    """Timeout bila LIMIT > `limit`; selain itu melayani baris berurutan."""
    def __init__(self, limit, rows_total):
        self.limit = limit
        self.rows_total = rows_total
        self.limits_seen = []
        self.served = 0

    def query(self, sql):
        import re
        if "information_schema.statistics" in sql:
            return []                       # tanpa PK
        m = re.search(r"LIMIT (\d+)", sql)
        n = int(m.group(1))
        self.limits_seen.append(n)
        if n > self.limit:
            raise D.QueryTimeout(f"LIMIT {n} kebesaran")
        if self.served >= self.rows_total:
            return []
        take = min(n, self.rows_total - self.served)
        rows = [{"id": self.served + i, "v": "x"} for i in range(take)]
        self.served += take
        return rows


COLS = [("id", "bigint"), ("v", "varchar")]


def test_sequential_dump_shrinks_batch_on_timeout_and_finishes():
    client = _AdaptiveClient(limit=250, rows_total=600)
    sink, prog = _FakeSink(), _FakeProgress()

    D.dump_table_data(client, "d", "t", COLS, sink, 1000, prog, src_n=600)

    assert sum(prog.updates) == 600, "semua baris harus tersalin"
    assert client.limits_seen[0] == 1000, "coba batch penuh dulu"
    assert min(client.limits_seen) <= 250, "harus mengecil sampai muat"


def test_sequential_dump_reports_timeout_at_floor():
    """Kalau batch terkecil pun timeout, jangan diam — biarkan naik ke pemanggil
    supaya tabelnya ditunda, bukan dilaporkan selesai."""
    client = _AdaptiveClient(limit=0, rows_total=100)
    sink, prog = _FakeSink(), _FakeProgress()

    with pytest.raises(D.QueryTimeout):
        D.dump_table_data(client, "d", "t", COLS, sink, 1000, prog, src_n=100)
