# tests/test_urllib_gzip.py
"""Jalur urllib (fallback tanpa curl_cffi) harus ikut menawar kompresi.

Target asing tak bisa kita ubah, jadi ini murni oportunistik: kalau server
mengirim gzip kita hemat besar, kalau tidak tak ada ruginya. curl_cffi sudah
melakukan ini sendiri.
"""
import gzip
import os
import sys
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import security as S


# --- decoder murni --------------------------------------------------------

def test_decode_plain_body_passthrough():
    assert S._decode_body(b'{"a":1}', None) == '{"a":1}'


def test_decode_gzip_body():
    raw = gzip.compress(b'{"rows":[1,2,3]}')
    assert S._decode_body(raw, "gzip") == '{"rows":[1,2,3]}'


def test_decode_deflate_body():
    raw = zlib.compress(b'{"rows":[4,5]}')
    assert S._decode_body(raw, "deflate") == '{"rows":[4,5]}'


def test_decode_is_case_insensitive_and_tolerates_whitespace():
    raw = gzip.compress(b"ok")
    assert S._decode_body(raw, " GZIP ") == "ok"


def test_corrupt_compressed_body_falls_back_to_raw_decode():
    """Jangan meledak kalau header bohong — laporkan apa adanya."""
    assert S._decode_body(b"not actually gzip", "gzip") == "not actually gzip"


# --- integrasi UrllibSession ---------------------------------------------

class _FakeResp:
    def __init__(self, body, headers=None, status=200):
        self._body = body
        self.headers = headers or {}
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeOpener:
    def __init__(self, resp):
        self.resp = resp
        self.seen = []

    def open(self, req, timeout=None):
        self.seen.append(req)
        return self.resp

    def close(self):
        pass


def test_urllib_session_advertises_gzip():
    opener = _FakeOpener(_FakeResp(b"hi"))
    sess = S.UrllibSession(opener)
    sess.request("POST", "https://x/tarik", data=b"{}", headers={})
    ae = opener.seen[0].get_header("Accept-encoding")
    assert ae and "gzip" in ae.lower()


def test_urllib_session_decompresses_gzip_response():
    body = gzip.compress(b'{"ok":true}')
    opener = _FakeOpener(_FakeResp(body, {"Content-Encoding": "gzip"}))
    sess = S.UrllibSession(opener)
    status, text = sess.request("POST", "https://x/tarik", data=b"{}")
    assert status == 200
    assert text == '{"ok":true}'


def test_caller_supplied_accept_encoding_is_not_overridden():
    opener = _FakeOpener(_FakeResp(b"hi"))
    sess = S.UrllibSession(opener)
    sess.request("POST", "https://x/tarik", data=b"{}",
                 headers={"Accept-Encoding": "identity"})
    assert opener.seen[0].get_header("Accept-encoding") == "identity"
