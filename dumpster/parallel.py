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
    lane: str                  # "pk_range" | "keyset" | "offset"
    columns: list              # [(name, data_type), ...]
    est_rows: int
    pk_col: str = None         # pk_range & keyset
    pk_cols: list = None       # keyset (composite ok)
    lo: int = None             # pk_range half-open [lo, hi)
    hi: int = None
    resume_after: int = None   # keyset: precomputed MAX(pk) already in dest (None = start from beginning)
    resume_offset: int = 0     # offset: precomputed COUNT(*) already in dest


def build_plan(metas, batch):
    """metas: list of dict {db, table, pk_cols, col_types, columns, rows,
    min_pk, max_pk}. Hasilkan daftar DumpTask, diurutkan est_rows menurun (LPT)
    supaya tabel raksasa mulai duluan & ekor kecil."""
    tasks = []
    for m in metas:
        lane = choose_lane(m["pk_cols"], m["col_types"])
        common = dict(db=m["db"], table=m["table"], lane=lane,
                      columns=m["columns"])
        if lane == "pk_range":
            wins = pk_windows(m["min_pk"], m["max_pk"], batch)
            # est per-window: bagi rata (perkiraan; cuma untuk urutan/progress)
            per = max(1, m["rows"] // max(1, len(wins))) if wins else m["rows"]
            if not wins:                       # tabel kosong -> satu task hampa
                tasks.append(DumpTask(est_rows=0, pk_col=m["pk_cols"][0],
                                      lo=0, hi=0, **common))
            for lo, hi in wins:
                tasks.append(DumpTask(est_rows=per, pk_col=m["pk_cols"][0],
                                      lo=lo, hi=hi, **common))
        elif lane == "keyset":
            tasks.append(DumpTask(est_rows=m["rows"], pk_col=m["pk_cols"][0],
                                  pk_cols=list(m["pk_cols"]), **common))
        else:  # offset
            tasks.append(DumpTask(est_rows=m["rows"], **common))
    tasks.sort(key=lambda t: t.est_rows, reverse=True)
    return tasks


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
    done_key: tuple = None     # (lo, hi) untuk pk_range; None untuk offset/keyset


_SENTINEL = object()


class Writer(threading.Thread):
    """Konsumen tunggal: memiliki SATU koneksi sink, menulis serial, lalu
    mencatat checkpoint (data-dulu-baru-checkpoint). Error pertama disimpan &
    menghentikan penulisan berikutnya."""
    def __init__(self, sink, q, on_rows=None):
        super().__init__(daemon=True)
        self.sink = sink
        self.q = q
        self.on_rows = on_rows or (lambda n: None)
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
                if item.done_key is not None:
                    lo, hi = item.done_key
                    self.sink.record_done(item.table, lo, hi, item.nrows)
                self.written += item.nrows
                self.on_rows(item.nrows)
            except Exception as e:      # noqa: BLE001
                self.error = e
            finally:
                self.q.task_done()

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


def fetch_pk_range(client, task):
    """Satu jendela PK -> satu WriteItem (INSERT IGNORE). Generator (0 atau 1)."""
    cols = _col_list(task.columns)
    sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
           f"WHERE `{task.pk_col}` >= {task.lo} AND `{task.pk_col}` < {task.hi} "
           f"ORDER BY `{task.pk_col}`")
    rows = client.query(sql)
    if not rows:
        # tetap catat jendela kosong sebagai 'done' supaya resume tak mengulang
        yield WriteItem(task.table, "SELECT 1", 0, (task.lo, task.hi))
        return
    vals = _values_clause(rows, task.columns)
    insert = (f"INSERT IGNORE INTO `{task.table}` ({_col_list(task.columns)}) "
              f"VALUES\n{vals}")
    yield WriteItem(task.table, insert, len(rows), (task.lo, task.hi))


def fetch_keyset(client, task, batch):
    """Whole-table keyset sekuensial. Resume dari task.resume_after (precomputed
    MAX(pk) tujuan). Generator menghasilkan WriteItem per batch (done_key None ->
    resume via MAX(pk))."""
    last = task.resume_after
    cols = _col_list(task.columns)
    while True:
        cond = "" if last is None else f"WHERE `{task.pk_col}` > {_lit(last)} "
        sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
               f"{cond}ORDER BY `{task.pk_col}` LIMIT {batch}")
        rows = client.query(sql)
        if not rows:
            return
        vals = _values_clause(rows, task.columns)
        insert = (f"INSERT IGNORE INTO `{task.table}` ({cols}) VALUES\n{vals}")
        yield WriteItem(task.table, insert, len(rows), None)
        last = rows[-1][task.pk_col]


def fetch_offset(client, task, batch):
    """Whole-table OFFSET sekuensial. Resume dari task.resume_offset (precomputed
    COUNT(*) tujuan)."""
    from itertools import count
    D = _fmt()
    n_cols = len(task.columns)
    order = D.order_by_clause(None, n_cols)   # no PK -> positional order
    cols = _col_list(task.columns)
    offset = task.resume_offset
    for _ in count():
        sql = (f"SELECT {cols} FROM `{task.db}`.`{task.table}` "
               f"ORDER BY {order} LIMIT {batch} OFFSET {offset}")
        rows = client.query(sql)
        if not rows:
            return
        vals = _values_clause(rows, task.columns)
        insert = (f"INSERT INTO `{task.table}` ({cols}) VALUES\n{vals}")
        yield WriteItem(task.table, insert, len(rows), None)
        offset += len(rows)


def _lit(v):
    import blind_dump_http as D
    if isinstance(v, (int, float)):
        return str(v)
    return D.sql_lit(v)


# ---------------------------------------------------------------------------
# Per-worker security & pretest
# ---------------------------------------------------------------------------

def pretest_worker(security, real_ip, tries=3, log=None):
    """Pretest anonimitas untuk SATU worker. Coba sampai `tries` kali; pada
    setiap kegagalan, rotasi identitas (circuit baru). Return True bila lolos."""
    log = log or (lambda *a, **k: None)
    for attempt in range(1, tries + 1):
        text, ok = security.selftest_live(reveal_real_ip=False, real_ip=real_ip)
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


def _run_task(client, task, batch):
    """Yield WriteItem untuk satu task sesuai lane-nya."""
    if task.lane == "pk_range":
        yield from fetch_pk_range(client, task)
    elif task.lane == "keyset":
        yield from fetch_keyset(client, task, batch)
    else:
        yield from fetch_offset(client, task, batch)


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
            for item in _run_task(client, task, batch):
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

    # Line 2 — overall bar
    BAR_WIDTH = 15
    pct = 0 if grand_total <= 0 else rows_done / grand_total * 100
    fill = int(pct / 100 * BAR_WIDTH)
    bar = "█" * fill + "░" * (BAR_WIDTH - fill)
    rd_h   = _prog.human_count(rows_done)
    gt_h   = _prog.human_count(grand_total)
    rate_h = _prog.human_count(int(rate))
    overall = (f" overall  {bar}  {rd_h}/{gt_h}  {int(pct)}%"
               f"   {rate_h}/s  ETA {eta}")
    lines.append(overall)

    # Line 3 — counters
    lines.append(f" in-flight {in_flight}   retries {retries}   deferred {deferred}")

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
    if task.lane == "keyset":
        return f"{task.table} (keyset)"
    return f"{task.table} (offset)"


def run_parallel(tasks, *, make_client, sink, nworkers, batch, on_rows,
                 stop_flag, log, dash=None, queue_max=64):
    """Jalankan plan paralel. Return summary dict:
    {written, deferred:[...], fatal:Exception|None, paused:bool}."""
    task_q = queue.Queue()
    for t in tasks:
        task_q.put(t)
    write_q = queue.Queue(maxsize=queue_max)

    writer = Writer(sink, write_q, on_rows=on_rows)
    writer.start()

    ctx = {
        "abort": threading.Event(),
        "fatal": None,
        "deferred": set(),
        "lock": threading.Lock(),
        "stop_flag": stop_flag,
        "log": log,
        "dash": dash,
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
