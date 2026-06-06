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
