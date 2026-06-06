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
