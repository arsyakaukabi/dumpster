# tests/test_writer_abort.py
"""Kegagalan writer harus MENGHENTIKAN run, bukan menyamar jadi 'macet'.

Writer sebelumnya menyimpan error pertama lalu `continue` — antrean tetap
dikuras tanpa menulis apa pun. Akibatnya: callback progres berhenti dipanggil,
dashboard membeku di angka terakhir, sementara worker terus menembak jaringan
untuk data yang dibuang. Errornya baru muncul setelah SEMUA worker selesai.

Bagi operator itu tak bisa dibedakan dari hang.
"""
import os
import queue
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P


class _FailingSink:
    def __init__(self, fail_after=0):
        self.n = 0
        self.fail_after = fail_after
        self.written = 0

    def execute(self, sql):
        self.n += 1
        if self.n > self.fail_after:
            raise RuntimeError("dest penuh / koneksi putus")
        self.written += 1

    def record_done(self, *a):
        pass

    def record_done_kv(self, *a):
        pass


def test_writer_sets_abort_on_first_error():
    abort = threading.Event()
    q = queue.Queue()
    w = P.Writer(_FailingSink(fail_after=0), q, abort=abort)
    w.start()
    q.put(P.WriteItem("t", "INSERT ...", 1))
    w.close()
    assert w.error is not None
    assert abort.is_set(), "kegagalan tulis harus menghentikan worker"


def test_writer_without_abort_event_still_works():
    """Backward-compatible: abort opsional."""
    q = queue.Queue()
    w = P.Writer(_FailingSink(fail_after=0), q)
    w.start()
    q.put(P.WriteItem("t", "INSERT ...", 1))
    w.close()
    assert w.error is not None


def test_writer_stops_reporting_progress_after_error():
    """Angka progres tak boleh terus naik untuk data yang tak jadi ditulis."""
    seen = []
    q = queue.Queue()
    w = P.Writer(_FailingSink(fail_after=1), q,
                 on_rows=lambda n: seen.append(n), abort=threading.Event())
    w.start()
    q.put(P.WriteItem("t", "INSERT ...", 5))     # sukses
    q.put(P.WriteItem("t", "INSERT ...", 7))     # gagal
    q.put(P.WriteItem("t", "INSERT ...", 9))     # tak boleh dilaporkan
    w.close()
    assert seen == [5]


class _Client:
    def __init__(self):
        self.calls = 0

    def query(self, sql):
        self.calls += 1
        return [{"id": self.calls, "v": "x"}]


def test_run_parallel_stops_fetching_after_a_write_failure():
    """Bukti perilaku end-to-end: worker berhenti menarik data, bukan
    menghabiskan seluruh rencana untuk dibuang."""
    cols = [("id", "bigint"), ("v", "varchar")]
    tasks = [P.DumpTask(db="d", table="t", lane="pk_range", columns=cols,
                        est_rows=1, pk_col="id", lo=i, hi=i + 1)
             for i in range(300)]
    client = _Client()
    summary = P.run_parallel(
        tasks, make_client=lambda wid: client, sink=_FailingSink(fail_after=0),
        nworkers=2, batch=10, on_rows=lambda n: None,
        stop_flag={"flag": False}, log=lambda *a, **k: None)
    assert summary["fatal"] is not None
    assert client.calls < 300, (
        f"worker terus menarik {client.calls}/300 task padahal tulis gagal")
