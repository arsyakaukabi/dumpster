# tests/test_pretest_light.py
"""Pretest per-worker sebelumnya menembak 3 situs, sampai 3x, tiap worker —
puluhan round-trip Tor sebelum sebaris data pun diambil.

Gerbang anonimitas yang sebenarnya cuma dua hal: (a) benar lewat Tor, (b) IP
exit != IP asli. check.torproject.org memberi KEDUANYA dalam satu request.
Verifikasi JA3 (browserleaks) sama untuk semua worker, jadi cukup sekali di
pretest global — bukan per worker.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P
import security as S

TOR_URL = "https://check.torproject.org/api/ip"

_CANNED = {
    TOR_URL: {"IsTor": True, "IP": "9.9.9.9"},
    "https://ipinfo.io/json": {"ip": "9.9.9.9", "org": "Tor", "country": "NL"},
    "https://tls.browserleaks.com/json": {"ja3_hash": "abc", "user_agent": "x"},
}


class _RecordingSession:
    def __init__(self, canned=None):
        self.urls = []
        self.canned = canned or _CANNED

    def request(self, method, url, data=None, headers=None, timeout=60):
        self.urls.append(url)
        return 200, json.dumps(self.canned.get(url, {}))

    def close(self):
        pass


def _layer(session):
    sec = S.SecurityLayer(proxy_url="socks5h://127.0.0.1:9050", is_tor=True)
    sec._build_session = lambda proxy_url, verify: session
    return sec


def test_light_pretest_hits_only_the_tor_check():
    sess = _RecordingSession()
    text, ok = _layer(sess).selftest_live(reveal_real_ip=False,
                                          real_ip="1.2.3.4", light=True)
    assert sess.urls == [TOR_URL]
    assert ok is True


def test_full_pretest_still_hits_all_three_sites():
    sess = _RecordingSession()
    text, ok = _layer(sess).selftest_live(reveal_real_ip=False,
                                          real_ip="1.2.3.4")
    assert len(sess.urls) == 3
    assert TOR_URL in sess.urls
    assert "https://tls.browserleaks.com/json" in sess.urls


def test_light_pretest_fails_when_exit_ip_equals_real_ip():
    """Gerbang utama harus tetap menggigit di mode ringan."""
    sess = _RecordingSession()
    text, ok = _layer(sess).selftest_live(reveal_real_ip=False,
                                          real_ip="9.9.9.9", light=True)
    assert ok is False


def test_unknown_exit_ip_is_never_reported_as_anonymous():
    """exit=None berarti kita TIDAK TAHU IP exit-nya. Membandingkannya dengan
    IP asli selalu menghasilkan 'berbeda' — jaminan PALSU pada baris paling
    penting di seluruh tool. Tidak tahu = gagal."""
    canned = dict(_CANNED)
    canned[TOR_URL] = {"IsTor": True}          # menjawab, tapi tanpa field IP
    sess = _RecordingSession(canned)
    text, ok = _layer(sess).selftest_live(reveal_real_ip=False,
                                          real_ip="1.2.3.4", light=True)
    assert ok is False
    assert "bagus" not in text.lower()


def test_tor_without_readable_real_ip_still_passes_on_istor_signal():
    """IP asli kadang tak terbaca (ipinfo memblokir/jaringan rewel). Dengan Tor
    itu masih aman: IsTor=True adalah bukti positif tersendiri."""
    sess = _RecordingSession()
    text, ok = _layer(sess).selftest_live(reveal_real_ip=False, real_ip=None,
                                          light=True)
    assert ok is True


def test_plain_proxy_without_readable_real_ip_cannot_verify_anything():
    """Proxy non-Tor tak punya sinyal setara IsTor. Kalau IP asli juga tak
    terbaca, TIDAK ADA yang terverifikasi — jangan lolos diam-diam."""
    sec = S.SecurityLayer(proxy_url="socks5h://127.0.0.1:1080", is_tor=False)
    sess = _RecordingSession()
    sec._build_session = lambda proxy_url, verify: sess
    text, ok = sec.selftest_live(reveal_real_ip=False, real_ip=None, light=True)
    assert ok is False


def test_light_pretest_fails_when_not_actually_on_tor():
    canned = dict(_CANNED)
    canned[TOR_URL] = {"IsTor": False, "IP": "9.9.9.9"}
    sess = _RecordingSession(canned)
    text, ok = _layer(sess).selftest_live(reveal_real_ip=False,
                                          real_ip="1.2.3.4", light=True)
    assert ok is False


# --- pretest_worker memakai mode ringan ----------------------------------

class _FakeSecurity:
    def __init__(self, results):
        self.results = list(results)
        self.light_flags = []
        self.rotations = 0

    def selftest_live(self, reveal_real_ip=True, verify=None, real_ip=None,
                      light=False):
        self.light_flags.append(light)
        return "laporan", self.results.pop(0)

    def new_identity(self):
        self.rotations += 1


def test_pretest_worker_uses_light_mode():
    sec = _FakeSecurity([True])
    assert P.pretest_worker(sec, real_ip="1.2.3.4") is True
    assert sec.light_flags == [True], "per-worker harus mode ringan"
    assert sec.rotations == 0


def test_pretest_worker_rotates_and_retries_on_failure():
    sec = _FakeSecurity([False, True])
    assert P.pretest_worker(sec, real_ip="1.2.3.4", tries=3) is True
    assert sec.rotations == 1


def test_pretest_worker_gives_up_after_tries():
    sec = _FakeSecurity([False, False])
    assert P.pretest_worker(sec, real_ip="1.2.3.4", tries=2) is False


def test_pretest_worker_can_be_disabled_explicitly():
    """--no-pretest sebelumnya hanya melewati pretest GLOBAL; gerbang per-worker
    tetap jalan, jadi flag-nya berbohong dan mode paralel mustahil diuji di
    lingkungan tanpa exit anonim sungguhan. Default TETAP menyala."""
    sec = _FakeSecurity([])          # akan IndexError kalau sampai dipanggil
    assert P.pretest_worker(sec, real_ip=None, enabled=False) is True
    assert sec.light_flags == []


# --- pretest global: satu exit buruk jangan memaksa --force ---------------

def test_global_pretest_retries_with_new_exit_before_failing():
    """Exit node yang diblokir/lambat itu LUMRAH. Menggugurkan seluruh run pada
    percobaan pertama mendorong operator memakai --force — persis refleks yang
    berbahaya. Ganti exit dulu, baru menyerah."""
    sec = _FakeSecurity([False, True])
    text, ok = S.pretest_with_retry(sec, real_ip="1.2.3.4", tries=3)
    assert ok is True
    assert sec.rotations == 1


def test_global_pretest_gives_up_after_tries_without_extra_rotation():
    sec = _FakeSecurity([False, False, False])
    text, ok = S.pretest_with_retry(sec, real_ip="1.2.3.4", tries=3)
    assert ok is False
    assert sec.rotations == 2, "jangan rotasi setelah percobaan terakhir"


def test_global_pretest_is_full_not_light():
    """Pretest global tetap memverifikasi JA3 sekali — itu yang membuat pretest
    per-worker boleh ringan."""
    sec = _FakeSecurity([True])
    S.pretest_with_retry(sec, real_ip="1.2.3.4")
    assert sec.light_flags == [False]
