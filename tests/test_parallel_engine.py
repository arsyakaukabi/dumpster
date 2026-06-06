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
    """fetch_keyset resumes from max_pk cursor, uses INSERT IGNORE, done_key=None."""
    cols = [("id", "bigint"), ("val", "varchar")]
    # First query (id > 100) returns two rows; second query (id > 102) returns empty.
    client = FakeClient({
        "WHERE `id` > 100": [{"id": 101, "val": "x"}, {"id": 102, "val": "y"}],
    })
    task = P.DumpTask(db="d", table="t", lane="keyset", columns=cols,
                      est_rows=2, pk_col="id")
    sink = FakeSink(max_pk_val=100)

    items = list(P.fetch_keyset(client, task, sink, batch=500))

    # max_pk called exactly once to get the resume cursor
    assert sink.max_pk_calls == [("t", "id")]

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
    """fetch_offset resumes from count_dest offset, uses plain INSERT (not IGNORE), done_key=None."""
    cols = [("a", "int"), ("b", "varchar")]
    # First query at OFFSET 5 returns two rows; second at OFFSET 7 returns empty.
    client = FakeClient({
        "OFFSET 5": [{"a": 10, "b": "p"}, {"a": 11, "b": "q"}],
    })
    task = P.DumpTask(db="d", table="t", lane="offset", columns=cols,
                      est_rows=2)
    sink = FakeSink(count_dest_val=5)

    items = list(P.fetch_offset(client, task, sink, batch=500))

    # count_dest called exactly once to determine starting offset
    assert sink.count_dest_calls == ["t"]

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
