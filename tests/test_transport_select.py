# tests/test_transport_select.py
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import security as S


# --- resolve_impersonate: pilih profil transport -------------------------

def test_no_explicit_profile_defaults_to_chrome_when_curl_available():
    assert S.resolve_impersonate(None, curl_available=True, is_tor=False) == "chrome"


def test_over_tor_also_defaults_to_chrome():
    """'tor145' sempat dicoba sebagai default di atas Tor (secara teori menyatu
    lebih baik: JA3 Chrome dari exit node Tor itu kombinasi anomali). DIUKUR,
    profil itu gagal TLS secara intermiten justru di check.torproject.org — URL
    yang dipakai PRETEST, yang menggugurkan worker setelah 3 kegagalan.
    'chrome' 21/21 sukses di pengukuran yang sama. Reliabilitas gerbang
    anonimitas menang; 'tor145' tetap bisa dipakai eksplisit."""
    assert S.resolve_impersonate(None, curl_available=True, is_tor=True) == "chrome"


def test_falls_back_to_urllib_when_curl_missing():
    assert S.resolve_impersonate(None, curl_available=False, is_tor=True) is None


def test_explicit_profile_is_respected():
    assert S.resolve_impersonate("chrome131", curl_available=True,
                                 is_tor=True) == "chrome131"


def test_explicit_off_forces_urllib():
    """Escape hatch: TARIK_IMPERSONATE=off -> transport urllib polos."""
    for val in ("off", "none", "urllib", "OFF"):
        assert S.resolve_impersonate(val, curl_available=True, is_tor=False) is None


def test_security_layer_applies_default_profile():
    sec = S.SecurityLayer(proxy_url="socks5h://127.0.0.1:9050", is_tor=True)
    assert sec.impersonate == "chrome"


# --- lifecycle sesi: tutup koneksi lama saat rotasi identitas -------------

class _FakeSession:
    def __init__(self, tag):
        self.tag = tag
        self.kind = "fake"
        self.closed = False

    def close(self):
        self.closed = True


def _stub_builder(sec):
    """Ganti _build_session dgn pabrik fake; kembalikan daftar sesi terbuat."""
    made = []

    def build(proxy_url, verify):
        s = _FakeSession(len(made))
        made.append(s)
        return s

    sec._build_session = build
    return made


def test_new_identity_closes_previous_session():
    """Koneksi keep-alive dari identitas lama TIDAK boleh menganggur — socket
    yang tersisa bisa dipakai ulang lintas identitas -> korelasi exit node."""
    sec = S.SecurityLayer(proxy_url="socks5h://127.0.0.1:9050", is_tor=True)
    made = _stub_builder(sec)

    sec.new_identity()
    sec.new_identity()

    assert len(made) == 2
    assert made[0].closed is True, "sesi identitas lama harus ditutup"
    assert made[1].closed is False, "sesi aktif jangan ditutup"


def test_close_is_safe_when_session_has_no_close():
    """UrllibSession lama / sesi pihak ketiga tanpa close() jangan bikin crash."""
    sec = S.SecurityLayer()

    class _NoClose:
        kind = "noclose"

    seq = [_NoClose(), _NoClose()]
    sec._build_session = lambda proxy_url, verify: seq.pop(0)
    sec.new_identity()
    sec.new_identity()          # tidak boleh raise


def test_urllib_session_has_close():
    sess = S.plain_session(verify=True)
    sess.close()                # tidak boleh raise
