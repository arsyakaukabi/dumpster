#!/usr/bin/env python3
"""Paralelisme dumpster: perencanaan kerja (murni) + mesin konkurensi.

Perencanaan murni (mudah diuji tanpa Tor/DB): choose_lane, pk_windows,
build_plan, remaining_windows. Mesin konkurensi (Writer, worker_loop,
run_parallel) memakai dependency-injection sehingga bisa diuji dengan fake.
"""
import queue
import threading
from dataclasses import dataclass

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


@dataclass
class DumpTask:
    db: str
    table: str
    lane: str                  # "pk_range" | "key_range" | "keyset" | "offset"
    columns: list              # [(name, data_type), ...]
    est_rows: int
    pk_col: str = None         # pk_range, key_range & keyset
    pk_cols: list = None       # keyset (composite ok)
    lo: int = None             # pk_range half-open [lo, hi)
    hi: int = None
    key_values: list = None    # key_range: potongan nilai kunci (inklusif)
    avg_row_len: int = 0       # AVG_ROW_LENGTH -> tebakan awal ukuran batch
    resume_after: int = None   # keyset: precomputed MAX(pk) already in dest (None = start from beginning)
    resume_offset: int = 0     # offset: precomputed COUNT(*) already in dest
    # key_span: posisi PK terakhir yang SUDAH masuk tujuan untuk span ini.
    # Tanpa ini, span yang terpotong diulang dari awal -- semua barisnya
    # ditarik ulang lewat Tor lalu dibuang INSERT IGNORE.
    resume_cursor: dict = None


def build_plan(metas, batch, target_bytes=None):
    """metas: list of dict {db, table, pk_cols, col_types, columns, rows,
    min_pk, max_pk, key_partitions, avg_row_len}. Hasilkan daftar DumpTask,
    diurutkan est_rows menurun (LPT) supaya tabel raksasa mulai duluan.

    `target_bytes` membuat ukuran partisi ditentukan PER TABEL dari
    AVG_ROW_LENGTH: tabel lebar dapat potongan lebih kecil daripada tabel sempit
    walau --batch sama, karena yang menyebabkan timeout adalah byte."""
    D = _fmt()
    tasks = []
    for m in metas:
        lane = choose_lane(m["pk_cols"], m["col_types"])
        avg = m.get("avg_row_len", 0) or 0
        tbatch = batch
        if target_bytes and avg:
            tbatch = D.rows_for_target_bytes(avg, target_bytes, ceiling=batch)
        common = dict(db=m["db"], table=m["table"], lane=lane,
                      columns=m["columns"], avg_row_len=avg)
        if lane == "pk_range":
            wins = pk_windows(m["min_pk"], m["max_pk"], tbatch)
            # est per-window: bagi rata (perkiraan; cuma untuk urutan/progress)
            per = max(1, m["rows"] // max(1, len(wins))) if wins else m["rows"]
            if not wins:                       # tabel kosong -> satu task hampa
                tasks.append(DumpTask(est_rows=0, pk_col=m["pk_cols"][0],
                                      lo=0, hi=0, **common))
            for lo, hi in wins:
                tasks.append(DumpTask(est_rows=per, pk_col=m["pk_cols"][0],
                                      lo=lo, hi=hi, **common))
        elif lane == "keyset":
            # Naikkan ke key_range bila probe runtime berhasil mengenumerasi
            # nilai kunci: keyset = SATU task per tabel, jadi tabel besar hanya
            # dikerjakan satu worker sementara worker lain kehabisan kerja.
            parts = m.get("key_partitions")
            if parts:
                chunks = partition_keys(parts, m["rows"], tbatch)
                per = max(1, m["rows"] // max(1, len(chunks)))
                kw = dict(common, lane="key_range")
                for ch in chunks:
                    tasks.append(DumpTask(est_rows=per, pk_col=m["pk_cols"][0],
                                          key_values=ch, **kw))
            elif m.get("key_bounds"):
                # Kardinalitas terlalu besar untuk dienumerasi, tapi batas hasil
                # sampling sudah cukup untuk membelah tabel.
                spans = spans_from_boundaries(m["key_bounds"])
                per = max(1, m["rows"] // max(1, len(spans)))
                kw = dict(common, lane="key_span")
                for lo, hi in spans:
                    tasks.append(DumpTask(est_rows=per, pk_col=m["pk_cols"][0],
                                          pk_cols=list(m["pk_cols"]),
                                          lo=lo, hi=hi, **kw))
            elif len(m["pk_cols"]) > 1:
                # PK KOMPOSIT tanpa partisi apa pun. `keyset` berpaginasi
                # dengan `lead > terakhir`, yang cuma benar kalau lead UNIK:
                # begitu satu halaman berakhir di tengah kelompok baris yang
                # berbagi nilai lead, sisa kelompok itu hilang selamanya — dan
                # saat resume `MAX(lead)` sudah di ujung tabel, jadi tabelnya
                # terlihat selesai padahal bolong. Terukur di t3_katam_lahan:
                # 47,7 juta baris / 1,34 juta ID_ADMIN unik, kurang 458.509
                # baris dengan angka yang sama persis tiap run.
                # Satu span tak terbatas memakai jalur key_span: tuple PK
                # penuh, batas bawah sargable, kursor per halaman, dan
                # rekonsiliasi frontier yang mendeteksi lubangnya.
                tasks.append(DumpTask(est_rows=m["rows"],
                                      pk_col=m["pk_cols"][0],
                                      pk_cols=list(m["pk_cols"]),
                                      lo=None, hi=None,
                                      **dict(common, lane="key_span")))
            else:
                tasks.append(DumpTask(est_rows=m["rows"],
                                      pk_col=m["pk_cols"][0],
                                      pk_cols=list(m["pk_cols"]), **common))
        else:  # offset
            tasks.append(DumpTask(est_rows=m["rows"], **common))
    tasks.sort(key=lambda t: t.est_rows, reverse=True)
    return tasks


def partition_keys(values, src_rows, batch):
    """Bagi daftar nilai kunci TERURUT jadi potongan contiguous, masing-masing
    kira-kira `batch` baris.

    `values` = nilai DISTINCT kolom PK terdepan, hasil probe runtime (lihat
    discover_key_partitions). Ukuran potongan diturunkan dari rata-rata baris
    per kunci, bukan dari jumlah worker: yang membatasi adalah besar payload,
    bukan jumlah thread. Kalau satu kunci saja sudah melebihi batch, potongan
    minimal 1 kunci dan sisanya urusan AIMD."""
    values = list(values)
    if not values:
        return []
    rows_per_key = max(1, int(src_rows) // max(1, len(values)))
    per_chunk = max(1, int(batch) // rows_per_key)
    return [values[i:i + per_chunk] for i in range(0, len(values), per_chunk)]


def spans_from_boundaries(boundaries):
    """Nilai batas -> rentang half-open `(lo, hi]`, None = tak terbatas.

    Untuk membelah tabel jadi N bagian kita hanya butuh N-1 nilai batas, bukan
    seluruh nilai kunci — itulah bedanya dengan `key_range` yang mengenumerasi
    semuanya dan mentok pada kardinalitas ratusan ribu.

    Rentang `lo < lead <= hi` membuat baris yang BERBAGI nilai lead selalu
    mendarat di tepat satu span, jadi cakupannya utuh tanpa asumsi keunikan."""
    b = list(boundaries)
    if not b:
        return [(None, None)]
    spans = [(None, b[0])]
    spans += [(b[i], b[i + 1]) for i in range(len(b) - 1)]
    spans.append((b[-1], None))
    return spans


def split_keys(key_values):
    """Belah satu potongan kunci jadi dua. None bila tinggal satu kunci —
    di titik itu timeout bukan lagi soal jumlah kunci."""
    if len(key_values) <= 1:
        return None
    mid = len(key_values) // 2
    return [key_values[:mid], key_values[mid:]]


def split_window(lo, hi):
    """Belah jendela PK half-open [lo,hi) jadi dua bagian setara.

    Untuk lane pk_range, jendela ADALAH satuan checkpoint — jadi 'mengecilkan
    batch' di sini berarti membelah jendela, bukan mengubah LIMIT. Kembalikan
    None bila sudah tak bisa dibelah (lebar <= 1): di titik itu timeout bukan
    lagi soal ukuran payload dan harus dilaporkan apa adanya."""
    lo, hi = int(lo), int(hi)
    if hi - lo <= 1:
        return None
    mid = lo + (hi - lo) // 2
    return [(lo, mid), (mid, hi)]


def remaining_windows(windows, done_set):
    """Buang jendela yang sudah tercatat di checkpoint. done_set: set of
    (lo, hi) tuple sebagaimana disimpan _dumpster_done."""
    done = set(done_set or ())
    return [w for w in windows if w not in done]


def range_key(lo, hi):
    """Kunci stabil untuk satu jendela PK di checkpoint."""
    return (int(lo), int(hi))


def parse_done_rows(rows):
    """rows: iterable of (lo, hi). -> set of (int, int)."""
    return {(int(lo), int(hi)) for lo, hi in rows}


@dataclass
class WriteItem:
    table: str
    insert_sql: str
    nrows: int
    done_key: tuple = None     # (lo, hi) untuk pk_range/key_range; None lainnya
    done_kind: str = "pk"      # "pk" (batas integer) | "kv" (batas nilai kunci)
    # DUA hitungan byte yang berbeda, sengaja tak dicampur:
    #   src_bytes  = perkiraan byte SUMBER (baris x AVG_ROW_LENGTH) -> posisi
    #   wire_bytes = byte JSON NYATA di jaringan -> kecepatan unduh
    src_bytes: int = 0
    wire_bytes: int = 0
    # key_span: posisi PK di akhir halaman ini, dan span pemiliknya. Ditulis
    # writer SETELAH datanya masuk, jadi kursor tak pernah mendahului data.
    cursor: dict = None
    span: tuple = None


_SENTINEL = object()


class Writer(threading.Thread):
    """Konsumen tunggal: memiliki SATU koneksi sink, menulis serial, lalu
    mencatat checkpoint (data-dulu-baru-checkpoint). Error pertama disimpan &
    menghentikan penulisan berikutnya."""
    def __init__(self, sink, q, on_rows=None, on_bytes=None, abort=None):
        super().__init__(daemon=True)
        self.sink = sink
        self.q = q
        # Diset saat penulisan pertama gagal. Tanpa ini, antrean tetap dikuras
        # tanpa menulis: progres membeku, worker terus menembak jaringan untuk
        # data yang dibuang, dan error baru terlihat setelah semuanya selesai —
        # bagi operator tak bisa dibedakan dari hang.
        self.abort = abort
        self.on_rows = on_rows or (lambda n: None)
        self.on_bytes = on_bytes or (lambda src, wire: None)
        self.error = None
        self.written = 0

    def run(self):
        while True:
            item = self.q.get()
            try:
                if item is _SENTINEL:
                    return
                if self.error is not None:
                    continue            # tetap drain antrian, jangan menulis lagi
                self.sink.execute(item.insert_sql)
                stored = self._stored(item)
                if item.cursor is not None:
                    lo, hi = item.span
                    self.sink.record_cursor(item.table, lo, hi, item.cursor)
                if item.done_key is not None:
                    lo, hi = item.done_key
                    if item.done_kind == "kv":
                        self.sink.record_done_kv(item.table, lo, hi, item.nrows)
                    else:
                        self.sink.record_done(item.table, lo, hi, item.nrows)
                    if item.span is not None:
                        self.sink.clear_cursor(item.table, *item.span)
                self.written += stored
                self.on_rows(stored)
                # Byte SUMBER dipotong seukuran yang benar-benar tersimpan;
                # byte KAWAT tidak -- duplikat tetap lewat kabel.
                src = item.src_bytes
                if stored != item.nrows and item.nrows:
                    src = item.src_bytes * stored // item.nrows
                self.on_bytes(src, item.wire_bytes)
            except Exception as e:      # noqa: BLE001
                if self.error is None:
                    self.error = e
                    if self.abort is not None:
                        self.abort.set()
            finally:
                self.q.task_done()

    def _stored(self, item):
        """Baris yang BENAR-BENAR masuk tujuan, bukan yang ditarik.

        INSERT IGNORE membuang duplikat diam-diam. Kalau progres menghitung
        yang ditarik, angkanya melar melewati isi tujuan -- dan run berikutnya,
        yang menghitung ulang dari COUNT(*), terlihat seperti mundur."""
        if not item.nrows:
            return 0
        rc = getattr(self.sink, "rowcount", None)
        if rc is None:
            return item.nrows              # sink lama/tiruan: apa adanya
        n = rc()
        if n is None or not 0 <= n <= item.nrows:
            return item.nrows
        return n

    def close(self):
        self.q.put(_SENTINEL)
        self.join()


# ---------------------------------------------------------------------------
# Per-lane fetch functions
# ---------------------------------------------------------------------------

def _fmt():
    import blind_dump_http as D
    return D


def _values_clause(rows, columns):
    D = _fmt()
    col_names = [c[0] for c in columns]
    col_types = {c[0]: c[1] for c in columns}
    return ",\n".join(
        "(" + ", ".join(D.fmt_value(r[c], col_types[c]) for c in col_names) + ")"
        for r in rows)


def _col_list(columns):
    return ", ".join(f"`{c[0]}`" for c in columns)


def fetch_pk_range(client, task, lo=None, hi=None):
    """Satu jendela PK -> satu WriteItem (INSERT IGNORE).

    Kalau jendela terlalu lebar sampai endpoint timeout, jendela DIBELAH dan
    tiap belahan dicoba sendiri — tiap belahan juga dicatat sendiri di
    _dumpster_done. Konsekuensi resume: kunci jendela induk tak akan cocok lagi,
    jadi jendela itu diambil ulang saat resume; aman karena INSERT IGNORE
    membuatnya idempotent."""
    D = _fmt()
    lo = task.lo if lo is None else lo
    hi = task.hi if hi is None else hi
    cols = _col_list(task.columns)
    sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
           f"WHERE `{task.pk_col}` >= {lo} AND `{task.pk_col}` < {hi} "
           f"ORDER BY `{task.pk_col}`")
    try:
        rows = client.query(sql)
    except D.QueryTimeout:
        halves = split_window(lo, hi)
        if halves is None:
            raise                      # satu nilai PK pun timeout: bukan ukuran
        for a, b in halves:
            yield from fetch_pk_range(client, task, a, b)
        return
    if not rows:
        # tetap catat jendela kosong sebagai 'done' supaya resume tak mengulang
        yield WriteItem(task.table, "SELECT 1", 0, (lo, hi))
        return
    vals = _values_clause(rows, task.columns)
    insert = (f"INSERT IGNORE INTO `{task.table}` ({cols}) VALUES\n{vals}")
    yield WriteItem(task.table, insert, len(rows), (lo, hi), "pk",
                    src_bytes=len(rows) * (task.avg_row_len or 0),
                    wire_bytes=_measured(client) or 0)


def _controller(task, batch, target_bytes):
    """BatchController untuk satu task: ceiling = --batch operator, titik
    awal ditebak dari AVG_ROW_LENGTH tabel ini, lalu dikoreksi dari byte
    respons nyata."""
    D = _fmt()
    start = None
    if target_bytes and task.avg_row_len:
        start = D.rows_for_target_bytes(task.avg_row_len, target_bytes,
                                        ceiling=batch)
    return D.BatchController(batch, target_bytes=target_bytes, start=start)


def _measured(client):
    """Byte respons terakhir dari klien ini (per-worker, aman lintas thread)."""
    return getattr(client, "last_resp_bytes", None)


def fetch_key_range(client, task, batch, keys=None):
    """Satu potongan nilai kunci -> satu WriteItem (INSERT IGNORE).

    Rentang INKLUSIF di kedua ujung karena potongan ini memiliki persis
    kunci-kunci tersebut, apa pun tipenya. Batas dikutip lewat sql_lit sehingga
    varchar/tanggal/desimal aman. Kalau terlalu besar dan endpoint timeout,
    potongan DIBELAH — tiap belahan di-checkpoint sendiri."""
    D = _fmt()
    keys = task.key_values if keys is None else keys
    if not keys:
        return
    lo, hi = keys[0], keys[-1]
    cols = _col_list(task.columns)
    sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
           f"WHERE `{task.pk_col}` >= {D.sql_lit(lo)} "
           f"AND `{task.pk_col}` <= {D.sql_lit(hi)} "
           f"ORDER BY `{task.pk_col}`")
    try:
        rows = client.query(sql)
    except D.QueryTimeout:
        halves = split_keys(keys)
        if halves is None:
            raise                 # satu kunci pun tak muat: bukan soal ukuran
        for half in halves:
            yield from fetch_key_range(client, task, batch, half)
        return
    if not rows:
        yield WriteItem(task.table, "SELECT 1", 0, (lo, hi), "kv")
        return
    vals = _values_clause(rows, task.columns)
    insert = f"INSERT IGNORE INTO `{task.table}` ({cols}) VALUES\n{vals}"
    yield WriteItem(task.table, insert, len(rows), (lo, hi), "kv",
                    src_bytes=len(rows) * (task.avg_row_len or 0),
                    wire_bytes=_measured(client) or 0)


def fetch_key_span(client, task, batch, target_bytes=None):
    """Satu span `(lo, hi]` -> WriteItem per halaman, ditutup satu penanda
    checkpoint.

    Paginasi memakai LIMIT/OFFSET DI DALAM span dan diurutkan pada SELURUH PK.
    Offset-nya terbatas oleh besar span (≈ baris/parts), jadi tak ada biaya
    OFFSET dalam O(N²) seperti lane `offset`. Berbeda dari `keyset`, tak ada
    asumsi bahwa kolom terdepan unik — itulah yang membuat keyset melewatkan
    baris pada PK komposit."""
    D = _fmt()
    cols = _col_list(task.columns)
    order = ", ".join(f"`{c}`" for c in (task.pk_cols or [task.pk_col]))
    pk_cols = task.pk_cols or [task.pk_col]
    col_types = {c[0]: c[1] for c in task.columns}
    ctl = _controller(task, batch, target_bytes)
    # Lanjut dari posisi terakhir yang sudah tercatat (diisi main thread dari
    # _dumpster_cursor). None = span ini memang belum tersentuh.
    cursor = task.resume_cursor
    while True:
        # Kursor tuple PK PENUH, bukan OFFSET. OFFSET memaksa server memindai
        # lalu MEMBUANG `offset` baris tiap halaman (O(N^2) di dalam span).
        #
        # Perbandingan tuple saja TIDAK CUKUP: benar secara logika, tapi tak
        # sargable — optimizer tak bisa memakainya untuk memposisikan indeks,
        # jadi server memindai dari `lo` lalu membuang semuanya sampai lewat
        # kursor. Biayanya sebanding JARAK kursor dari `lo` dan sama sekali tak
        # terpengaruh LIMIT. Karena itu batas bawahnya DIMAJUKAN ke nilai
        # kursor: sudah tersirat oleh tuple (baris yang tuple-nya lebih besar
        # pasti lead-nya >=), jadi cakupan tak berubah — murni petunjuk indeks.
        # Terukur pada 1 juta baris, kursor 90% masuk span, LIMIT 2808:
        # 902.802 entri indeks dibaca -> 2.812.
        cond = []
        if cursor is not None:
            lhs = ", ".join(f"`{c}`" for c in pk_cols)
            rhs = ", ".join(D.fmt_value(cursor[c], col_types.get(c))
                            for c in pk_cols)
            cond.append(f"`{task.pk_col}` >= "
                        f"{D.fmt_value(cursor[task.pk_col], col_types.get(task.pk_col))}")
            cond.append(f"({lhs}) > ({rhs})")
        elif task.lo is not None:
            cond.append(f"`{task.pk_col}` > {D.sql_lit(task.lo)}")
        if task.hi is not None:
            cond.append(f"`{task.pk_col}` <= {D.sql_lit(task.hi)}")
        w = ("WHERE " + " AND ".join(cond) + " ") if cond else ""
        sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
               f"{w}ORDER BY {order} LIMIT {ctl.current()}")
        try:
            rows = client.query(sql)
        except D.QueryTimeout:
            if ctl.at_floor():
                raise
            ctl.on_timeout()
            continue
        ctl.on_success(nrows=len(rows), nbytes=_measured(client))
        if not rows:
            break
        vals = _values_clause(rows, task.columns)
        insert = f"INSERT IGNORE INTO `{task.table}` ({cols}) VALUES\n{vals}"
        cursor = {c: rows[-1][c] for c in pk_cols}
        yield WriteItem(task.table, insert, len(rows), None, "pk",
                        src_bytes=len(rows) * (task.avg_row_len or 0),
                        wire_bytes=_measured(client) or 0,
                        cursor=cursor, span=(task.lo, task.hi))
    # penanda: span selesai -> resume melewatinya utuh, kursornya dibuang
    yield WriteItem(task.table, "SELECT 1", 0, (task.lo, task.hi), "kv",
                    span=(task.lo, task.hi))


def fetch_keyset(client, task, batch, target_bytes=None):
    """Whole-table keyset sekuensial. Resume dari task.resume_after (precomputed
    MAX(pk) tujuan). Generator menghasilkan WriteItem per batch (done_key None ->
    resume via MAX(pk))."""
    D = _fmt()
    ctl = _controller(task, batch, target_bytes)
    last = task.resume_after
    cols = _col_list(task.columns)
    while True:
        cond = "" if last is None else f"WHERE `{task.pk_col}` > {_lit(last)} "
        sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
               f"{cond}ORDER BY `{task.pk_col}` LIMIT {ctl.current()}")
        try:
            rows = client.query(sql)
        except D.QueryTimeout:
            if ctl.at_floor():
                raise
            ctl.on_timeout()
            continue                   # ulangi kursor yang sama, lebih kecil
        ctl.on_success(nrows=len(rows), nbytes=_measured(client))
        if not rows:
            return
        vals = _values_clause(rows, task.columns)
        insert = (f"INSERT IGNORE INTO `{task.table}` ({cols}) VALUES\n{vals}")
        yield WriteItem(task.table, insert, len(rows), None, "pk",
                        src_bytes=len(rows) * (task.avg_row_len or 0),
                        wire_bytes=_measured(client) or 0)
        last = rows[-1][task.pk_col]


def fetch_offset(client, task, batch, target_bytes=None):
    """Whole-table OFFSET sekuensial. Resume dari task.resume_offset (precomputed
    COUNT(*) tujuan)."""
    D = _fmt()
    n_cols = len(task.columns)
    order = D.order_by_clause(None, n_cols)   # no PK -> positional order
    cols = _col_list(task.columns)
    ctl = _controller(task, batch, target_bytes)
    offset = task.resume_offset
    while True:
        sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
               f"ORDER BY {order} LIMIT {ctl.current()} OFFSET {offset}")
        try:
            rows = client.query(sql)
        except D.QueryTimeout:
            if ctl.at_floor():
                raise
            ctl.on_timeout()
            continue                   # ulangi offset yang sama, lebih kecil
        ctl.on_success(nrows=len(rows), nbytes=_measured(client))
        if not rows:
            return
        vals = _values_clause(rows, task.columns)
        insert = (f"INSERT INTO `{task.table}` ({cols}) VALUES\n{vals}")
        yield WriteItem(task.table, insert, len(rows), None, "pk",
                        src_bytes=len(rows) * (task.avg_row_len or 0),
                        wire_bytes=_measured(client) or 0)
        offset += len(rows)


def _lit(v):
    import blind_dump_http as D
    if isinstance(v, (int, float)):
        return str(v)
    return D.sql_lit(v)


# ---------------------------------------------------------------------------
# Per-worker security & pretest
# ---------------------------------------------------------------------------

def pretest_worker(security, real_ip, tries=3, log=None, enabled=True):
    """Pretest anonimitas untuk SATU worker. Coba sampai `tries` kali; pada
    setiap kegagalan, rotasi identitas (circuit baru). Return True bila lolos.

    Mode RINGAN (satu request, bukan tiga): gerbangnya cuma 'benar lewat Tor'
    dan 'IP exit != IP asli', dan check.torproject.org memberi keduanya
    sekaligus. Lihat SecurityLayer.selftest_live(light=...).

    `enabled=False` (dari --no-pretest) melewati gerbang ini sepenuhnya. Dulu
    flag itu hanya melewati pretest GLOBAL sementara gerbang per-worker tetap
    jalan — flag-nya berbohong, dan mode paralel mustahil dijalankan di
    lingkungan tanpa exit anonim sungguhan. Default tetap MENYALA."""
    if not enabled:
        return True
    log = log or (lambda *a, **k: None)
    for attempt in range(1, tries + 1):
        text, ok = security.selftest_live(reveal_real_ip=False, real_ip=real_ip,
                                          light=True)
        if ok:
            return True
        log(f"pretest worker gagal (percobaan {attempt}/{tries})", "!")
        security.new_identity()
    return False


# ---------------------------------------------------------------------------
# Concurrency engine
# ---------------------------------------------------------------------------

class _Abort(Exception):
    """Sinyal abort internal (dipakai di masa depan bila perlu raise)."""
    pass


def _run_task(client, task, batch, target_bytes=None):
    """Yield WriteItem untuk satu task sesuai lane-nya."""
    if task.lane == "pk_range":
        yield from fetch_pk_range(client, task)
    elif task.lane == "key_range":
        yield from fetch_key_range(client, task, batch)
    elif task.lane == "key_span":
        yield from fetch_key_span(client, task, batch, target_bytes)
    elif task.lane == "keyset":
        yield from fetch_keyset(client, task, batch, target_bytes)
    else:
        yield from fetch_offset(client, task, batch, target_bytes)


def worker_loop(wid, make_client, task_q, write_q, batch, ctx):
    """Tarik task sampai habis/abort. Transient gagal -> defer tabel. HTTP
    4xx/5xx (RuntimeError) -> fatal abort. Pause -> stop ambil task baru."""
    dash = ctx.get("dash")
    if dash is not None:
        dash.register_worker(wid)
    client = make_client(wid)
    while not ctx["abort"].is_set():
        if ctx["stop_flag"].get("flag"):
            break
        try:
            task = task_q.get_nowait()
        except queue.Empty:
            break
        if dash is not None:
            dash.set_task(wid, task_label(task))
        try:
            for item in _run_task(client, task, batch,
                                  ctx.get("target_bytes")):
                if ctx["abort"].is_set():
                    break
                write_q.put(item)
        except RuntimeError as e:        # HTTP >= 400: jawaban server nyata = bug
            ctx["fatal"] = ctx["fatal"] or e
            ctx["abort"].set()
        except Exception as e:           # noqa: BLE001 — transient pasca-retry
            with ctx["lock"]:
                ctx["deferred"].add(task.table)
            if dash is not None:
                dash.note_deferred()
            ctx["log"](f"worker {wid}: tabel `{task.table}` ditunda: "
                       f"{type(e).__name__}: {e}", "!")
        finally:
            task_q.task_done()
            if dash is not None:
                dash.set_idle(wid)


# ---------------------------------------------------------------------------
# Dashboard renderer (pure, no ANSI, unit-testable)
# ---------------------------------------------------------------------------

_PHASE_MAP = {
    "NET":     ("⏳", "fetch"),
    "LOCAL":   ("⚙",  "tulis"),
    "RETRY":   ("🔁", "retry"),
    "IDLE":    ("·",  "idle"),
    "PRETEST": ("🔎", "pretest"),
}


def _fmt_mmss(seconds):
    """Format seconds as '2m14s' (or '45s' if < 60)."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m{s % 60:02d}s"


def render_dashboard(state):
    """Pure renderer: take a state dict, return list[str] of lines (no ANSI,
    no trailing newlines). Safe to call from any thread for unit-testing."""
    import progress as _prog

    title    = state["title"]
    nworkers = state["nworkers"]
    elapsed  = state["elapsed"]
    rows_done   = state["rows_done"]
    grand_total = state["grand_total"]
    rate     = state["rate"]
    eta      = state["eta"]
    in_flight = state["in_flight"]
    retries   = state["retries"]
    deferred  = state["deferred"]
    workers   = state["workers"]

    mmss = _fmt_mmss(elapsed)

    # Line 1 — header
    hdr = f"┌ dumpster · {title} · {nworkers} workers ──── {mmss} ┐"
    lines = [hdr]

    # Line 2 — overall bar, dalam BYTE.
    # Baris tak sebanding satu sama lain (bisa beda 100x), jadi persentase
    # berbasis baris menyesatkan dan ETA-nya ikut salah. Total byte sumber
    # sudah diketahui dari DATA_LENGTH saat discovery.
    # `*_base` = pekerjaan yang SUDAH ada di tujuan dari run sebelumnya. Ikut
    # dihitung untuk posisi/persentase, TAPI tidak untuk kecepatan — kalau ikut
    # dibagi elapsed, angka MB/s jadi fiksi dan ETA-nya ngawur.
    bytes_base = state.get("bytes_base", 0) or 0
    rows_base = state.get("rows_base", 0) or 0
    session_bytes = state.get("bytes_done", 0) or 0
    bytes_done = bytes_base + session_bytes
    rows_done = rows_base + rows_done
    grand_bytes = state.get("grand_bytes", 0) or 0
    wire_bytes = state.get("wire_bytes", 0) or 0

    BAR_WIDTH = 15
    pct = 0 if grand_bytes <= 0 else bytes_done / grand_bytes * 100
    fill = int(pct / 100 * BAR_WIDTH)
    bar = "█" * fill + "░" * (BAR_WIDTH - fill)
    # Kecepatan yang ditampilkan = byte NYATA di jaringan (JSON), bukan byte
    # sumber — itulah "kecepatan unduh" yang sebenarnya dialami.
    wire_rate = (wire_bytes / elapsed) if elapsed > 0 else 0.0
    # ETA dari laju byte SUMBER sesi INI (tanpa base), supaya konsisten dengan
    # penyebutnya dan tak terdistorsi oleh warisan run sebelumnya.
    src_rate = (session_bytes / elapsed) if elapsed > 0 else 0.0
    eta_b = (_prog.fmt_eta((grand_bytes - bytes_done) / src_rate)
             if src_rate > 0 and grand_bytes > 0 else eta)
    overall = (f" overall  {bar}  {_prog.human_bytes(bytes_done)}/"
               f"{_prog.human_bytes(grand_bytes)}  {int(pct)}%"
               f"   {_prog.human_bytes(int(wire_rate))}/s wire"
               f"  ETA {eta_b}")
    lines.append(overall)

    # Line 3 — counters + baris sebagai angka SEKUNDER
    lines.append(f" in-flight {in_flight}   retries {retries}   "
                 f"deferred {deferred}   rows {_prog.human_count(rows_done)}"
                 f"/{_prog.human_count(grand_total)}")

    # Separator
    lines.append("─ workers " + "─" * 50)

    # Worker lines — sorted by wid
    for w in sorted(workers, key=lambda x: x["wid"]):
        phase = w["phase"]
        icon, word = _PHASE_MAP.get(phase, ("?", phase.lower()))
        wid       = w["wid"]
        op        = w["op"]
        op_el     = w["op_elapsed"]
        req       = w["req"]
        # Truncate op to 20 chars
        op_trunc = op[:20]
        wline = f" W{wid} {icon} {word:<5} {op_trunc:<20}  {op_el:4.1f}s  req{req:>3}"
        lines.append(wline)

    return lines


# ---------------------------------------------------------------------------
# Task label helper
# ---------------------------------------------------------------------------

def task_label(task):
    """Human-readable label for a DumpTask (for dashboard display)."""
    if task.lane == "pk_range":
        lo_s = f"{task.lo // 1000}k" if task.lo >= 1000 else str(task.lo)
        hi_s = f"{task.hi // 1000}k" if task.hi >= 1000 else str(task.hi)
        return f"{task.table}[{lo_s}:{hi_s}]"
    if task.lane == "key_span":
        lo = "MIN" if task.lo is None else str(task.lo)[:8]
        hi = "MAX" if task.hi is None else str(task.hi)[:8]
        return f"{task.table}({lo}:{hi}]"
    if task.lane == "key_range":
        keys = task.key_values or []
        if not keys:
            return f"{task.table}[]"
        return f"{task.table}[{str(keys[0])[:8]}+{len(keys)}]"
    if task.lane == "keyset":
        return f"{task.table} (keyset)"
    return f"{task.table} (offset)"


def run_parallel(tasks, *, make_client, sink, nworkers, batch, on_rows,
                 stop_flag, log, dash=None, queue_max=64, target_bytes=None,
                 on_bytes=None):
    """Jalankan plan paralel. Return summary dict:
    {written, deferred:[...], fatal:Exception|None, paused:bool}."""
    task_q = queue.Queue()
    for t in tasks:
        task_q.put(t)
    write_q = queue.Queue(maxsize=queue_max)

    abort = threading.Event()
    writer = Writer(sink, write_q, on_rows=on_rows, on_bytes=on_bytes,
                    abort=abort)
    writer.start()

    ctx = {
        "abort": abort,
        "fatal": None,
        "deferred": set(),
        "lock": threading.Lock(),
        "stop_flag": stop_flag,
        "log": log,
        "dash": dash,
        "target_bytes": target_bytes,
    }

    workers = [threading.Thread(
        target=worker_loop, daemon=True,
        args=(i, make_client, task_q, write_q, batch, ctx))
        for i in range(nworkers)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()

    writer.close()       # sentinel + join: drains remaining items

    # writer error (DB write failure) is fatal too
    fatal = ctx["fatal"] or writer.error
    return {
        "written": writer.written,
        "deferred": sorted(ctx["deferred"]),
        "fatal": fatal,
        "paused": bool(stop_flag.get("flag")),
    }
