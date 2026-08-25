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


# --- resp_bytes: bahan ukur throughput -----------------------------------
# latency_s sudah ada; dengan ukuran response, transcript JSONL bisa langsung
# dipakai menghitung MB/s per request tanpa instrumentasi tambahan.

def test_record_captures_response_size_in_bytes():
    rl = D.ReqLog(path=None)
    rl.record("POST", "u", b"{}", status=200, latency=1.0, response="abcde")
    assert rl.last["resp_bytes"] == 5


def test_resp_bytes_counts_utf8_bytes_not_characters():
    rl = D.ReqLog(path=None)
    rl.record("POST", "u", b"{}", status=200, latency=1.0, response="é" * 10)
    assert rl.last["resp_bytes"] == 20


def test_resp_bytes_is_size_before_truncation():
    """Ukuran ASLI, bukan setelah dipotong — kalau tidak, pengukuran throughput
    justru bohong pada response besar, yang persis kasus yang kita selidiki."""
    rl = D.ReqLog(path=None, max_resp=10)
    rl.record("POST", "u", b"{}", status=200, latency=1.0, response="x" * 5000)
    assert rl.last["resp_bytes"] == 5000
    assert len(rl.last["response"]) < 5000


def test_resp_bytes_is_none_when_request_failed():
    rl = D.ReqLog(path=None)
    rl.record("POST", "u", b"{}", status=None, latency=1.0, response=None,
              error="boom")
    assert rl.last["resp_bytes"] is None
