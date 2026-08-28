# tests/test_gateway_status.py
"""Status gateway (504/503/502/429) itu TRANSIENT, bukan bug.

Run nyata katam gagal begini: satu request kena `HTTP 504 Gateway Timeout`,
worker_loop menganggap "HTTP >= 400 = jawaban server sungguhan = bug", memasang
ctx["fatal"], dan MEMBUNUH 20 worker sekaligus setelah 8 menit kerja.

Padahal 504 itu PERSIS peristiwa yang sama dengan timeout soket kita sendiri —
upstream tak menjawab tepat waktu. Bedanya cuma SIAPA yang melaporkan: proxy di
depan target, bukan socket kita. Timeout soket sudah ditangani benar (kecilkan
batch, pertahankan identitas); 504 harus ikut jalur itu.

502/503/429 = server sibuk/overload: layak diulang dengan backoff, bukan
dimatikan. Sisanya (400/401/403/404/500) memang jawaban sungguhan dan tetap
fatal — kunci salah, URL salah, atau SQL-nya cacat.
"""
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D

from test_retry_policy import _FakeSecurity, _tarik


# --- klasifikasi status ---------------------------------------------------

def test_504_is_a_timeout():
    """Gateway bilang upstream kehabisan waktu — sama dengan timeout kita."""
    assert D.http_failure_kind(504) == "timeout"


def test_busy_statuses_are_retryable():
    for s in (502, 503, 429):
        assert D.http_failure_kind(s) == "retry", s


def test_real_answers_stay_fatal():
    for s in (400, 401, 403, 404, 500, 422):
        assert D.http_failure_kind(s) is None, s


def test_2xx_is_not_a_failure():
    assert D.http_failure_kind(200) is None


# --- Tarik.query ----------------------------------------------------------

GW = "<html><head><title>504 Gateway Timeout</title></head><body></body></html>"


def test_504_raises_query_timeout_so_the_batch_shrinks():
    sec = _FakeSecurity([(504, GW)])
    with pytest.raises(D.QueryTimeout):
        _tarik(sec).query("SELECT 1")
    assert sec.calls == 1, "jangan ulangi SQL raksasa yang sama"
    assert sec.identities == 0, "circuit sehat jangan dibuang"


def test_504_is_not_a_runtime_error():
    """RuntimeError = fatal di worker_loop; itu yang membunuh 20 worker."""
    sec = _FakeSecurity([(504, GW)])
    try:
        _tarik(sec).query("SELECT 1")
    except D.QueryTimeout:
        pass
    except RuntimeError:
        pytest.fail("504 tak boleh jadi RuntimeError — itu fatal")


def test_503_is_retried_then_succeeds():
    sec = _FakeSecurity([(503, "busy"), (200, '{"ok":1}')])
    assert _tarik(sec).query("SELECT 1") == {"ok": 1}
    assert sec.calls == 2


def test_502_gives_up_as_runtime_error_after_retries():
    sec = _FakeSecurity([(502, "bad gw"), (502, "bad gw"), (502, "bad gw")])
    with pytest.raises(RuntimeError):
        _tarik(sec, retries=2).query("SELECT 1")
    assert sec.calls == 3


def test_400_fails_immediately_without_retrying():
    """Jawaban sungguhan: mengulanginya cuma membakar waktu."""
    sec = _FakeSecurity([(400, '{"detail":"SQL salah"}')])
    with pytest.raises(RuntimeError) as e:
        _tarik(sec, retries=2).query("SELECT 1")
    assert sec.calls == 1
    assert "SQL salah" in str(e.value)


def test_fatal_message_still_names_the_status():
    sec = _FakeSecurity([(403, "nope")])
    with pytest.raises(RuntimeError) as e:
        _tarik(sec).query("SELECT 1")
    assert "HTTP 403" in str(e.value)
