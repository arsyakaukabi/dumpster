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
