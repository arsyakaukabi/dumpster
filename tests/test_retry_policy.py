# tests/test_retry_policy.py
"""Kegagalan transient TIDAK semuanya sama.

Sebelumnya semua kegagalan memicu new_identity(): circuit yang sehat dibuang,
lalu batch raksasa yang sama diminta ulang -> timeout lagi, 3x, tabel ditunda.
Sekarang dibedakan: timeout = payload kebesaran (kecilkan batch, identitas
TETAP), koneksi putus = butuh socket baru (identitas & circuit TETAP), sisanya
baru rotasi identitas.
"""
import http.client
import os
import socket
import ssl
import sys
import urllib.error

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D
import security as S


# --- classify_failure -----------------------------------------------------

def test_socket_timeout_is_timeout():
    assert D.classify_failure(socket.timeout("timed out")) == "timeout"


def test_builtin_timeout_error_is_timeout():
    assert D.classify_failure(TimeoutError()) == "timeout"


def test_urlerror_wrapping_timeout_is_timeout():
    assert D.classify_failure(
        urllib.error.URLError(socket.timeout("timed out"))) == "timeout"


def test_curl_style_timeout_matched_by_name():
    """curl_cffi punya tipe exception sendiri per versi — cocokkan by nama."""
    exc = type("ConnectTimeout", (Exception,), {})("Operation timed out")
    assert D.classify_failure(exc) == "timeout"


def test_connection_reset_is_connection():
    assert D.classify_failure(ConnectionResetError()) == "connection"


def test_remote_disconnected_is_connection():
    assert D.classify_failure(
        http.client.RemoteDisconnected("closed")) == "connection"


def test_urlerror_wrapping_connection_reset_is_connection():
    assert D.classify_failure(
        urllib.error.URLError(ConnectionResetError())) == "connection"


def test_ssl_error_is_connection():
    assert D.classify_failure(ssl.SSLError("bad record mac")) == "connection"


def test_unknown_failure_is_other():
    assert D.classify_failure(ValueError("nonsense")) == "other"


# --- SecurityLayer.reset_connection --------------------------------------

class _FakeSession:
    def __init__(self, proxy):
        self.proxy = proxy
        self.kind = "fake"
        self.closed = False

    def close(self):
        self.closed = True


def _stub(sec):
    made = []

    def build(proxy_url, verify):
        s = _FakeSession(proxy_url)
        made.append(s)
        return s

    sec._build_session = build
    return made


def test_reset_connection_keeps_same_circuit():
    """Socket baru, TAPI kredensial SOCKS sama -> Tor pakai circuit yang sama.
    Ganti circuit di sini = buang jalur sehat tanpa alasan."""
    sec = S.SecurityLayer(proxy_url="socks5h://127.0.0.1:9050", is_tor=True)
    made = _stub(sec)
    sec.new_identity()
    first_proxy = made[0].proxy

    sec.reset_connection()

    assert len(made) == 2
    assert made[1].proxy == first_proxy, "circuit harus sama (SOCKS user sama)"
    assert made[0].closed is True, "socket lama harus ditutup"


def test_new_identity_changes_circuit():
    """Kontras: new_identity() memang HARUS ganti circuit."""
    sec = S.SecurityLayer(proxy_url="socks5h://127.0.0.1:9050", is_tor=True)
    made = _stub(sec)
    sec.new_identity()
    sec.new_identity()
    assert made[0].proxy != made[1].proxy


# --- Tarik.query: kebijakan retry ----------------------------------------

class _FakeSecurity:
    """Meniru SecurityLayer secukupnya untuk Tarik."""
    def __init__(self, failures):
        self.failures = list(failures)     # exception atau (status, text)
        self.proxy_url = "socks5h://127.0.0.1:9050"
        self.identities = 0
        self.resets = 0
        self.calls = 0

    def fetch(self, method, url, data=None, headers=None, timeout=60):
        self.calls += 1
        nxt = self.failures.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def new_identity(self):
        self.identities += 1

    def reset_connection(self):
        self.resets += 1


def _tarik(sec, retries=2):
    return D.Tarik("https://x/tarik", security=sec, retries=retries,
                   retry_wait=0.0)


def test_timeout_raises_query_timeout_without_rotating_identity():
    """Timeout = payload kebesaran. Minta ulang SQL yang sama percuma —
    serahkan ke pemanggil supaya batch dikecilkan."""
    sec = _FakeSecurity([socket.timeout("timed out")])
    with pytest.raises(D.QueryTimeout):
        _tarik(sec).query("SELECT 1")
    assert sec.calls == 1, "jangan ulangi query raksasa yang sama"
    assert sec.identities == 0, "circuit sehat jangan dibuang"


def test_connection_error_rebuilds_socket_and_retries_same_identity():
    sec = _FakeSecurity([ConnectionResetError(), (200, '{"ok":1}')])
    out = _tarik(sec).query("SELECT 1")
    assert out == {"ok": 1}
    assert sec.resets == 1, "harus bangun ulang koneksi"
    assert sec.identities == 0, "identitas/circuit tetap"


def test_unknown_failure_rotates_identity_then_retries():
    sec = _FakeSecurity([ValueError("weird"), (200, "[]")])
    assert _tarik(sec).query("SELECT 1") == []
    assert sec.identities == 1
    assert sec.resets == 0


def test_gives_up_after_configured_retries():
    sec = _FakeSecurity([ValueError("a"), ValueError("b"), ValueError("c")])
    with pytest.raises(ValueError):
        _tarik(sec, retries=2).query("SELECT 1")
    assert sec.calls == 3


def test_http_error_status_is_fatal_and_never_retried():
    sec = _FakeSecurity([(500, '{"detail":"boom"}')])
    with pytest.raises(RuntimeError):
        _tarik(sec).query("SELECT 1")
    assert sec.calls == 1
    assert sec.identities == 0
