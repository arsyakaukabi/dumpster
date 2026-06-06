# Dumpster Parallel Workers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add bounded, opt-in parallelism (`--workers N`) to the dumpster so the network-bound dump phase runs many anonymized requests concurrently, with a single serialized DB writer and crash-safe resume.

**Architecture:** Discovery stays sequential and produces a static task list. Three per-table lanes decide parallelism: PK-range partitioning (parallel within table), sequential keyset (whole table), and OFFSET (whole table). `N` fetch-only worker threads — each with its own `SecurityLayer`/Tor circuit and its own anonymity pretest — pull tasks and push parsed INSERTs onto a bounded queue; **one** writer thread owns the single MariaDB connection, commits, and records a `_dumpster_done` checkpoint. Security is ON by default (opt-out `--no-secure`); `--workers > 1` is blocked unless a real remote transport (Tor/proxy) is active.

**Tech Stack:** Python 3 stdlib `threading`/`queue`, `urllib`/PySocks + `curl_cffi` (existing `security.py`), `pymysql` (existing `MariaDBSink`), FastAPI/uvicorn (existing `service/app.py`), `pytest`.

---

## Background & Design Decisions (locked via grilling session)

- **Bottleneck** is network (Tor RTT/request), not local DB writes → parallelize fetch only, keep writes single-threaded.
- **Server must serve concurrently.** `service/app.py` routes are `async def` calling blocking `pymysql` → they serialize on the event loop. Convert to sync `def` so FastAPI threadpools them.
- **Three lanes**, decided per table, never assuming a PK exists:
  1. **`pk_range`** — single numeric PK → split PK value-space into `batch`-sized half-open windows `[lo, hi)`; parallel within table; idempotent via `INSERT IGNORE` + `_dumpster_done` checkpoint.
  2. **`keyset`** — PK exists but composite/non-numeric → one whole-table task, sequential `WHERE pk > last` (O(N)); resume from `MAX(pk)` in dest.
  3. **`offset`** — no PK → one whole-table task, sequential `LIMIT/OFFSET` (O(N²) accepted); resume from `COUNT(*)` in dest (today's behavior).
- **One `SecurityLayer` per worker** (independent session/cookie/UA/circuit). `rotate-every` and jitter are per-worker.
- **Pretest per worker** at spawn against `check.torproject.org`, `ipinfo.io`, `tls.browserleaks.com`; real IP captured **once** globally and passed in (`reveal_real_ip=False`); light recheck on rotation; ≤3 retries with new identity then abort all.
- **Security ON by default** (opt-out `--no-secure`); `--workers > 1` blocked without remote transport; warn when `> 8`.
- **Single writer thread + bounded queue** (backpressure). Checkpoint written data-first-then-checkpoint; crash window closed by `INSERT IGNORE` idempotency.
- **Lifecycle:** pause drains in-flight + writer then exits 130; transient failures (post-retry) defer the table; HTTP 4xx/5xx aborts all (exit 1). Progress is a global aggregate owned by the writer. `ReqLog.record()` gets a lock.

## File Structure

| File | Responsibility | Action |
|------|----------------|--------|
| `service/app.py` | Endpoint; make routes sync so they run in a threadpool | Modify |
| `dumpster/parallel.py` | **New.** Pure planning (`choose_lane`, `pk_windows`, `DumpTask`, `build_plan`, `remaining_windows`) + concurrency engine (`Writer`, `worker_loop`, `run_parallel`) | Create |
| `dumpster/blind_dump_http.py` | CLI, discovery, `Tarik`, `MariaDBSink`; wire in parallel engine, `_dumpster_*` exclusion, `ReqLog` lock, per-worker security/pretest | Modify |
| `dumpster/security.py` | `selftest_live(real_ip=...)` so per-worker pretest compares against a passed real IP instead of re-revealing | Modify |
| `tests/test_parallel_plan.py` | **New.** Unit tests for pure planning functions | Create |
| `tests/test_parallel_engine.py` | **New.** Engine tests with fake client/sink (no Tor/DB) | Create |
| `tests/test_reqlog.py` | **New.** `ReqLog` thread-safety | Create |
| `tests/test_service_sync.py` | **New.** Assert service routes are not coroutines | Create |

**Run tests from the repo root** (`.../dumpster`). Tests import modules via `sys.path.insert(..., "dumpster")` exactly like `tests/test_order_by.py`.

---

## Phase 0 — Server concurrency (prerequisite)

### Task 1: Make service routes synchronous

**Files:**
- Modify: `service/app.py` (the `tarik`, `inspect`, `health` route functions)
- Test: `tests/test_service_sync.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_service_sync.py
import os, sys, inspect
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))


def _load_app():
    import importlib
    import app as A
    importlib.reload(A)
    return A


def test_routes_are_not_coroutines():
    """async def + blocking pymysql serializes on the event loop. Routes MUST
    be plain functions so FastAPI runs them in its threadpool (real concurrency)."""
    A = _load_app()
    for name in ("tarik", "inspect", "health"):
        fn = getattr(A, name)
        assert not inspect.iscoroutinefunction(fn), f"{name} must be sync def"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_service_sync.py -v`
Expected: FAIL — `tarik`/`inspect` are coroutine functions. (If `pymysql`/`fastapi` import errors occur, install them first: `pip install --break-system-packages pymysql fastapi`.)

- [ ] **Step 3: Convert the routes to sync `def`**

In `service/app.py`, change the three route handlers. The body stays identical; only `async def` → `def` and remove `await` on `request.body()` by reading it synchronously.

For `/inspect` and `/tarik` the handlers currently call `await request.body()`. In a sync route you cannot await; read the raw body from the ASGI scope via Starlette's sync helper by switching to a `bytes` param. Replace the handlers with:

```python
@app.api_route("/inspect", methods=["GET", "POST"])
def inspect(request: Request):
    """Echo PERSIS apa yang server terima dari klien (IP + semua header)."""
    body = _read_body_sync(request)
    return {
        "client_ip": client_ip(request),
        "peer_ip": request.client.host if request.client else None,
        "method": request.method,
        "headers": dict(request.headers),
        "body": body,
        "server_time": datetime.datetime.now().isoformat(),
    }
```

```python
@app.post("/tarik")
def tarik(request: Request):
    raw = _read_body_sync(request).encode("utf-8")
    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"body bukan JSON valid: {e}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body harus berupa objek JSON")
    kunci = body.get("kunci")
    sql = body.get("sql")
    if kunci not in SUPPORTED_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"kunci '{kunci}' tidak dikenal. didukung: {sorted(SUPPORTED_MODES)}")
    if not isinstance(sql, str) or not sql.strip():
        raise HTTPException(status_code=400, detail="field 'sql' kosong/invalid")
    try:
        result = run_query(sql)
    except pymysql.MySQLError as e:
        code = e.args[0] if e.args else 0
        msg = e.args[1] if len(e.args) > 1 else str(e)
        raise HTTPException(status_code=400,
                            detail={"db_error_code": code, "message": msg})
    return JSONResponse(content=result)
```

```python
@app.get("/health")
def health():
    try:
        conn = pymysql.connect(**DB_CONF)
        conn.close()
        return {"status": "ok", "db": DB_CONF["database"]}
    except pymysql.MySQLError as e:
        raise HTTPException(status_code=503, detail=str(e))
```

Add this helper near the top of `service/app.py` (after imports). It reads the body synchronously from the cached value the middleware already populated, falling back to draining the receive channel:

```python
import anyio


def _read_body_sync(request: Request) -> str:
    """Body sebagai str di route SINKRON. Middleware (_CachedRequest) sudah
    membaca body lebih dulu, jadi await di sini aman dijalankan via anyio."""
    return anyio.from_thread.run(request.body).decode("utf-8", "replace")
```

> Note: the logging middleware in Task-untouched `app.py` already calls `await request.body()`, so the body is cached on the request; `_read_body_sync` just retrieves it without re-reading the network. `anyio` ships with Starlette.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_service_sync.py -v`
Expected: PASS

- [ ] **Step 5: Manual concurrency verification**

Run the service and confirm two slow queries overlap (run from repo root, requires the source MariaDB up):

```bash
cd service && PORT=8011 python3 app.py >/tmp/svc.log 2>&1 &
sleep 4
time curl -sk 'https://127.0.0.1:8011/tarik' --data-raw '{"kunci":"direct","sql":"SELECT SLEEP(2)"}' >/dev/null &
time curl -sk 'https://127.0.0.1:8011/tarik' --data-raw '{"kunci":"direct","sql":"SELECT SLEEP(2)"}' >/dev/null &
wait
PID=$(ss -ltnp 2>/dev/null | grep ':8011' | grep -oP 'pid=\K[0-9]+' | head -1); [ -n "$PID" ] && kill "$PID"
```
Expected: total wall-clock ≈ 2s (overlap), not ≈ 4s (serialized).

- [ ] **Step 6: Verify source `max_connections`**

Run: `mysql -h127.0.0.1 -uadmin -padmin -e "SHOW VARIABLES LIKE 'max_connections'"`
Expected: a value comfortably above your planned `--workers` (default MariaDB is 151). If you intend `--workers 50`, ensure headroom. Document the requirement; do not change server config in this task.

- [ ] **Step 7: Commit**

```bash
git add service/app.py tests/test_service_sync.py
git commit -m "feat(service): make /tarik /inspect /health sync so FastAPI threadpools them"
```

---

## Phase 1 — Pure planning units (`dumpster/parallel.py`)

### Task 2: `choose_lane()`

**Files:**
- Create: `dumpster/parallel.py`
- Test: `tests/test_parallel_plan.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_parallel_plan.py
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P

NUMERIC = {"int", "bigint", "smallint", "tinyint", "mediumint"}


def test_choose_lane():
    # single numeric PK -> pk_range
    assert P.choose_lane(["id"], {"id": "bigint"}) == "pk_range"
    assert P.choose_lane(["id"], {"id": "int"}) == "pk_range"
    # single non-numeric PK -> keyset
    assert P.choose_lane(["uuid"], {"uuid": "char"}) == "keyset"
    # composite PK -> keyset
    assert P.choose_lane(["a", "b"], {"a": "int", "b": "int"}) == "keyset"
    # no PK -> offset
    assert P.choose_lane([], {"x": "int"}) == "offset"
    assert P.choose_lane(None, {"x": "int"}) == "offset"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_choose_lane -v`
Expected: FAIL — `No module named 'parallel'`.

- [ ] **Step 3: Create `dumpster/parallel.py` with `choose_lane`**

```python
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_choose_lane -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_plan.py
git commit -m "feat(parallel): choose_lane() — three-lane table classification"
```

### Task 3: `pk_windows()`

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_plan.py`

- [ ] **Step 1: Write the failing test**

```python
def test_pk_windows():
    # [10, 35) with batch 10 -> [10,20),[20,30),[30,35)
    assert P.pk_windows(10, 34, 10) == [(10, 20), (20, 30), (30, 35)]
    # exact multiple: [0, 20) batch 10 -> [0,10),[10,20)
    assert P.pk_windows(0, 19, 10) == [(0, 10), (10, 20)]
    # single value
    assert P.pk_windows(5, 5, 10) == [(5, 6)]
    # min == max+? guard: empty/None bounds -> []
    assert P.pk_windows(None, None, 10) == []
    # hi is exclusive and always covers max
    wins = P.pk_windows(0, 99, 25)
    assert wins[0] == (0, 25) and wins[-1] == (75, 100)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_pk_windows -v`
Expected: FAIL — `module 'parallel' has no attribute 'pk_windows'`.

- [ ] **Step 3: Add `pk_windows` to `dumpster/parallel.py`**

```python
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_pk_windows -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_plan.py
git commit -m "feat(parallel): pk_windows() — half-open PK value-range partitioning"
```

### Task 4: `DumpTask` + `build_plan()`

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_plan.py`

- [ ] **Step 1: Write the failing test**

```python
def _meta(table, pk_cols, col_types, rows, lane=None, mn=None, mx=None):
    return {
        "db": "d", "table": table, "pk_cols": pk_cols, "col_types": col_types,
        "columns": [(c, col_types[c]) for c in col_types],
        "rows": rows, "min_pk": mn, "max_pk": mx,
    }


def test_build_plan_lanes_and_order():
    metas = [
        _meta("small_off", [], {"x": "int"}, 50),                     # offset
        _meta("comp", ["a", "b"], {"a": "int", "b": "int"}, 9000),    # keyset
        _meta("big", ["id"], {"id": "bigint"}, 100000, mn=1, mx=100000),  # pk_range
    ]
    tasks = P.build_plan(metas, batch=25000)
    # pk_range table -> 4 window tasks; others -> 1 task each => 6 total
    assert len(tasks) == 6
    lanes = {(t.table, t.lane) for t in tasks}
    assert ("small_off", "offset") in lanes
    assert ("comp", "keyset") in lanes
    assert ("big", "pk_range") in lanes
    # LPT: first task is the largest est_rows
    assert tasks[0].est_rows == max(t.est_rows for t in tasks)
    # pk_range windows carry lo/hi; whole-table tasks don't
    big = [t for t in tasks if t.lane == "pk_range"]
    assert {(t.lo, t.hi) for t in big} == {(1, 25001), (25001, 50001),
                                           (50001, 75001), (75001, 100001)}
    assert big[0].pk_col == "id"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_build_plan_lanes_and_order -v`
Expected: FAIL — `module 'parallel' has no attribute 'build_plan'`.

- [ ] **Step 3: Add `DumpTask` + `build_plan` to `dumpster/parallel.py`**

```python
from dataclasses import dataclass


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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_build_plan_lanes_and_order -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_plan.py
git commit -m "feat(parallel): DumpTask + build_plan() with LPT ordering"
```

### Task 5: `remaining_windows()` (resume filter)

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_plan.py`

- [ ] **Step 1: Write the failing test**

```python
def test_remaining_windows():
    wins = [(0, 10), (10, 20), (20, 30)]
    done = {(10, 20)}
    assert P.remaining_windows(wins, done) == [(0, 10), (20, 30)]
    assert P.remaining_windows(wins, set()) == wins
    assert P.remaining_windows(wins, {(0, 10), (10, 20), (20, 30)}) == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_remaining_windows -v`
Expected: FAIL — `module 'parallel' has no attribute 'remaining_windows'`.

- [ ] **Step 3: Add `remaining_windows` to `dumpster/parallel.py`**

```python
def remaining_windows(windows, done_set):
    """Buang jendela yang sudah tercatat di checkpoint. done_set: set of
    (lo, hi) tuple sebagaimana disimpan _dumpster_done."""
    done = set(done_set or ())
    return [w for w in windows if w not in done]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_remaining_windows -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_plan.py
git commit -m "feat(parallel): remaining_windows() resume filter"
```

---

## Phase 2 — Checkpoint & exclusion (`blind_dump_http.py`)

### Task 6: Exclude `_dumpster_*` from discovery

**Files:**
- Modify: `dumpster/blind_dump_http.py` (`discover_tables`, near line 460)
- Test: `tests/test_parallel_plan.py` (pure helper)

- [ ] **Step 1: Write the failing test**

```python
def test_is_bookkeeping_table():
    import blind_dump_http as D
    assert D.is_bookkeeping("_dumpster_done") is True
    assert D.is_bookkeeping("_dumpster_anything") is True
    assert D.is_bookkeeping("users") is False
    assert D.is_bookkeeping("dumpster_x") is False  # must start with _dumpster
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_is_bookkeeping_table -v`
Expected: FAIL — `module 'blind_dump_http' has no attribute 'is_bookkeeping'`.

- [ ] **Step 3: Add `is_bookkeeping` and apply it in `discover_tables`**

Add the helper near `SYSTEM_SCHEMAS` (around line 268 in `dumpster/blind_dump_http.py`):

```python
BOOKKEEPING_PREFIX = "_dumpster"


def is_bookkeeping(table_name):
    """Tabel state milik dumpster sendiri (checkpoint) — jangan di-discover/dump."""
    return str(table_name).startswith(BOOKKEEPING_PREFIX)
```

In `discover_tables`, filter the result list. Replace:

```python
    res = [(r["n"], r["tt"]) for r in rows]
```
with:
```python
    res = [(r["n"], r["tt"]) for r in rows if not is_bookkeeping(r["n"])]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_is_bookkeeping_table -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/blind_dump_http.py tests/test_parallel_plan.py
git commit -m "feat(dumpster): exclude _dumpster_* bookkeeping tables from discovery"
```

### Task 7: `MariaDBSink` checkpoint + resume helpers

**Files:**
- Modify: `dumpster/blind_dump_http.py` (`MariaDBSink`, lines ~600-626)
- Test: integration verification (requires dest MariaDB) + a pure round-trip on the range-encoding helper

- [ ] **Step 1: Add range-encoding helpers + a unit test**

Add to `dumpster/parallel.py`:

```python
def range_key(lo, hi):
    """Kunci stabil untuk satu jendela PK di checkpoint."""
    return (int(lo), int(hi))


def parse_done_rows(rows):
    """rows: iterable of (lo, hi). -> set of (int, int)."""
    return {(int(lo), int(hi)) for lo, hi in rows}
```

Test in `tests/test_parallel_plan.py`:

```python
def test_range_key_and_parse():
    assert P.range_key(5, 15) == (5, 15)
    assert P.parse_done_rows([(0, 10), ("10", "20")]) == {(0, 10), (10, 20)}
```

- [ ] **Step 2: Run test to verify it fails, then passes**

Run: `python3 -m pytest tests/test_parallel_plan.py::test_range_key_and_parse -v`
Expected: FAIL (attrs missing) → add the two functions → PASS.

- [ ] **Step 3: Extend `MariaDBSink` with checkpoint + resume methods**

Add these methods to `MariaDBSink` in `dumpster/blind_dump_http.py` (after `count_dest`, around line 621):

```python
    def ensure_checkpoint(self):
        """Tabel bookkeeping per-DB tujuan. Dipanggil setelah USE <db>."""
        self.cur.execute(
            "CREATE TABLE IF NOT EXISTS `_dumpster_done` ("
            " tbl VARCHAR(255) NOT NULL,"
            " lo BIGINT NOT NULL,"
            " hi BIGINT NOT NULL,"
            " n  BIGINT NOT NULL,"
            " ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " PRIMARY KEY (tbl, lo, hi)) ENGINE=InnoDB")

    def record_done(self, table, lo, hi, n):
        """Catat satu jendela PK selesai (dipanggil writer SETELAH data commit)."""
        self.cur.execute(
            "INSERT IGNORE INTO `_dumpster_done` (tbl, lo, hi, n) "
            "VALUES (%s, %s, %s, %s)", (table, int(lo), int(hi), int(n)))

    def load_done(self, table):
        """Set of (lo, hi) jendela yang sudah tercatat untuk satu tabel."""
        self.cur.execute(
            "SELECT lo, hi FROM `_dumpster_done` WHERE tbl=%s", (table,))
        return {(int(lo), int(hi)) for lo, hi in self.cur.fetchall()}

    def max_pk(self, table, pk_col):
        """MAX(pk) di tujuan untuk resume keyset; None bila kosong."""
        self.cur.execute(f"SELECT MAX(`{pk_col}`) FROM `{table}`")
        v = self.cur.fetchone()[0]
        return v
```

Also call `ensure_checkpoint()` right after `ensure_database()` in `main()` (wired in Task 15).

- [ ] **Step 4: Integration verification (dest MariaDB required)**

```bash
cd dumpster && python3 -c "
import blind_dump_http as D
conf = dict(host='127.0.0.1', port=3306, user='admin', password='admin', charset='utf8mb4')
s = D.MariaDBSink(conf)
s.ensure_database('dumpster_ckpt_test', fresh=True)
s.ensure_checkpoint()
s.record_done('t', 0, 10, 10)
s.record_done('t', 10, 20, 10)
s.record_done('t', 0, 10, 10)   # idempotent (INSERT IGNORE)
print('done set:', sorted(s.load_done('t')))
assert s.load_done('t') == {(0,10),(10,20)}
s.execute('DROP DATABASE dumpster_ckpt_test')
s.finish()
print('OK')
"
```
Expected: `done set: [(0, 10), (10, 20)]` then `OK`.

- [ ] **Step 5: Commit**

```bash
git add dumpster/blind_dump_http.py dumpster/parallel.py tests/test_parallel_plan.py
git commit -m "feat(dumpster): _dumpster_done checkpoint table + resume helpers (load_done/max_pk)"
```

---

## Phase 3 — Concurrency engine (`dumpster/parallel.py`)

### Task 8: `ReqLog` thread-safety

**Files:**
- Modify: `dumpster/blind_dump_http.py` (`ReqLog`, lines ~72-107)
- Test: `tests/test_reqlog.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_reqlog.py
import os, sys, threading
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


def test_reqlog_concurrent_record_counts_exactly():
    rl = D.ReqLog(path=None)          # no file, just counter + last
    n_threads, per = 16, 200

    def worker():
        for _ in range(per):
            rl.record("POST", "u", b"{}", status=200, latency=0.0,
                      response="x", error=None, phase="NET")

    ts = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert rl.n == n_threads * per, rl.n
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_reqlog.py -v`
Expected: FAIL intermittently — `self.n += 1` is not atomic under threads (lost updates → `rl.n < 3200`). (May pass by luck; run a few times: `for i in 1 2 3; do python3 -m pytest tests/test_reqlog.py -q; done`.)

- [ ] **Step 3: Add a lock to `ReqLog`**

In `dumpster/blind_dump_http.py`, edit `ReqLog.__init__` to add a lock:

```python
    def __init__(self, path=None, max_resp=100_000):
        self.path = path
        self.max_resp = max_resp           # 0 = tanpa batas
        self.n = 0
        self.last = None
        self._lock = threading.Lock()
        self._fh = open(path, "a", encoding="utf-8") if path else None
```

Wrap the body of `record` in the lock:

```python
    def record(self, method, url, payload, status=None, latency=None,
               response=None, error=None, phase=None):
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "replace")
        with self._lock:
            self.n += 1
            rec = {
                "ts": datetime.datetime.now().isoformat(timespec="milliseconds"),
                "n": self.n, "method": method, "url": url, "status": status,
                "latency_s": round(latency, 3) if latency is not None else None,
                "phase": phase, "payload": payload,
                "response": self._trunc(response), "error": error,
            }
            self.last = rec
            if self._fh:
                self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                self._fh.flush()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `for i in 1 2 3; do python3 -m pytest tests/test_reqlog.py -q; done`
Expected: PASS all three runs.

- [ ] **Step 5: Commit**

```bash
git add dumpster/blind_dump_http.py tests/test_reqlog.py
git commit -m "fix(dumpster): make ReqLog.record() thread-safe (lock around counter+write)"
```

### Task 9: `Writer` thread

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_engine.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_parallel_engine.py
import os, sys, queue
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P


class FakeSink:
    def __init__(self):
        self.executed = []
        self.done = []
    def execute(self, sql):
        self.executed.append(sql)
    def record_done(self, table, lo, hi, n):
        self.done.append((table, lo, hi, n))


def test_writer_writes_then_checkpoints_and_counts():
    q = queue.Queue()
    sink = FakeSink()
    progress = {"n": 0}
    w = P.Writer(sink, q, on_rows=lambda k: progress.__setitem__("n", progress["n"] + k))
    w.start()
    # WriteItem: (table, insert_sql, nrows, done_key) ; done_key None -> no checkpoint
    q.put(P.WriteItem("t", "INSERT INTO `t` ...", 3, (0, 10)))
    q.put(P.WriteItem("t", "INSERT INTO `t` ...", 2, None))
    w.close()                      # sends sentinel, joins
    assert len(sink.executed) == 2
    assert sink.done == [("t", 0, 10, 3)]      # only the keyed item checkpointed
    assert progress["n"] == 5
    assert w.error is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_writer_writes_then_checkpoints_and_counts -v`
Expected: FAIL — `module 'parallel' has no attribute 'Writer'`.

- [ ] **Step 3: Add `WriteItem` + `Writer` to `dumpster/parallel.py`**

```python
from dataclasses import dataclass as _dataclass


@_dataclass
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_writer_writes_then_checkpoints_and_counts -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_engine.py
git commit -m "feat(parallel): Writer thread (serial writes + checkpoint, error capture)"
```

### Task 10: Per-lane fetch functions

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_engine.py`

- [ ] **Step 1: Write the failing test**

```python
class FakeClient:
    """Meniru Tarik.query: balikan baris kanonik per SQL."""
    def __init__(self, rows_by_predicate):
        self.rows_by_predicate = rows_by_predicate
        self.queries = []
    def query(self, sql):
        self.queries.append(sql)
        for needle, rows in self.rows_by_predicate.items():
            if needle in sql:
                return rows
        return []


def test_fetch_pk_range_builds_bounded_query_and_insert():
    cols = [("id", "bigint"), ("name", "varchar")]
    client = FakeClient({"`id` >= 0 AND `id` < 10":
                         [{"id": 1, "name": "a"}, {"id": 2, "name": "b'c"}]})
    task = P.DumpTask(db="d", table="t", lane="pk_range", columns=cols,
                      est_rows=2, pk_col="id", lo=0, hi=10)
    items = list(P.fetch_pk_range(client, task))
    assert len(items) == 1
    it = items[0]
    assert "WHERE `id` >= 0 AND `id` < 10" in client.queries[0]
    assert "ORDER BY `id`" in client.queries[0]
    assert it.done_key == (0, 10)
    assert it.nrows == 2
    assert "INSERT IGNORE INTO `t`" in it.insert_sql
    assert "'b\\'c'" in it.insert_sql        # quoting via fmt helpers
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_fetch_pk_range_builds_bounded_query_and_insert -v`
Expected: FAIL — `module 'parallel' has no attribute 'fetch_pk_range'`.

- [ ] **Step 3: Add fetch functions to `dumpster/parallel.py`**

These reuse the SQL formatting from `blind_dump_http`. Import lazily to avoid a circular import at module load:

```python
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
        yield WriteItem(task.table, f"SELECT 1", 0, (task.lo, task.hi))
        return
    vals = _values_clause(rows, task.columns)
    insert = (f"INSERT IGNORE INTO `{task.table}` ({_col_list(task.columns)}) "
              f"VALUES\n{vals}")
    yield WriteItem(task.table, insert, len(rows), (task.lo, task.hi))


def fetch_keyset(client, task, sink, batch):
    """Whole-table keyset sekuensial. Resume dari MAX(pk) tujuan. Generator
    menghasilkan WriteItem per batch (done_key None -> resume via MAX(pk))."""
    last = sink.max_pk(task.table, task.pk_col)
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


def fetch_offset(client, task, sink, batch):
    """Whole-table OFFSET sekuensial. Resume dari COUNT(*) tujuan."""
    from itertools import count
    D = _fmt()
    n_cols = len(task.columns)
    order = D.order_by_clause(None, n_cols)   # no PK -> positional order
    cols = _col_list(task.columns)
    done = sink.count_dest(task.table)
    offset = done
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
```

> Note: `fetch_offset` uses plain `INSERT` (not `IGNORE`) because no-PK tables have no key to deduplicate on; correctness comes from contiguous `COUNT`-based resume, exactly as today.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_fetch_pk_range_builds_bounded_query_and_insert -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_engine.py
git commit -m "feat(parallel): per-lane fetch fns (pk_range/keyset/offset) -> WriteItem"
```

### Task 11: `run_parallel()` orchestrator

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_engine.py`

- [ ] **Step 1: Write the failing test**

```python
def test_run_parallel_dumps_all_lanes_with_fakes():
    cols = [("id", "bigint")]
    # one pk_range table (2 windows) + one offset table
    tasks = [
        P.DumpTask("d", "big", "pk_range", cols, 5, pk_col="id", lo=0, hi=10),
        P.DumpTask("d", "big", "pk_range", cols, 5, pk_col="id", lo=10, hi=20),
        P.DumpTask("d", "flat", "offset", [("v", "int")], 3),
    ]

    class Sink(FakeSink):
        def count_dest(self, t):
            return 0
    sink = Sink()

    rows = {
        "`id` >= 0 AND `id` < 10": [{"id": 1}, {"id": 2}],
        "`id` >= 10 AND `id` < 20": [{"id": 11}],
        "FROM `d`.`flat`": [{"v": 7}],     # offset returns one batch then empty
    }
    calls = {"flat": 0}

    def make_client(i):
        # offset client must return empty on 2nd page to terminate
        class C(FakeClient):
            def query(self, sql):
                if "FROM `d`.`flat`" in sql:
                    calls["flat"] += 1
                    return [{"v": 7}] if calls["flat"] == 1 else []
                return super().query(sql)
        return C(rows)

    summary = P.run_parallel(
        tasks, make_client=make_client, sink=sink, nworkers=2, batch=10,
        on_rows=lambda n: None, stop_flag={"flag": False},
        log=lambda *a, **k: None)
    assert summary["deferred"] == []
    assert summary["fatal"] is None
    # 3 windows/pages of data inserted (2 pk_range non-empty + 1 offset page)
    inserts = [s for s in sink.executed if s.startswith("INSERT")]
    assert len(inserts) == 3
    assert ("big", 0, 10, 2) in sink.done and ("big", 10, 20, 1) in sink.done
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_run_parallel_dumps_all_lanes_with_fakes -v`
Expected: FAIL — `module 'parallel' has no attribute 'run_parallel'`.

- [ ] **Step 3: Add `worker_loop` + `run_parallel` to `dumpster/parallel.py`**

```python
class _Abort(Exception):
    pass


def _run_task(client, task, sink, batch):
    """Yield WriteItem untuk satu task sesuai lane-nya."""
    if task.lane == "pk_range":
        yield from fetch_pk_range(client, task)
    elif task.lane == "keyset":
        yield from fetch_keyset(client, task, sink, batch)
    else:
        yield from fetch_offset(client, task, sink, batch)


def worker_loop(wid, make_client, task_q, write_q, sink, batch, ctx):
    """Tarik task sampai habis/abort. Transient gagal -> defer tabel. HTTP
    4xx/5xx (RuntimeError) -> fatal abort. Pause -> stop ambil task baru."""
    client = make_client(wid)
    while not ctx["abort"].is_set():
        if ctx["stop_flag"].get("flag"):
            break
        try:
            task = task_q.get_nowait()
        except queue.Empty:
            break
        try:
            for item in _run_task(client, task, sink, batch):
                if ctx["abort"].is_set():
                    break
                write_q.put(item)
        except RuntimeError as e:        # HTTP >= 400: jawaban server nyata = bug
            ctx["fatal"] = ctx["fatal"] or e
            ctx["abort"].set()
        except Exception as e:           # noqa: BLE001 — transient pasca-retry
            with ctx["lock"]:
                ctx["deferred"].add(task.table)
            ctx["log"](f"worker {wid}: tabel `{task.table}` ditunda: "
                       f"{type(e).__name__}: {e}", "!")
        finally:
            task_q.task_done()


def run_parallel(tasks, *, make_client, sink, nworkers, batch, on_rows,
                 stop_flag, log, queue_max=64):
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
    }

    workers = [threading.Thread(
        target=worker_loop, daemon=True,
        args=(i, make_client, task_q, write_q, sink, batch, ctx))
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_engine.py -v`
Expected: PASS (all engine tests)

- [ ] **Step 5: Add a pause test, run, then commit**

```python
def test_run_parallel_pause_stops_pulling_new_tasks():
    cols = [("id", "bigint")]
    tasks = [P.DumpTask("d", "t", "pk_range", cols, 1, pk_col="id",
                        lo=i * 10, hi=i * 10 + 10) for i in range(20)]
    sink = FakeSink()
    sink.count_dest = lambda t: 0
    stop = {"flag": True}     # already paused -> no new tasks pulled

    summary = P.run_parallel(
        tasks, make_client=lambda i: FakeClient({}), sink=sink, nworkers=2,
        batch=10, on_rows=lambda n: None, stop_flag=stop,
        log=lambda *a, **k: None)
    assert summary["paused"] is True
    assert len(sink.executed) == 0
```

Run: `python3 -m pytest tests/test_parallel_engine.py -v`
Expected: PASS

```bash
git add dumpster/parallel.py tests/test_parallel_engine.py
git commit -m "feat(parallel): run_parallel orchestrator (workers+writer, pause/defer/fatal)"
```

---

## Phase 4 — Per-worker security & pretest

### Task 12: `selftest_live(real_ip=...)` (avoid N real-IP reveals)

**Files:**
- Modify: `dumpster/security.py` (`selftest_live`, lines ~573-639 in current file)
- Test: integration (network) + a focused unit on the comparison branch via monkeypatch

- [ ] **Step 1: Add `real_ip` parameter to `selftest_live`**

Change the signature and the IP-comparison block in `dumpster/security.py`:

```python
    def selftest_live(self, reveal_real_ip=True, verify=None, real_ip=None):
```

Replace the section that reveals the real IP (the `if reveal_real_ip and self.proxy_url:` block) with one that prefers a passed-in `real_ip`:

```python
        # 3) bandingkan dgn IP ASLI. Jika real_ip dioper (mode multi-worker),
        #    JANGAN hit langsung lagi — pakai nilai itu (hindari bongkar N kali).
        if real_ip is None and reveal_real_ip and self.proxy_url:
            _warn("selftest: menghubungi ipinfo.io TANPA proxy untuk ambil IP "
                  "asli (membongkar IP aslimu ke ipinfo sekali).")
            st, j, dt = _get(plain_session(verify=True),
                             "https://ipinfo.io/json")
            real_ip = j.get("ip") if isinstance(j, dict) else None
        if real_ip is not None:
            same = (real_ip == exit_ip) or (not real_ip)
            if same:
                ok = False
            verdict = "SAMA / tak bisa pastikan (!)" if same else "BERBEDA (bagus)"
            out.append(f"[3] IP asli={real_ip} vs exit={exit_ip} -> {verdict}")
        elif not self.proxy_url:
            ok = False
            out.append("[3] TANPA proxy -> situs melihat IP ASLImu (tak anonim)")
        else:
            out.append("[3] (lewati perbandingan IP asli)")
```

- [ ] **Step 2: Add `capture_real_ip()` module function in `security.py`**

```python
def capture_real_ip(timeout=20):
    """Ambil IP publik asli SEKALI (koneksi langsung). Untuk dioper ke pretest
    tiap worker agar tak membongkar IP berulang. None bila gagal."""
    try:
        sess = plain_session(verify=True)
        st, body = sess.request("GET", "https://ipinfo.io/json", timeout=timeout)
        return json.loads(body).get("ip")
    except Exception:  # noqa: BLE001
        return None
```

- [ ] **Step 3: Verify the existing live selftest still returns a 2-tuple**

Run: `python3 -m pytest tests/ -q` (ensure no regressions in existing tests)
Expected: PASS. Then a network smoke check (Tor required):
```bash
cd dumpster && TARIK_TOR=true python3 -c "
import security
real = security.capture_real_ip()
sec = security.from_env()
txt, ok = sec.selftest_live(reveal_real_ip=False, real_ip=real)
print(txt); print('ok=', ok)
"
```
Expected: report shows `[3] IP asli=<real> vs exit=<tor> -> BERBEDA (bagus)` and `ok= True`.

- [ ] **Step 4: Commit**

```bash
git add dumpster/security.py
git commit -m "feat(security): selftest_live(real_ip=...) + capture_real_ip() for per-worker pretest"
```

### Task 13: Per-worker security factory + pretest

**Files:**
- Modify: `dumpster/parallel.py`
- Test: `tests/test_parallel_engine.py` (with a fake security object)

- [ ] **Step 1: Write the failing test**

```python
def test_pretest_worker_retries_then_aborts():
    class FakeSec:
        def __init__(self, results):
            self.results = list(results)
            self.rotations = 0
        def new_identity(self):
            self.rotations += 1
        def selftest_live(self, reveal_real_ip=False, real_ip=None):
            return ("report", self.results.pop(0))
    # all fail -> after 3 tries returns False
    sec = FakeSec([False, False, False, False])
    ok = P.pretest_worker(sec, real_ip="1.2.3.4", tries=3,
                          log=lambda *a, **k: None)
    assert ok is False
    assert sec.rotations == 3       # rotated before each retry

    sec2 = FakeSec([False, True])   # succeeds on 2nd
    ok2 = P.pretest_worker(sec2, real_ip="1.2.3.4", tries=3,
                           log=lambda *a, **k: None)
    assert ok2 is True
    assert sec2.rotations == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_pretest_worker_retries_then_aborts -v`
Expected: FAIL — `module 'parallel' has no attribute 'pretest_worker'`.

- [ ] **Step 3: Add `pretest_worker` to `dumpster/parallel.py`**

```python
def pretest_worker(security, real_ip, tries=3, log=None):
    """Pretest anonimitas untuk SATU worker. Coba sampai `tries` kali; sebelum
    tiap percobaan ulang, rotasi identitas (circuit baru). Return True bila lolos."""
    log = log or (lambda *a, **k: None)
    for attempt in range(1, tries + 1):
        text, ok = security.selftest_live(reveal_real_ip=False, real_ip=real_ip)
        if ok:
            return True
        log(f"pretest worker gagal (percobaan {attempt}/{tries})", "!")
        if attempt < tries:
            security.new_identity()
    return False
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_parallel_engine.py::test_pretest_worker_retries_then_aborts -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/parallel.py tests/test_parallel_engine.py
git commit -m "feat(parallel): pretest_worker() — per-worker anonymity pretest w/ rotate+retry"
```

---

## Phase 5 — CLI wiring & main integration

### Task 14: CLI flags + security-by-default + worker guardrails

**Files:**
- Modify: `dumpster/blind_dump_http.py` (`main()` arg parsing ~635-752)
- Test: `tests/test_cli_guard.py`

- [ ] **Step 1: Write the failing test (pure guard helper)**

```python
# tests/test_cli_guard.py
import os, sys, pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


def test_validate_workers():
    # workers==1 always fine
    D.validate_workers(1, has_remote=False)
    # workers>1 requires remote transport
    with pytest.raises(SystemExit):
        D.validate_workers(4, has_remote=False)
    # workers>1 with remote ok (returns None, no raise)
    assert D.validate_workers(4, has_remote=True) is None
    # >8 warns but does not raise
    assert D.validate_workers(12, has_remote=True) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_cli_guard.py -v`
Expected: FAIL — `module 'blind_dump_http' has no attribute 'validate_workers'`.

- [ ] **Step 3: Add `validate_workers` + flags**

Add the helper near the top-level functions in `dumpster/blind_dump_http.py` (e.g. after `is_bookkeeping`):

```python
def validate_workers(nworkers, has_remote):
    """Tegakkan aturan paralel: >1 worker WAJIB transport remote (Tor/proxy).
    Warn bila >8. SystemExit bila melanggar."""
    if nworkers <= 1:
        return None
    if not has_remote:
        log("--workers > 1 diblokir tanpa transport remote (Tor/proxy). "
            "Paralel = banyak request anonim; tanpa Tor/proxy itu burst dari "
            "satu IP. Pakai --tor/--proxy, atau --workers 1.", "ERR")
        sys.exit(2)
    if nworkers > 8:
        log(f"--workers {nworkers}: beban Tor + DB sumber + jejak {nworkers} "
            f"exit IP. Pastikan max_connections sumber cukup.", "!")
    return None
```

Add the `--workers` flag in the "tampilan & diagnostik" group (after `--log-max-resp`):

```python
    diag.add_argument("--workers", type=int,
                      default=int(os.environ.get("TARIK_WORKERS", "1") or 1),
                      help="jumlah worker paralel untuk fase dump (default 1). "
                           ">1 wajib Tor/proxy.")
```

Flip the security default to opt-out. Replace the `use_secure` computation (lines ~745-752) with:

```python
    # Security ON by default (opt-out --no-secure). Paralel & target sungguhan
    # mengandalkan ini; matikan eksplisit hanya untuk server lokal sendiri.
    use_secure = not args.no_secure
```

> `--no-secure`, `--proxy`, `--tor`, `--impersonate`, etc. already exist; with the flip, a bare run now builds the security layer and runs the pretest (which aborts if no remote transport — exactly the intended "security by default means remote-by-default").

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_cli_guard.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dumpster/blind_dump_http.py tests/test_cli_guard.py
git commit -m "feat(dumpster): --workers flag, security ON by default, parallel guardrails"
```

### Task 15: Wire the parallel engine into `main()`

**Files:**
- Modify: `dumpster/blind_dump_http.py` (`main()` dump section ~835-956)
- Test: end-to-end manual verification (Tor + source + dest)

- [ ] **Step 1: Add a discovery helper for table metadata**

Add to `dumpster/blind_dump_http.py` (near the other `discover_*`):

```python
def discover_pk_bounds(t, db, table, pk_col):
    """MIN/MAX PK numerik di sumber, untuk partisi pk_range. (None, None) bila kosong."""
    rows = t.query(f"SELECT MIN(`{pk_col}`) AS lo, MAX(`{pk_col}`) AS hi "
                   f"FROM `{db}`.`{table}`")
    r = rows[0]
    return r.get("lo"), r.get("hi")


def build_table_meta(t, db, name, src_rows):
    """Kumpulkan metadata satu tabel untuk parallel.build_plan."""
    columns = discover_columns(t, db, name)
    col_types = {c[0]: c[1] for c in columns}
    pk = discover_pk(t, db, name)
    meta = {"db": db, "table": name, "pk_cols": pk, "col_types": col_types,
            "columns": columns, "rows": src_rows, "min_pk": None, "max_pk": None}
    import parallel as PL
    if PL.choose_lane(pk, col_types) == "pk_range":
        meta["min_pk"], meta["max_pk"] = discover_pk_bounds(t, db, name, pk[0])
    return meta
```

- [ ] **Step 2: Replace the per-DB dump loop to branch on `--workers`**

In `main()`, after schema creation and `src_counts`/`deferred` computation, replace the **pass 2 dump** block (the `for i, name in enumerate(base, 1):` loop, ~937-944) with a branch. Keep the existing sequential loop for `--workers 1`; use the engine for `>1`:

```python
            import parallel as PL
            if args.workers <= 1:
                # --- jalur sekuensial (perilaku lama, tetap dipertahankan) ---
                for i, name in enumerate(base, 1):
                    stage(f"Dump `{db}`.`{name}` ({i}/{len(base)}) "
                          f"~{src_counts[name]} baris", indent=1)
                    columns = discover_columns(t, db, name)
                    dump_table_data(t, db, name, columns, sink, args.batch,
                                    progress, src_counts[name])
            else:
                # --- jalur paralel ---
                stage(f"Dump paralel {len(base)} tabel, {args.workers} worker",
                      indent=1)
                sink.ensure_checkpoint()
                metas = [build_table_meta(t, db, name, src_counts[name])
                         for name in base]
                plan = PL.build_plan(metas, args.batch)
                # buang jendela pk_range yang sudah tercatat checkpoint (resume)
                resumed = []
                for task in plan:
                    if task.lane == "pk_range":
                        done = sink.load_done(task.table)
                        if (task.lo, task.hi) in done:
                            continue
                    resumed.append(task)

                def _make_client(_wid):
                    sec_w = seclayer.from_env(
                        proxy=args.proxy, tor=args.tor, tor_proxy=tor_proxy,
                        impersonate=args.impersonate, jitter=args.jitter,
                        rotate_ua=not args.no_rotate_ua, seed=args.seed,
                        debug=args.debug, verify=verify_override,
                        rotate_every=args.rotate_every, rotate_mode=args.rotate_mode,
                        opsec_strict=args.opsec_strict, jitter_dist=args.jitter_dist)
                    if not PL.pretest_worker(sec_w, real_ip=_REAL_IP,
                                             tries=3, log=log):
                        raise RuntimeError(
                            f"worker {_wid}: pretest anonimitas gagal 3x")
                    return Tarik(endpoint, kunci=args.kunci, verify=args.verify,
                                 timeout=args.timeout, security=sec_w,
                                 retries=args.retries, retry_wait=args.retry_wait,
                                 rotate_on_retry=not args.no_rotate_on_retry)

                summary = PL.run_parallel(
                    resumed, make_client=_make_client, sink=sink,
                    nworkers=args.workers, batch=args.batch,
                    on_rows=progress.update, stop_flag=_STOP, log=log)
                if summary["fatal"] is not None:
                    raise summary["fatal"]
                if summary["deferred"]:
                    log(f"{len(summary['deferred'])} tabel ditunda: "
                        + ", ".join(f"`{n}`" for n in summary["deferred"]), "!", 1)
                if summary["paused"]:
                    raise Paused()
```

- [ ] **Step 3: Capture the real IP once + guardrail in `main()`**

Immediately after the security layer is built and before the dump (near where the global pretest runs, ~809), add:

```python
    _REAL_IP = None
    if use_secure:
        validate_workers(args.workers, has_remote=bool(security.proxy_url))
        if args.workers > 1:
            _REAL_IP = seclayer.capture_real_ip()
```

Make `_REAL_IP` reachable by `_make_client` (it is, as a closure over `main()`'s locals — ensure `_REAL_IP` is assigned before the dump loop runs). Move the assignment above the `try:` block that contains the dump.

- [ ] **Step 4: End-to-end verification (Tor + source + dest)**

```bash
# sequential still works (baseline)
cd dumpster && TARIK_TOR=true python3 blind_dump_http.py --tor --db seed_random_db --fresh

# parallel, 4 workers (fresh run)
TARIK_TOR=true python3 blind_dump_http.py --tor --workers 4 --db seed_random_db --fresh --live

# resume: interrupt the parallel run with Ctrl-C mid-way, then re-run identical cmd
TARIK_TOR=true python3 blind_dump_http.py --tor --workers 4 --db seed_random_db
```
Expected:
- Parallel run finishes with the **same dest row counts** as the sequential run (compare `SELECT table_name, table_rows ...` or re-`--list`).
- After interrupt+resume, no duplicate rows in PK tables (`INSERT IGNORE` + checkpoint), and the run completes the remainder.
- `--workers 4` without `--tor`/`--proxy` exits with the guardrail message:
  `cd dumpster && python3 blind_dump_http.py --no-secure --workers 4 --db x` → exit 2.

- [ ] **Step 5: Run the full unit suite**

Run: `cd "$(git rev-parse --show-toplevel)" && python3 -m pytest tests/ -v`
Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git add dumpster/blind_dump_http.py
git commit -m "feat(dumpster): wire parallel engine into main() (--workers), keep seq path for 1"
```

---

## Phase 6 — Docs

### Task 16: Document parallel mode

**Files:**
- Modify: `docs/security-layer.md` (add a parallel-mode subsection) and `dumpster` README usage if present

- [ ] **Step 1: Add a "Parallel mode" subsection to `docs/security-layer.md`**

Append after the tunnel section (§3):

```markdown
## 4. Mode paralel (`--workers N`)

Fase dump bisa dijalankan banyak worker paralel. Aturan & jaminan:

- **`--workers > 1` wajib Tor/proxy** (diblokir tanpa transport remote).
- **Satu identitas per worker**: tiap worker punya circuit/exit/cookie/UA sendiri;
  dari sisi target terlihat seperti N pengunjung berbeda.
- **Pretest per worker** (check.torproject.org, ipinfo.io, tls.browserleaks.com)
  saat spawn; IP asli diambil sekali; gagal 3x → abort.
- **Tiga jalur otomatis** per tabel: PK numerik → partisi paralel; PK lain →
  keyset; tanpa PK → OFFSET.
- **Resume**: checkpoint `_dumpster_done` (tabel PK) + `COUNT`/`MAX(pk)` (lainnya).
  Aman di-Ctrl-C lalu dijalankan ulang.
- **Writer tunggal**: semua tulis lewat satu koneksi DB → tak ada race.

Contoh: `TARIK_TOR=true python3 blind_dump_http.py --tor --workers 4 --db namadb --live`
```

- [ ] **Step 2: Commit**

```bash
git add docs/security-layer.md
git commit -m "docs(security-layer): document --workers parallel mode"
```

---

## Self-Review Checklist (completed by plan author)

- **Spec coverage:** server-sync (T1), three lanes (T2/T4/T10), pk_windows (T3), resume filter (T5), `_dumpster_*` exclusion (T6), checkpoint table + max_pk/count resume (T7), ReqLog lock (T8), single writer (T9), fetch per lane (T10), orchestrator with pause/defer/fatal (T11), per-worker pretest + single real-IP capture (T12/T13), `--workers` + security-default + guardrail (T14), main wiring + resume + LPT (T15), docs (T16). All design points mapped.
- **Type consistency:** `DumpTask` fields (`db, table, lane, columns, est_rows, pk_col, pk_cols, lo, hi`) used identically across T4/T10/T11/T15. `WriteItem(table, insert_sql, nrows, done_key)` consistent across T9/T10/T11. `run_parallel(...)` kwargs match call site in T15. `selftest_live(reveal_real_ip, verify, real_ip)` consistent T12/T13. `validate_workers(nworkers, has_remote)` consistent T14/T15.
- **Placeholders:** none — every code step contains complete code.

---

## Execution notes / risks

- **Circular import**: `parallel.py` imports `blind_dump_http` lazily inside functions (`_fmt`, `_lit`, `build_table_meta` imports `parallel`). Keep these lazy to avoid load-time cycles.
- **`anyio` body read (T1)**: if `_read_body_sync` misbehaves on your Starlette version, the fallback is to switch the routes to accept the body via a `bytes`/`Request` and read `request._body` directly (the middleware already cached it). Verify with the Step-5 concurrency check.
- **Offset lane under parallel**: no-PK tables run as a single whole-table task — they do **not** parallelize within the table by design (correctness over speed). Big no-PK tables remain the slow case; that's accepted.
- **Source DB load**: even with three lanes, `--workers N` issues up to N concurrent source queries. Start with `--workers 4` and watch source CPU before raising.
```

