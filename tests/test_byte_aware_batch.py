# tests/test_byte_aware_batch.py
"""`--batch` menghitung BARIS, tapi yang bikin timeout adalah BYTE.

Satu angka baris yang sama diterapkan ke tabel berkolom 40 byte dan tabel
berkolom 4 KB menghasilkan payload yang berbeda 100x. Ukuran yang benar
diturunkan dari AVG_ROW_LENGTH (tersedia buta lewat information_schema) untuk
tebakan awal, lalu DIKOREKSI dari byte respons nyata (resp_bytes).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


# --- tebakan awal dari AVG_ROW_LENGTH ------------------------------------

def test_rows_for_target_bytes_basic():
    # 1000 B/baris, target 4 MB -> 4000 baris
    assert D.rows_for_target_bytes(1000, 4_000_000,
                                   ceiling=100000, floor=100) == 4000


def test_wide_rows_get_small_batches():
    # 64 KB/baris -> hanya ~61 baris yang muat dalam 4 MB
    assert D.rows_for_target_bytes(65536, 4_000_000,
                                   ceiling=100000, floor=10) == 61


def test_floor_wins_over_target_for_very_wide_rows():
    """Floor mencegah batch patologis 1-2 baris, walau itu berarti melampaui
    target byte. Koreksi byte nyata tetap terikat floor yang sama."""
    assert D.rows_for_target_bytes(65536, 4_000_000,
                                   ceiling=100000, floor=100) == 100


def test_narrow_rows_are_capped_by_ceiling():
    """Ceiling = --batch operator. Jangan pernah melampauinya."""
    assert D.rows_for_target_bytes(8, 4 * 1024 * 1024,
                                   ceiling=20000, floor=100) == 20000


def test_result_never_below_floor():
    assert D.rows_for_target_bytes(10 * 1024 * 1024, 4 * 1024 * 1024,
                                   ceiling=20000, floor=100) == 100


def test_unknown_avg_row_length_falls_back_to_ceiling():
    """AVG_ROW_LENGTH bisa 0/None untuk tabel kosong atau engine tertentu."""
    for bad in (0, None):
        assert D.rows_for_target_bytes(bad, 4 * 1024 * 1024,
                                       ceiling=20000, floor=100) == 20000


# --- koreksi dari byte respons nyata -------------------------------------

def test_controller_resizes_from_measured_bytes_per_row():
    """AVG_ROW_LENGTH itu byte on-disk; JSON dgn nama kolom berulang biasanya
    lebih besar. Ukuran nyata dari respons yang menentukan."""
    c = D.BatchController(20000, minimum=100, target_bytes=4_000_000)
    # 1000 baris -> 2 MB, jadi 2000 B/baris -> ideal = 4_000_000/2000 = 2000
    c.on_success(nrows=1000, nbytes=2_000_000)
    assert c.current() == 2000


def test_measured_resize_respects_ceiling():
    c = D.BatchController(3000, minimum=100, target_bytes=4 * 1024 * 1024)
    c.on_success(nrows=1000, nbytes=100 * 1024)      # 100 B/baris -> ideal besar
    assert c.current() == 3000


def test_measured_resize_respects_floor():
    c = D.BatchController(20000, minimum=100, target_bytes=4 * 1024 * 1024)
    c.on_success(nrows=10, nbytes=40 * 1024 * 1024)  # 4 MB/baris
    assert c.current() == 100


def test_timeout_caps_later_target_sizing():
    """Setelah timeout, jangan langsung melompat balik ke ukuran yang baru saja
    gagal — itu osilasi. Sama seperti ssthresh di congestion control."""
    c = D.BatchController(20000, minimum=100, target_bytes=4 * 1024 * 1024)
    c.on_timeout()                                    # 10000, ssthresh = 10000
    c.on_success(nrows=1000, nbytes=64 * 1024)        # ideal jauh di atas 10000
    assert c.current() <= 10000


def test_streak_growth_still_used_without_target_bytes():
    """Tanpa target_bytes, perilaku AIMD lama harus utuh."""
    c = D.BatchController(10000, minimum=500, grow_after=3)
    c.on_timeout()
    c.on_success(); c.on_success(); c.on_success()
    assert c.current() == 6250


def test_success_without_measurements_does_not_crash():
    c = D.BatchController(10000, target_bytes=4 * 1024 * 1024)
    c.on_success()                       # tanpa nrows/nbytes
    assert c.current() == 10000


def test_wide_table_starting_at_the_byte_floor_can_still_shrink():
    """Tabel LEBAR: 4 MB / avg_row_len besar jatuh ke floor (100 baris). Kalau
    floor tebakan awal = minimum controller, at_floor() langsung True dan
    timeout PERTAMA menggugurkan tabelnya — tanpa pernah mengecilkan apa pun.
    Di log sungguhan: 'timeout ... batch akan dikecilkan' dan 'tabel ditunda'
    tercetak pada detik yang SAMA."""
    start = D.rows_for_target_bytes(45000, 4_000_000, ceiling=40000)
    assert start == 100, "tabel lebar memang mendarat di floor tebakan awal"
    c = D.BatchController(40000, target_bytes=4_000_000, start=start)
    assert not c.at_floor(), "harus masih punya ruang untuk mengecil"
    assert c.on_timeout() < start


def test_controller_can_start_below_ceiling():
    """Tebakan awal per-tabel dari AVG_ROW_LENGTH; ceiling tetap --batch."""
    c = D.BatchController(20000, minimum=100, start=1500)
    assert c.current() == 1500
    assert c.max_batch == 20000


# --- Tarik melaporkan ukuran respons terakhir ----------------------------

class _FakeSec:
    def __init__(self, replies):
        self.replies = list(replies)
        self.proxy_url = None

    def fetch(self, method, url, data=None, headers=None, timeout=60):
        return self.replies.pop(0)

    def new_identity(self):
        pass

    def reset_connection(self):
        pass


def test_tarik_exposes_last_response_size():
    """Sumber kebenaran untuk koreksi byte: ukuran respons NYATA, per klien
    (tiap worker punya Tarik sendiri -> aman lintas thread)."""
    body = '{"rows":[1,2,3]}'
    t = D.Tarik("https://x/tarik", security=_FakeSec([(200, body)]),
                retries=0, retry_wait=0.0)
    t.query("SELECT 1")
    assert t.last_resp_bytes == len(body.encode("utf-8"))


# --- discovery AVG_ROW_LENGTH (satu request, buta) -----------------------

class _AvgClient:
    def __init__(self):
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        return [{"n": "besar", "a": 4096, "d": 40960},
                {"n": "kecil", "a": 40, "d": 400},
                {"n": "kosong", "a": 0, "d": None}]


def test_discover_table_stats_returns_size_and_bytes_in_one_request():
    """avg_row_length -> tebakan batch; data_length -> penyebut progres byte.
    Keduanya dari SATU request information_schema."""
    c = _AvgClient()
    got = D.discover_table_stats(c, "katam")
    assert got == {"besar": (4096, 40960), "kecil": (40, 400),
                   "kosong": (0, 0)}
    assert len(c.queries) == 1, "satu request untuk seluruh tabel"
    assert "information_schema.tables" in c.queries[0]
    assert "katam" in c.queries[0]
