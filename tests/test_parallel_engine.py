# tests/test_parallel_engine.py
import os, sys, queue
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P


class FakeSink:
    def __init__(self, max_pk_val=None, count_dest_val=0):
        self.executed = []
        self.done = []
        self._max_pk_val = max_pk_val
        self._count_dest_val = count_dest_val
        self.max_pk_calls = []
        self.count_dest_calls = []

    def execute(self, sql):
        self.executed.append(sql)

    def record_done(self, table, lo, hi, n):
        self.done.append((table, lo, hi, n))

    def max_pk(self, table, pk_col):
        self.max_pk_calls.append((table, pk_col))
        return self._max_pk_val

    def count_dest(self, table):
        self.count_dest_calls.append(table)
        return self._count_dest_val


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


def test_fetch_keyset_resumes_and_advances():
    """fetch_keyset resumes from task.resume_after (precomputed), uses INSERT IGNORE, done_key=None."""
    cols = [("id", "bigint"), ("val", "varchar")]
    # First query (id > 100) returns two rows; second query (id > 102) returns empty.
    client = FakeClient({
        "WHERE `id` > 100": [{"id": 101, "val": "x"}, {"id": 102, "val": "y"}],
    })
    task = P.DumpTask(db="d", table="t", lane="keyset", columns=cols,
                      est_rows=2, pk_col="id", resume_after=100)

    items = list(P.fetch_keyset(client, task, batch=500))

    # Exactly one WriteItem produced (second fetch is empty -> stops)
    assert len(items) == 1
    it = items[0]

    # First query must contain the resume WHERE clause
    first_query = client.queries[0]
    assert "WHERE `id` > 100" in first_query
    assert "ORDER BY `id`" in first_query
    assert "LIMIT 500" in first_query

    # Second query must have advanced the cursor to the last row's id (102)
    assert len(client.queries) == 2
    second_query = client.queries[1]
    assert "WHERE `id` > 102" in second_query

    # WriteItem correctness
    assert it.done_key is None
    assert it.nrows == 2
    assert "INSERT IGNORE INTO `t`" in it.insert_sql


def test_fetch_offset_resumes_from_count():
    """fetch_offset resumes from task.resume_offset (precomputed), uses plain INSERT (not IGNORE), done_key=None."""
    cols = [("a", "int"), ("b", "varchar")]
    # First query at OFFSET 5 returns two rows; second at OFFSET 7 returns empty.
    client = FakeClient({
        "OFFSET 5": [{"a": 10, "b": "p"}, {"a": 11, "b": "q"}],
    })
    task = P.DumpTask(db="d", table="t", lane="offset", columns=cols,
                      est_rows=2, resume_offset=5)

    items = list(P.fetch_offset(client, task, batch=500))

    # Exactly one WriteItem produced (second fetch is empty -> stops)
    assert len(items) == 1
    it = items[0]

    # First query must include OFFSET 5
    first_query = client.queries[0]
    assert "OFFSET 5" in first_query
    assert "LIMIT 500" in first_query

    # Second query must advance offset by batch rows fetched (5 + 2 = 7)
    assert len(client.queries) == 2
    second_query = client.queries[1]
    assert "OFFSET 7" in second_query

    # WriteItem correctness: plain INSERT, NOT INSERT IGNORE
    assert it.done_key is None
    assert it.nrows == 2
    assert "INSERT INTO `t`" in it.insert_sql
    assert "INSERT IGNORE" not in it.insert_sql


def test_run_parallel_dumps_all_lanes_with_fakes():
    cols = [("id", "bigint")]
    # one pk_range table (2 windows) + one offset table (resume_offset=0, the default)
    tasks = [
        P.DumpTask("d", "big", "pk_range", cols, 5, pk_col="id", lo=0, hi=10),
        P.DumpTask("d", "big", "pk_range", cols, 5, pk_col="id", lo=10, hi=20),
        P.DumpTask("d", "flat", "offset", [("v", "int")], 3),  # resume_offset=0 by default
    ]

    sink = FakeSink()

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


def test_run_parallel_pause_stops_pulling_new_tasks():
    cols = [("id", "bigint")]
    tasks = [P.DumpTask("d", "t", "pk_range", cols, 1, pk_col="id",
                        lo=i * 10, hi=i * 10 + 10) for i in range(20)]
    sink = FakeSink()
    stop = {"flag": True}     # already paused -> no new tasks pulled

    summary = P.run_parallel(
        tasks, make_client=lambda i: FakeClient({}), sink=sink, nworkers=2,
        batch=10, on_rows=lambda n: None, stop_flag=stop,
        log=lambda *a, **k: None)
    assert summary["paused"] is True
    assert len(sink.executed) == 0


def test_pretest_worker_retries_then_aborts():
    class FakeSec:
        def __init__(self, results):
            self.results = list(results)
            self.rotations = 0
        def new_identity(self):
            self.rotations += 1
        def selftest_live(self, reveal_real_ip=False, real_ip=None,
                          verify=None, light=False):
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


def test_render_dashboard_basic():
    """render_dashboard returns correct lines: pct, human counts, worker rows,
    sorted by wid, no ANSI escape codes."""
    state = {
        "title": "seed_big_db → restored_db",
        "nworkers": 4,
        "elapsed": 134.0,
        "rows_done": 412000,
        "grand_total": 1000408,
        "bytes_done": 412 * 1024 ** 2,
        "grand_bytes": 1000 * 1024 ** 2,
        "wire_bytes": 900 * 1024 ** 2,
        "rate": 1800.0,
        "eta": "5m20s",
        "in_flight": 3,
        "retries": 7,
        "deferred": 0,
        "workers": [
            {"wid": 0, "phase": "NET",   "op": "vendor[300k:310k]",   "op_elapsed": 2.1, "req": 142},
            {"wid": 1, "phase": "LOCAL", "op": "department (offset)",  "op_elapsed": 0.3, "req": 138},
            {"wid": 3, "phase": "RETRY", "op": "backoff",              "op_elapsed": 1.2, "req": 9},
            {"wid": 2, "phase": "IDLE",  "op": "-",                    "op_elapsed": 0.0, "req": 130},
        ],
    }
    lines = P.render_dashboard(state)

    # Must return a list
    assert isinstance(lines, list)

    # No ANSI escape codes anywhere
    full = "\n".join(lines)
    assert "\x1b" not in full, "ANSI escape code found in render_dashboard output"

    # Overall line is in BYTES (baris tak sebanding satu sama lain — lihat
    # tests/test_byte_progress.py); persentase pun diturunkan dari byte.
    overall_line = next(l for l in lines if "overall" in l)
    assert "41%" in overall_line, f"Expected '41%' in overall line: {overall_line!r}"
    assert "412.0MB" in overall_line, overall_line
    assert "/s wire" in overall_line, overall_line

    # Baris tetap dilaporkan, sebagai angka sekunder di baris counter
    counters = next(l for l in lines if "in-flight" in l)
    assert "412" in counters and "1.00M" in counters, counters

    # One worker line per worker entry (4 workers)
    worker_lines = [l for l in lines if l.strip().startswith("W")]
    assert len(worker_lines) == 4, f"Expected 4 worker lines, got {len(worker_lines)}"

    # Worker lines sorted by wid (W0 < W1 < W2 < W3)
    wids = []
    for wl in worker_lines:
        for part in wl.split():
            if part.startswith("W") and part[1:].isdigit():
                wids.append(int(part[1:]))
                break
    assert wids == sorted(wids), f"Worker lines not sorted by wid: {wids}"
    assert wids == [0, 1, 2, 3], f"Expected wids [0,1,2,3], got {wids}"

    # NET worker line contains "fetch" and the op label
    net_line = next(l for l in worker_lines if "W0" in l)
    assert "fetch" in net_line, f"NET worker line missing 'fetch': {net_line!r}"
    assert "vendor[300k:310k]" in net_line or "vendor[300k" in net_line, \
        f"NET worker line missing op: {net_line!r}"

    # RETRY worker line (wid=3) contains "retry" and "backoff"
    retry_line = next(l for l in worker_lines if "W3" in l)
    assert "retry" in retry_line, f"RETRY worker line missing 'retry': {retry_line!r}"
    assert "backoff" in retry_line, f"RETRY worker line missing 'backoff': {retry_line!r}"


def test_workers_never_touch_sink():
    """Regression: every sink method call must originate from the single Writer
    thread — no worker thread may touch the sink directly."""
    import threading

    sink_call_tids = {"execute": [], "record_done": [], "max_pk": [], "count_dest": []}

    class ThreadTrackingSink:
        def execute(self, sql):
            sink_call_tids["execute"].append(threading.get_ident())

        def record_done(self, table, lo, hi, n):
            sink_call_tids["record_done"].append(threading.get_ident())

        def max_pk(self, table, pk_col):
            sink_call_tids["max_pk"].append(threading.get_ident())
            return None

        def count_dest(self, table):
            sink_call_tids["count_dest"].append(threading.get_ident())
            return 0

    cols_int = [("id", "bigint")]
    cols_str = [("v", "int")]
    # Mix of all three lanes; resume fields preset so no sink lookup needed in workers.
    tasks = [
        # pk_range: 2 windows
        P.DumpTask("d", "big", "pk_range", cols_int, 5, pk_col="id", lo=0, hi=10),
        P.DumpTask("d", "big", "pk_range", cols_int, 5, pk_col="id", lo=10, hi=20),
        # offset: resume_offset=0 (default, precomputed before run_parallel)
        P.DumpTask("d", "flat", "offset", cols_str, 3, resume_offset=0),
        # keyset: resume_after=None (default, precomputed before run_parallel)
        P.DumpTask("d", "keys", "keyset", cols_int, 2, pk_col="id", resume_after=None),
    ]

    offset_calls = {"flat": 0}
    keyset_calls = {"keys": 0}

    def make_client(wid):
        class C(FakeClient):
            def query(self, sql):
                if "FROM `d`.`flat`" in sql:
                    offset_calls["flat"] += 1
                    return [{"v": 7}] if offset_calls["flat"] == 1 else []
                if "FROM `d`.`keys`" in sql:
                    keyset_calls["keys"] += 1
                    return [{"id": 1}] if keyset_calls["keys"] == 1 else []
                return super().query(sql)
        rows = {
            "`id` >= 0 AND `id` < 10": [{"id": 1}, {"id": 2}],
            "`id` >= 10 AND `id` < 20": [{"id": 11}],
        }
        return C(rows)

    sink = ThreadTrackingSink()
    summary = P.run_parallel(
        tasks, make_client=make_client, sink=sink, nworkers=3, batch=10,
        on_rows=lambda n: None, stop_flag={"flag": False},
        log=lambda *a, **k: None)

    assert summary["fatal"] is None

    # max_pk and count_dest must NEVER have been called during the parallel run
    # (they are only called in the main thread before run_parallel, not shown here
    # because resume fields are already preset on the tasks).
    assert sink_call_tids["max_pk"] == [], (
        "max_pk was called during parallel run — worker touched the sink!")
    assert sink_call_tids["count_dest"] == [], (
        "count_dest was called during parallel run — worker touched the sink!")

    # execute and record_done must all come from the same single thread (the Writer).
    all_writer_tids = sink_call_tids["execute"] + sink_call_tids["record_done"]
    assert len(all_writer_tids) > 0, "No sink writes happened — test is vacuous"
    unique_tids = set(all_writer_tids)
    assert len(unique_tids) == 1, (
        f"Sink was touched from {len(unique_tids)} distinct threads; "
        f"expected exactly 1 (the Writer). Thread ids: {unique_tids}"
    )
