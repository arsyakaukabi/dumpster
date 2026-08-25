# tests/test_ddl_cache.py
"""DDL di-cache di tujuan, seperti katalog.

Katalog sudah membuat discovery hemat, tapi DDL tidak ikut: tiap run mengulang
`SHOW CREATE` untuk SETIAP tabel, view, dan rutin. Pada satu run nyata (64 tabel
+ 76 view) itu 140 request lewat Tor = ~116 detik SEBELUM sebaris data diambil,
diulang di setiap resume — walau sumbernya statis dan DDL-nya tak berubah.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


class _Sink:
    def __init__(self, stored=None):
        self.stored = dict(stored or {})
        self.saves = []

    def load_ddl(self):
        return dict(self.stored)

    def save_ddl(self, obj, kind, ddl):
        self.saves.append((obj, kind))
        self.stored[(obj, kind)] = ddl


def test_cache_hit_skips_the_network_entirely():
    sink = _Sink({("t", "TABLE"): "CREATE TABLE `t` (a int)"})
    calls = []

    def fetch():
        calls.append(1)
        return "TIDAK BOLEH DIPANGGIL"

    out = D.ddl_cached(sink, sink.load_ddl(), "t", "TABLE", fetch)
    assert out == "CREATE TABLE `t` (a int)"
    assert calls == [], "cache hit tak boleh menembak endpoint"
    assert sink.saves == []


def test_cache_miss_fetches_then_persists():
    sink = _Sink()
    cache = sink.load_ddl()
    out = D.ddl_cached(sink, cache, "v", "VIEW",
                       lambda: "CREATE VIEW `v` AS SELECT 1")
    assert out == "CREATE VIEW `v` AS SELECT 1"
    assert sink.saves == [("v", "VIEW")]
    # cache in-memory ikut terisi supaya objek yang sama tak diambil dua kali
    assert cache[("v", "VIEW")] == "CREATE VIEW `v` AS SELECT 1"


def test_same_name_different_kind_is_not_confused():
    sink = _Sink({("x", "TABLE"): "CREATE TABLE `x` (a int)"})
    out = D.ddl_cached(sink, sink.load_ddl(), "x", "VIEW",
                       lambda: "CREATE VIEW `x` AS SELECT 1")
    assert out == "CREATE VIEW `x` AS SELECT 1"


def test_fetch_failure_is_not_cached():
    """Kalau pengambilan gagal, jangan simpan apa pun — resume berikutnya harus
    mencoba lagi, bukan mewarisi kegagalan."""
    sink = _Sink()

    def boom():
        raise RuntimeError("timeout")

    try:
        D.ddl_cached(sink, sink.load_ddl(), "t", "TABLE", boom)
    except RuntimeError:
        pass
    assert sink.saves == []
