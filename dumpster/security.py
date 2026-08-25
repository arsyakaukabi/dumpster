#!/usr/bin/env python3
"""
Layer security/anonimitas — modul mandiri (versi hardened).

Berisi SEMUA hal terkait penyamaran trafik HTTP, terpisah dari logika dump:
  - transport: urllib+PySocks (default) ATAU curl_cffi (TLS-impersonation)
  - proxy / Tor (SOCKS5/5h/4/4a/HTTP)
  - rotasi IDENTITAS (circuit/exit + cookie jar + UA) — bukan sekadar UA
  - jitter (jeda acak antar request; uniform atau eksponensial)
  - OPSEC linter (memperingatkan/menolak identifier yang menempel ke diri asli)

Tiga layer fingerprint yang ditangani:
  IP      -> proxy/Tor (butuh proxy REMOTE; Tor = socks5h://127.0.0.1:9050)
  TLS JA3 -> curl_cffi impersonate=chromeXXX (urllib = JA3 python, ketahuan)
  Header  -> curl_cffi mengirim header browser lengkap & konsisten

Filosofi (diringkas dari diskusi desain):
  - Lapisan jaringan menyamarkan DARI MANA request datang. OPSEC menjaga agar
    tak ada NAMA tertulis di dalam surat. Keduanya harus jalan bersama.
  - "1 identitas" = circuit/exit sendiri + cookie jar BERSIH + fingerprint yang
    KONSISTEN & UMUM. Ketiganya berganti berbarengan. Memakai ulang Session yang
    sama membawa cookie/ETag lintas-identitas -> server mengkorelasikan walau IP
    beda.
  - IP berganti per identitas; fingerprint TLS justru TIDAK diacak (menyatu
    dengan kerumunan). UA stabil dalam satu identitas (browser tak ganti UA
    tiap request).
  - verify=True default. Tanpa verifikasi sertifikat, exit node jahat bisa MITM
    dan jaminan Tor hilang.

Dipakai OPSIONAL oleh dumpster (blind_dump_http.py).

Config via env (semua opsional):
    TARIK_PROXY            socks5h://host:port | socks5:// | socks4a:// | http://
    TARIK_TOR             true -> paksa proxy ke Tor (socks5h://127.0.0.1:9050)
    TARIK_TOR_PROXY       override URL SOCKS Tor
    TARIK_IMPERSONATE     profil curl_cffi. DISARANKAN pakai ALIAS yang auto
                          mengikuti versi terbaru & tak pernah basi/invalid:
                          chrome | safari | chrome_android | safari_ios.
                          Boleh DAFTAR dipisah ',' utk dirotasi per identitas,
                          mis. "chrome,safari". Versi pin juga boleh (chrome131,
                          safari17_0) tapi HARUS yang didukung curl_cffi-mu;
                          Edge praktis TIDAK tersedia di curl_cffi. Cek target:
                          python3 -c "import curl_cffi.requests as r;
                          print(r.BrowserType.__members__.keys())"
    TARIK_ISOLATE         true/false -> stream isolation per identitas
                          (default: true bila Tor). Tiap identitas pakai user
                          SOCKS acak -> Tor (IsolateSOCKSAuth) bikin circuit baru.
    TARIK_ROTATE_EVERY    int -> ganti identitas tiap N request (0=off)
    TARIK_ROTATE_MODE     isolate (default) | newnym
    TARIK_TOR_CONTROL     host:port control port Tor (default 127.0.0.1:9051)
    TARIK_TOR_CONTROL_PW  password control port (untuk mode newnym)
    TARIK_OPSEC_STRICT    true -> TOLAK request yang membawa identifier
    TARIK_JITTER_MIN / TARIK_JITTER_MAX   detik
    TARIK_JITTER_DIST     uniform (default) | exp
    TARIK_ROTATE_UA       true/false (mode urllib)
    TARIK_USER_AGENTS     daftar UA dipisah '|'
    TARIK_HEADERS         header tambahan dipisah ';'
    TARIK_VERIFY          true (default) | false  -> verifikasi sertifikat TLS

Jalankan langsung untuk self-test NYATA (menembak endpoint, bukan cetak config):
    TARIK_TOR=true python3 security.py --selftest
"""

import os
import re
import sys
import ssl
import gzip
import json
import time
import zlib
import random
import socket
import warnings
import urllib.request
import urllib.error


# ---------------------------------------------------------------------------
# Util & konstanta
# ---------------------------------------------------------------------------
def env_bool(name, default=False):
    val = os.environ.get(name)
    return default if val is None else val.strip().lower() in (
        "1", "true", "yes", "on")


def _warn(msg):
    print(f"[security][WARN] {msg}", file=sys.stderr)


def _is_impersonate_error(e):
    """Deteksi error 'impersonate target tak didukung' lintas-versi curl_cffi
    tanpa import tipe spesifik (path-nya beda antar versi)."""
    return ("impersonat" in type(e).__name__.lower()
            or "impersonat" in str(e).lower())


_VERIFY_OFF_WARNED = False


def _warn_verify_off():
    global _VERIFY_OFF_WARNED
    if not _VERIFY_OFF_WARNED:
        _warn("verifikasi sertifikat TLS DIMATIKAN (verify=False). "
              "Exit node jahat bisa MITM trafikmu — jaminan Tor hilang. "
              "Pakai hanya untuk endpoint internal tepercaya.")
        warnings.warn("TLS certificate verification disabled", stacklevel=2)
        _VERIFY_OFF_WARNED = True


# UA pool default: SATU keluarga OS (Windows) + Chrome terkini.
# Catatan: jaga agar versi ini tetap current & umum. Mengaku jadi browser lawas
# yang sudah langka di populasi justru jadi fingerprint tersendiri. Di mode
# impersonate, UA diisi curl_cffi (pool ini hanya relevan untuk mode urllib).
DEFAULT_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

TOR_DEFAULT = "socks5h://127.0.0.1:9050"
TOR_CONTROL_DEFAULT = "127.0.0.1:9051"

# Nilai TARIK_IMPERSONATE yang berarti "matikan curl_cffi, pakai urllib polos".
IMPERSONATE_OFF = {"off", "none", "no", "0", "false", "urllib"}
# Profil default. Alias (bukan versi pin) supaya tak pernah basi/invalid.
#
# 'tor145' sempat dipakai sebagai default khusus Tor — secara teori menyatu
# lebih baik (JA3 Chrome yang keluar dari exit node Tor itu kombinasi anomali).
# DIUKUR di sini, profil itu gagal TLS secara INTERMITEN persis di
# check.torproject.org, URL yang dipakai pretest — dan pretest yang gagal
# menggugurkan worker. 'chrome' 21/21 sukses pada pengukuran yang sama, jadi
# reliabilitas gerbang anonimitas menang. 'tor145' tetap bisa dipilih eksplisit.
DEFAULT_PROFILE = "chrome"

_CURL_AVAILABLE = None


def curl_cffi_available():
    """True bila curl_cffi bisa diimpor. Dicache — impor dicoba sekali saja."""
    global _CURL_AVAILABLE
    if _CURL_AVAILABLE is None:
        try:
            import curl_cffi.requests  # noqa: F401
            _CURL_AVAILABLE = True
        except ImportError:
            _CURL_AVAILABLE = False
    return _CURL_AVAILABLE


def resolve_impersonate(explicit, curl_available, is_tor=False):
    """Pilih profil TLS-impersonation.

    curl_cffi adalah transport CEPAT (libcurl -> koneksi keep-alive + gzip
    otomatis); urllib membuka TCP+TLS BARU tiap request, yang di atas Tor
    berarti stream baru + handshake 3-hop tiap kali. Karena itu impersonation
    kini DEFAULT, bukan opt-in — dan sekaligus menutup layer JA3.

    Kembalikan None (=> urllib) hanya bila curl_cffi tak ada, atau operator
    sengaja mematikannya lewat TARIK_IMPERSONATE=off.
    """
    if explicit and str(explicit).strip().lower() in IMPERSONATE_OFF:
        return None
    if explicit:
        return explicit
    if not curl_available:
        return None
    return DEFAULT_PROFILE


def close_session(sess):
    """Tutup sesi beserta socket keep-alive-nya, bila transport mendukung.
    Wajib saat rotasi identitas: koneksi yang masih menganggur dari identitas
    lama bisa dipakai ulang -> dua 'identitas' mendarat di exit node yang sama
    dan bisa dikorelasikan."""
    if sess is None:
        return
    closer = getattr(sess, "close", None)
    if closer is None:
        return
    try:
        closer()
    except Exception:  # noqa: BLE001 — penutupan best-effort
        pass

_PROXY_SCHEMES = {
    # scheme : (socks_type_name, remote_dns)
    "socks5":  ("SOCKS5", False),
    "socks5h": ("SOCKS5", True),
    "socks4":  ("SOCKS4", False),
    "socks4a": ("SOCKS4", True),
    "http":    ("HTTP",   False),
    "https":   ("HTTP",   False),
}

_SOCKS_SCHEMES = ("socks5", "socks5h", "socks4", "socks4a")

# OPSEC: header & pola yang menempel ke identitas asli.
SENSITIVE_HEADERS = {
    "authorization", "cookie", "proxy-authorization", "x-api-key", "api-key",
    "apikey", "x-auth-token", "x-csrf-token", "x-xsrf-token",
    "x-amz-security-token", "x-access-token", "x-session-token",
}
_LEAK_ORIGIN_HEADERS = {"referer", "origin", "x-forwarded-for", "x-real-ip"}
_BEARER_RE = re.compile(r"\bBearer\s+\S+", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_LONGTOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")


class OpsecViolation(Exception):
    """Request diblokir karena membawa identifier (mode strict)."""


# ---------------------------------------------------------------------------
# Proxy parsing & stream isolation
# ---------------------------------------------------------------------------
class Proxy:
    def __init__(self, type, host, port, rdns, user, password, scheme):
        self.type = type
        self.host = host
        self.port = port
        self.rdns = rdns
        self.user = user
        self.password = password
        self.scheme = scheme


def parse_proxy(url):
    """socks5h://[user:pass@]host:port -> Proxy (butuh PySocks)."""
    if not url:
        return None
    import socks  # PySocks
    m = re.match(
        r"^(?P<scheme>\w+)://"
        r"(?:(?P<user>[^:@/]+):(?P<pw>[^@/]*)@)?"
        r"(?P<host>[^:/]+):(?P<port>\d+)/?$", url.strip())
    if not m:
        raise ValueError(f"format proxy tak valid: {url!r} "
                         f"(pakai mis. socks5h://127.0.0.1:9050)")
    scheme = m.group("scheme").lower()
    if scheme not in _PROXY_SCHEMES:
        raise ValueError(f"skema proxy tak didukung: {scheme} "
                         f"(pilih: {', '.join(_PROXY_SCHEMES)})")
    type_name, rdns = _PROXY_SCHEMES[scheme]
    ptype = getattr(socks, type_name)
    return Proxy(ptype, m.group("host"), int(m.group("port")), rdns,
                 m.group("user"), m.group("pw"), scheme)


def with_socks_user(url, user, pw="x"):
    """Sisipkan/ganti kredensial SOCKS untuk memicu stream isolation Tor
    (IsolateSOCKSAuth). Hanya untuk skema SOCKS; skema lain dikembalikan apa
    adanya (HTTP proxy tak punya konsep ini, & creds palsu bisa bikin gagal)."""
    m = re.match(r"^(?P<scheme>\w+)://(?P<rest>.+)$", url or "")
    if not m or m.group("scheme").lower() not in _SOCKS_SCHEMES:
        return url
    scheme = m.group("scheme").lower()
    rest = m.group("rest")
    if "@" in rest:  # buang creds lama
        rest = rest.split("@", 1)[1]
    return f"{scheme}://{user}:{pw}@{rest}"


def signal_newnym(control_addr=TOR_CONTROL_DEFAULT, password=None, timeout=10):
    """Minta Tor membangun ulang SEMUA circuit (SIGNAL NEWNYM) lewat control
    port. Mendukung null-auth & password-auth. Untuk cookie-auth, pakai `stem`.
    Catatan: Tor membatasi laju NEWNYM (~10 dtk) -> untuk rotasi sering,
    stream isolation lebih halus."""
    host, _, port = control_addr.partition(":")
    with socket.create_connection((host, int(port or 9051)), timeout) as s:
        def cmd(c):
            s.sendall((c + "\r\n").encode())
            return s.recv(2048).decode("utf-8", "replace")
        auth = f'AUTHENTICATE "{password}"' if password else "AUTHENTICATE"
        r = cmd(auth)
        if not r.startswith("250"):
            raise RuntimeError(f"auth control port gagal: {r.strip()} "
                               f"(butuh password? cookie-auth perlu stem)")
        r = cmd("SIGNAL NEWNYM")
        if not r.startswith("250"):
            raise RuntimeError(f"NEWNYM ditolak: {r.strip()}")
        try:
            cmd("QUIT")
        except OSError:
            pass


def socks_handlers(proxy, ctx):
    """Handler urllib HTTP/HTTPS via SOCKS (PySocks), TLS dibungkus sendiri.
    Pengganti sockshandler.SocksiPyHandler yang rusak di Python 3.12."""
    import http.client
    import socks

    class _HTTPSConn(http.client.HTTPSConnection):
        def connect(self):
            sock = socks.create_connection(
                (self.host, self.port), timeout=self.timeout,
                proxy_type=proxy.type, proxy_addr=proxy.host,
                proxy_port=proxy.port, proxy_rdns=proxy.rdns,
                proxy_username=proxy.user, proxy_password=proxy.password)
            self.sock = ctx.wrap_socket(sock, server_hostname=self.host)

    class _HTTPConn(http.client.HTTPConnection):
        def connect(self):
            self.sock = socks.create_connection(
                (self.host, self.port), timeout=self.timeout,
                proxy_type=proxy.type, proxy_addr=proxy.host,
                proxy_port=proxy.port, proxy_rdns=proxy.rdns,
                proxy_username=proxy.user, proxy_password=proxy.password)

    class _HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_HTTPSConn, req)

    class _HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_HTTPConn, req)

    return [_HTTPSHandler(), _HTTPHandler()]


def _make_ctx(verify):
    if verify:
        return ssl.create_default_context()
    _warn_verify_off()
    return ssl._create_unverified_context()


# ---------------------------------------------------------------------------
# Session — abstraksi transport. request() -> (status_code, body_text).
# Tidak melempar untuk error HTTP; caller cek status.
# ---------------------------------------------------------------------------
def plain_opener(verify=True):
    ctx = _make_ctx(verify)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))


def _content_encoding(resp):
    """Ambil Content-Encoding dari respons urllib (atau HTTPError)."""
    hdrs = getattr(resp, "headers", None)
    if hdrs is None:
        return None
    try:
        return hdrs.get("Content-Encoding")
    except AttributeError:
        return None


def _decode_body(raw, encoding):
    """Dekompres body sesuai Content-Encoding lalu decode UTF-8.
    Header yang bohong/rusak tidak fatal — kembalikan byte apa adanya."""
    enc = (encoding or "").strip().lower()
    if enc in ("gzip", "x-gzip"):
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            pass
    elif enc == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)   # deflate mentah
            except zlib.error:
                pass
    return raw.decode("utf-8", "replace")


class UrllibSession:
    """Transport urllib (opsional lewat SOCKS handlers). Tanpa cookie jar.

    CATATAN KECEPATAN: urllib tidak menyatukan koneksi — tiap request buka
    TCP+TLS baru (di atas Tor: stream baru + handshake 3-hop). Ini jalur
    FALLBACK; jalur cepat adalah CurlCffiSession. Lihat resolve_impersonate().
    """
    def __init__(self, opener):
        self.opener = opener
        self.kind = "urllib"

    def request(self, method, url, data=None, headers=None, timeout=60):
        hdrs = dict(headers or {})
        # Tawar kompresi bila caller belum menentukan. Gratis kalau server tak
        # mendukung; hemat besar kalau mendukung (JSON baris DB sangat mampat).
        if not any(k.lower() == "accept-encoding" for k in hdrs):
            hdrs["Accept-Encoding"] = "gzip, deflate"
        req = urllib.request.Request(
            url, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return (getattr(r, "status", 200),
                        _decode_body(r.read(), _content_encoding(r)))
        except urllib.error.HTTPError as e:
            return e.code, _decode_body(e.read(), _content_encoding(e))

    def close(self):
        try:
            self.opener.close()
        except Exception:  # noqa: BLE001 — best-effort
            pass


class CurlCffiSession:
    """Transport curl_cffi: TLS-impersonation + (opsional) proxy/Tor.
    Satu instance = satu cookie jar. Identitas baru -> instance baru."""
    def __init__(self, impersonate, proxy_url=None, verify=True):
        from curl_cffi import requests as _cc  # lazy
        if not verify:
            _warn_verify_off()
        self.kind = f"curl_cffi(impersonate={impersonate})"
        proxies = ({"http": proxy_url, "https": proxy_url}
                   if proxy_url else None)
        self.s = _cc.Session(impersonate=impersonate, proxies=proxies,
                             verify=verify)

    def request(self, method, url, data=None, headers=None, timeout=60):
        r = self.s.request(method, url, data=data, headers=headers,
                           timeout=timeout)
        return r.status_code, r.text

    def close(self):
        try:
            self.s.close()
        except Exception:  # noqa: BLE001 — best-effort
            pass


def plain_session(verify=True):
    return UrllibSession(plain_opener(verify))


# ---------------------------------------------------------------------------
# OPSEC linter
# ---------------------------------------------------------------------------
def _body_text(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    if isinstance(data, str):
        return data
    try:
        return json.dumps(data, default=str)
    except (TypeError, ValueError):
        return str(data)


def opsec_scan(headers, data=None):
    """Kembalikan daftar temuan identifier yang berpotensi menautkan request ke
    identitas asli. Heuristik (bisa false-positive) — niatnya memaksa audit."""
    findings = []
    headers = headers or {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in SENSITIVE_HEADERS:
            findings.append(f"header '{k}' = identifier (auth/cookie/api-key) "
                            f"— ini secara harfiah 'kamu' bagi server")
        if kl in _LEAK_ORIGIN_HEADERS:
            findings.append(f"header '{k}' membocorkan asal/konteks: {str(v)[:40]}")
        if _BEARER_RE.search(str(v)):
            findings.append(f"header '{k}' mengandung token Bearer")
    blob = " ".join(str(v) for v in headers.values()) + " " + _body_text(data)
    m = _EMAIL_RE.search(blob)
    if m:
        findings.append(f"terdeteksi email: {m.group(0)}")
    m = _LONGTOKEN_RE.search(_body_text(data))
    if m:
        findings.append(f"terdeteksi token/ID panjang di body: {m.group(0)[:12]}… "
                        f"(cek apakah ini session/identifier)")
    return findings


# ---------------------------------------------------------------------------
# SecurityLayer — konfigurasi & penerap per-request
# ---------------------------------------------------------------------------
class SecurityLayer:
    def __init__(self, proxy_url=None, rotate_ua=True, ua_pool=None,
                 jitter=(0.0, 0.0), extra_headers=None, impersonate=None,
                 rng=None, debug=False, verify=True, is_tor=False,
                 isolate_streams=None, rotate_every=0, rotate_mode="isolate",
                 control_addr=TOR_CONTROL_DEFAULT, control_pw=None,
                 opsec_strict=False, jitter_dist="uniform",
                 impersonate_pool=None):
        self.proxy_url = proxy_url
        self.rotate_ua = rotate_ua
        self.ua_pool = list(ua_pool) if ua_pool else list(DEFAULT_UA_POOL)
        self.jitter = jitter
        self.jitter_dist = jitter_dist
        self.extra_headers = dict(extra_headers or {})
        self.is_tor = is_tor
        # impersonate_pool: daftar profil curl_cffi untuk dirotasi per identitas
        # (UA + JA3 berganti BERBARENGAN & tetap konsisten). impersonate =
        # profil aktif saat ini (diambil dari pool bila ada).
        self.impersonate_pool = list(impersonate_pool) if impersonate_pool else None
        _explicit = (impersonate
                     or (self.impersonate_pool[0]
                         if self.impersonate_pool else None))
        # Impersonation kini DEFAULT (bukan opt-in): curl_cffi memberi koneksi
        # keep-alive + gzip, sekaligus menutup layer JA3. Lihat
        # resolve_impersonate() untuk alasannya.
        self.impersonate = resolve_impersonate(
            _explicit, curl_available=curl_cffi_available(), is_tor=is_tor)
        if self.impersonate is None:
            self.impersonate_pool = None    # 'off' mematikan pool juga
        self.rng = rng or random.Random()
        self.debug = debug
        self.verify = verify
        # stream isolation: default aktif bila Tor (Tor menerima user SOCKS apa
        # pun untuk IsolateSOCKSAuth). Untuk SOCKS non-Tor, default mati supaya
        # creds palsu tak bikin auth gagal.
        self.isolate_streams = (is_tor if isolate_streams is None
                                else isolate_streams)
        self.rotate_every = int(rotate_every or 0)
        self.rotate_mode = rotate_mode
        self.control_addr = control_addr
        self.control_pw = control_pw
        self.opsec_strict = opsec_strict

        self.count = 0            # total request (lintas identitas) — introspeksi
        self._req_count = 0       # request sejak identitas terakhir
        self._identity_n = 0
        self._session = None
        self._current_ua = None
        # URL proxy identitas aktif (sudah termasuk kredensial SOCKS untuk
        # stream isolation). Disimpan supaya reset_connection() bisa membangun
        # socket baru di CIRCUIT YANG SAMA.
        self._current_proxy = None

        if (self.rotate_ua and not self.impersonate
                and not self.rotate_every and not self.isolate_streams):
            _warn("rotate_ua aktif tanpa rotasi IP/identitas: satu IP berganti "
                  "UA = anomali. Set TARIK_ROTATE_EVERY atau matikan rotate_ua.")

    def _log(self, msg):
        if self.debug:
            print(f"[security][debug] {msg}", file=sys.stderr)

    # --- transport ---
    def build_opener(self, verify=None, proxy_url=None):
        verify = self.verify if verify is None else verify
        ctx = _make_ctx(verify)
        proxy_url = self.proxy_url if proxy_url is None else proxy_url
        handlers = [urllib.request.ProxyHandler({})]
        if proxy_url:
            handlers += socks_handlers(parse_proxy(proxy_url), ctx)
        else:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        return urllib.request.build_opener(*handlers)

    def _build_session(self, proxy_url, verify):
        if self.impersonate:
            try:
                return CurlCffiSession(self.impersonate, proxy_url, verify)
            except ImportError as e:
                raise RuntimeError(
                    "curl_cffi belum terpasang untuk --impersonate. "
                    "Install: pip install --break-system-packages curl_cffi"
                ) from e
        return UrllibSession(self.build_opener(verify, proxy_url))

    def make_session(self, verify=None):
        """Backward-compat: satu session tanpa rotasi/isolation.
        Untuk alur yang merotasi identitas, pakai fetch() / new_identity()."""
        verify = self.verify if verify is None else verify
        self._current_ua = self._pick_ua()
        self._current_proxy = self.proxy_url
        self._session = self._build_session(self.proxy_url, verify)
        return self._session

    # --- identitas (bundel: exit + cookie jar bersih + UA) ---
    def _iso_proxy_url(self):
        if self.isolate_streams and self.proxy_url:
            user = f"id{self.rng.randrange(1_000_000)}"
            return with_socks_user(self.proxy_url, user)
        return self.proxy_url

    def new_identity(self, verify=None):
        """Identitas BARU yang utuh: Session baru (cookie jar bersih) + exit
        baru (stream isolation atau NEWNYM) + UA baru. Inilah unit rotasi yang
        benar — bukan sekadar ganti string proxy."""
        verify = self.verify if verify is None else verify
        self._identity_n += 1
        self._req_count = 0
        # rotasi profil impersonate -> UA & JA3 berganti BERBARENGAN & konsisten
        if self.impersonate_pool:
            self.impersonate = self.rng.choice(self.impersonate_pool)
        self._current_ua = self._pick_ua()

        if self.rotate_mode == "newnym" and self.is_tor:
            try:
                signal_newnym(self.control_addr, self.control_pw)
                self._log("NEWNYM terkirim (semua circuit dibangun ulang)")
            except Exception as e:  # noqa: BLE001 — laporkan, jangan fatal
                _warn(f"NEWNYM gagal ({e}); lanjut tanpa rotasi circuit penuh")
            proxy = self.proxy_url
        else:
            proxy = self._iso_proxy_url()

        # build session; bila profil impersonate tak didukung curl_cffi versimu,
        # coba profil lain di pool (sekali) daripada crash di tengah dump.
        # Sesi LAMA ditutup hanya SETELAH yang baru jadi — kalau build gagal,
        # kita masih pegang sesi yang berfungsi.
        previous = self._session
        try:
            self._session = self._build_session(proxy, verify)
        except Exception as e:  # noqa: BLE001
            if self.impersonate_pool and len(self.impersonate_pool) > 1:
                bad = self.impersonate
                self.impersonate_pool = [p for p in self.impersonate_pool
                                         if p != bad]
                _warn(f"profil '{bad}' gagal ({e}); dibuang dari pool, coba lain")
                self.impersonate = self.rng.choice(self.impersonate_pool)
                self._session = self._build_session(proxy, verify)
            else:
                raise
        self._current_proxy = proxy
        if previous is not self._session:
            close_session(previous)
        prof = f" profil={self.impersonate}" if self.impersonate else ""
        self._log(f"identitas #{self._identity_n} via {proxy}{prof} "
                  f"(ua={self._current_ua[:30]!r})")
        return self._session

    def reset_connection(self, verify=None):
        """Socket + TLS baru TANPA ganti identitas: kredensial SOCKS (jadi juga
        circuit Tor), cookie jar, UA, dan profil impersonate dipertahankan.

        Dipakai saat koneksi keep-alive mati di tengah jalan. Membuang circuit
        yang sehat dalam situasi itu justru memperlambat — membangun circuit
        baru jauh lebih mahal daripada membuka ulang satu stream."""
        verify = self.verify if verify is None else verify
        if self._session is None:
            return self.new_identity(verify)
        previous = self._session
        self._session = self._build_session(self._current_proxy, verify)
        close_session(previous)
        self._log("koneksi dibangun ulang (identitas & circuit tetap)")
        return self._session

    def _ensure_session(self, verify=None):
        if self._session is None:
            self.new_identity(verify)
        return self._session

    def maybe_rotate(self):
        if (self.rotate_every and self._session is not None
                and self._req_count >= self.rotate_every):
            self._log(f"rotasi: {self._req_count} request tercapai")
            self.new_identity()

    # --- entrypoint terkelola (rotasi + opsec + jitter + request) ---
    def fetch(self, method, url, data=None, headers=None, timeout=60,
              verify=None):
        self.maybe_rotate()
        sess = self._ensure_session(verify)

        hdrs = self.headers()
        if headers:
            hdrs.update(headers)

        findings = opsec_scan(hdrs, data)
        if findings:
            for f in findings:
                _warn("OPSEC: " + f)
            if self.opsec_strict:
                raise OpsecViolation(
                    "request diblokir (TARIK_OPSEC_STRICT): "
                    + "; ".join(findings))

        self.wait()
        try:
            status, body = sess.request(method, url, data=data, headers=hdrs,
                                        timeout=timeout)
        except Exception as e:  # noqa: BLE001
            # ImpersonateError biasanya muncul saat REQUEST (bukan saat Session
            # dibuat). Buang profil yang gagal, ganti, lalu coba SEKALI lagi.
            if not _is_impersonate_error(e):
                raise
            bad = self.impersonate
            if self.impersonate_pool:
                self.impersonate_pool = [p for p in self.impersonate_pool
                                         if p != bad] or None
            if not self.impersonate_pool:
                # tak ada alternatif pin -> alias 'chrome' (auto versi terbaru,
                # paling aman & tak pernah basi)
                self.impersonate = "chrome"
                _warn(f"impersonate '{bad}' tak didukung curl_cffi-mu & pool "
                      f"habis; fallback ke alias 'chrome'. Pakai alias "
                      f"(chrome/safari) agar tak pernah invalid.")
            else:
                _warn(f"impersonate '{bad}' tak didukung; dibuang dari pool, "
                      f"coba profil lain.")
            self.new_identity()  # rebuild session (exit + profil baru)
            status, body = self._session.request(method, url, data=data,
                                                 headers=self.headers(),
                                                 timeout=timeout)
        self._req_count += 1
        self.count += 1
        return status, body

    # --- per-request ---
    def _pick_ua(self):
        if not self.rotate_ua:
            return self.ua_pool[0]
        return self.rng.choice(self.ua_pool)

    def pick_ua(self):
        # UA stabil DALAM satu identitas (browser asli tak ganti UA tiap req).
        if self._current_ua is None:
            self._current_ua = self._pick_ua()
        return self._current_ua

    def headers(self):
        # Mode impersonate: biarkan curl_cffi mengisi header browser (UA,
        # sec-ch-ua, Accept, Accept-Encoding) agar konsisten dgn JA3.
        if self.impersonate:
            h = {}
        else:
            h = {
                "User-Agent": self.pick_ua(),
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
            }
        h.update(self.extra_headers)
        return h

    def wait(self):
        lo, hi = self.jitter
        if not hi or hi <= 0:
            return 0.0
        lo = min(lo, hi)
        if self.jitter_dist == "exp":
            # eksponensial -> lebih menyerupai jeda manusia drpd uniform yg rata
            mean = (lo + hi) / 2 or hi
            d = self.rng.expovariate(1.0 / max(mean, 1e-6))
            d = max(lo, min(hi, d))
        else:
            d = self.rng.uniform(lo, hi)
        if d > 0:
            time.sleep(d)
        return d

    # --- introspeksi ---
    def transport_name(self):
        if self.impersonate and self.impersonate_pool:
            return (f"curl_cffi (rotasi {len(self.impersonate_pool)} profil: "
                    f"{', '.join(self.impersonate_pool)})")
        return (f"curl_cffi (impersonate={self.impersonate})"
                if self.impersonate else "urllib + PySocks")

    def describe(self):
        lo, hi = self.jitter
        return (
            f"transport : {self.transport_name()}\n"
            f"proxy     : {self.proxy_url or 'TIDAK ADA (langsung)'}"
            f"{'  <-- Tor' if self.is_tor else ''}\n"
            f"verify    : {self.verify}"
            f"{'  <-- BAHAYA: MITM mungkin' if not self.verify else ''}\n"
            f"isolate   : {self.isolate_streams} (mode={self.rotate_mode})\n"
            f"rotate    : tiap {self.rotate_every} req"
            f"{' (off)' if not self.rotate_every else ''}\n"
            f"rotateUA  : {self.rotate_ua if not self.impersonate else 'n/a (curl_cffi)'}"
            f" (pool={len(self.ua_pool)} UA)\n"
            f"jitter    : {lo:.3f}-{hi:.3f} dtk/req ({self.jitter_dist})"
            f"{' (nonaktif)' if not hi else ''}\n"
            f"opsec     : {'STRICT (tolak)' if self.opsec_strict else 'warn'}\n"
            f"headers+  : {self.extra_headers or '-'}")

    def selftest_text(self, endpoint="-"):
        lines = ["=== Konfigurasi layer security ===",
                 f"endpoint: {endpoint}", self.describe()]
        # audit header statik untuk identifier (tanpa kirim apa pun)
        f = opsec_scan(self.extra_headers)
        if f:
            lines.append("\n[OPSEC] temuan di extra_headers:")
            lines += [f"  ! {x}" for x in f]
        if not self.impersonate:
            lines.append("\nUA aktif (stabil per identitas):")
            lines.append("  - " + self.pick_ua()[:72])
        else:
            lines.append("\n(UA & header browser di-handle curl_cffi agar "
                         "konsisten dengan fingerprint TLS)")
        return "\n".join(lines)

    # --- self-test NYATA: menembak situs cek, melaporkan apa yg terlihat ---
    def selftest_live(self, reveal_real_ip=True, verify=None, real_ip=None,
                      light=False):
        """Tembak situs pengecekan. Return (teks_laporan, ok_bool).
        ok=False bila: tidak lewat Tor padahal harusnya, atau IP exit == IP asli
        (anonimitas IP gagal).

        light=True -> HANYA check.torproject.org, yang sudah memberi IsTor DAN
        IP exit sekaligus; itulah gerbang anonimitas sesungguhnya. ipinfo hanya
        menduplikasi IP, dan JA3 identik untuk semua worker sehingga cukup
        diverifikasi sekali di pretest global. Dipakai untuk pretest PER-WORKER,
        di mana 3 situs x N worker berarti puluhan round-trip Tor sebelum
        sebaris data pun diambil."""
        out = ["=== Self-test LIVE (menembak situs cek) ==="]
        sess = self.new_identity(verify)  # identitas segar untuk tes
        ok = True

        def _get(s, url):
            t0 = time.monotonic()
            try:
                st, body = s.request("GET", url, headers=self.headers(),
                                     timeout=30)
                dt = time.monotonic() - t0
                try:
                    return st, json.loads(body), dt
                except (ValueError, TypeError):
                    return st, body, dt
            except Exception as e:  # noqa: BLE001
                return None, f"ERROR: {e}", time.monotonic() - t0

        # 1) konfirmasi lewat Tor + IP exit
        st, j, dt = _get(sess, "https://check.torproject.org/api/ip")
        exit_ip = None
        if isinstance(j, dict):
            exit_ip = j.get("IP")
            is_tor = j.get("IsTor")
            if self.is_tor and not is_tor:
                ok = False
            mark = "OK" if is_tor else "BUKAN TOR (!)"
            out.append(f"[1] check.torproject.org ({dt:.1f}s) -> "
                       f"IsTor={is_tor} IP={exit_ip}  [{mark}]")
        else:
            if self.is_tor:
                ok = False
            out.append(f"[1] check.torproject.org -> {j}")

        # 2) IP/ISP/geo yang terlihat oleh situs (dilewati di mode ringan:
        #    IP exit sudah didapat dari langkah [1])
        if not light:
            st, j, dt = _get(sess, "https://ipinfo.io/json")
            if isinstance(j, dict):
                out.append(f"[2] ipinfo.io ({dt:.1f}s) -> ip={j.get('ip')} "
                           f"org={j.get('org')} loc={j.get('country')}")
            else:
                out.append(f"[2] ipinfo.io -> {j}")

        # 3) bandingkan dgn IP ASLI. Jika real_ip dioper (mode multi-worker),
        #    JANGAN hit langsung lagi — pakai nilai itu (hindari bongkar N kali).
        if real_ip is None and reveal_real_ip and self.proxy_url:
            _warn("selftest: menghubungi ipinfo.io TANPA proxy untuk ambil IP "
                  "asli (membongkar IP aslimu ke ipinfo sekali).")
            st, j, dt = _get(plain_session(verify=True),
                             "https://ipinfo.io/json")
            real_ip = j.get("ip") if isinstance(j, dict) else None
        if real_ip is not None:
            if exit_ip is None:
                # TIDAK TAHU bukan berarti BERBEDA. Membandingkan IP asli dengan
                # None selalu menghasilkan "berbeda" -> jaminan PALSU di baris
                # paling penting seluruh tool. Gagal secara eksplisit.
                ok = False
                verdict = "TAK BISA DIPASTIKAN (!) — IP exit tak terbaca"
            elif not real_ip or real_ip == exit_ip:
                ok = False
                verdict = "SAMA (!) — yang terlihat target adalah IP ASLImu"
            else:
                verdict = "BERBEDA (bagus)"
            out.append(f"[3] IP asli={real_ip} vs exit={exit_ip} -> {verdict}")
        elif not self.proxy_url:
            ok = False
            out.append("[3] TANPA proxy -> situs melihat IP ASLImu (tak anonim)")
        elif self.is_tor:
            # IP asli tak terbaca, tapi IsTor=True (langkah [1]) sudah bukti
            # positif sendiri — kalau tidak, [1] pasti sudah menggagalkan.
            out.append("[3] IP asli tak terbaca; IsTor=True sudah jadi bukti "
                       "positif")
        else:
            # Proxy non-Tor: tak ada sinyal setara IsTor. Tanpa IP asli sebagai
            # pembanding, TIDAK ADA yang benar-benar terverifikasi.
            ok = False
            out.append("[3] TAK BISA DIPASTIKAN (!) — IP asli tak terbaca dan "
                       "proxy non-Tor tak memberi bukti apa pun")

        # 4) fingerprint TLS via browserleaks (dilewati di mode ringan: JA3
        #    identik untuk semua worker -> cukup diperiksa sekali secara global)
        if not light:
            st, j, dt = _get(sess, "https://tls.browserleaks.com/json")
            if isinstance(j, dict):
                ja3 = j.get("ja3_hash") or j.get("ja3")
                ja3n = j.get("ja3n_hash")
                ja4 = j.get("ja4")
                ua = j.get("user_agent", "")
                hint = ("menyerupai browser (impersonate aktif)"
                        if self.impersonate
                        else "JA3 kemungkinan 'python' (mode urllib) — "
                             "mudah dideteksi")
                out.append(f"[4] tls.browserleaks.com ({dt:.1f}s) -> "
                           f"ja3={ja3} ja3n={ja3n} ja4={ja4}\n"
                           f"    ua-terlihat={ua[:60]!r}\n"
                           f"    {hint}")
            else:
                out.append(f"[4] tls.browserleaks.com -> {j}")

        out.append("--- verdict: " + ("OK (anonimitas IP aktif)" if ok
                                       else "GAGAL (lihat tanda ! di atas)"))
        return "\n".join(out), ok


# ---------------------------------------------------------------------------
# Pembangun dari env / CLI
# ---------------------------------------------------------------------------
def from_env(proxy=None, tor=False, tor_proxy=None, jitter=None,
             rotate_ua=None, impersonate=None, seed=None, debug=False,
             extra_headers=None, verify=None, isolate=None, rotate_every=None,
             rotate_mode=None, opsec_strict=None, jitter_dist=None):
    """Bangun SecurityLayer dari env TARIK_*; argumen (CLI) menimpa env."""
    rng = random.Random(seed) if seed is not None else random.Random()

    proxy_url = proxy or os.environ.get("TARIK_PROXY") or None
    use_tor = tor or env_bool("TARIK_TOR", False)
    if use_tor:
        proxy_url = (tor_proxy or os.environ.get("TARIK_TOR_PROXY")
                     or TOR_DEFAULT)
    is_tor = bool(use_tor or (proxy_url and "127.0.0.1:9050" in proxy_url))

    # TARIK_IMPERSONATE boleh berisi DAFTAR profil dipisah ',' -> dirotasi
    # per identitas (UA & JA3 ganti bareng). Satu nilai = perilaku lama.
    imp_raw = impersonate or os.environ.get("TARIK_IMPERSONATE") or ""
    imp_list = [x.strip() for x in imp_raw.split(",") if x.strip()]
    imp = imp_list[0] if imp_list else None
    imp_pool = imp_list if len(imp_list) > 1 else None

    if jitter:
        lo, _, hi = jitter.partition(",")
        jt = (float(lo or 0), float(hi or lo or 0))
    else:
        jt = (float(os.environ.get("TARIK_JITTER_MIN", "0") or 0),
              float(os.environ.get("TARIK_JITTER_MAX", "0") or 0))
    jdist = (jitter_dist or os.environ.get("TARIK_JITTER_DIST", "uniform")
             or "uniform").lower()

    # CLI menimpa env DUA ARAH (bisa paksa-aktif maupun paksa-nonaktif).
    rotate = (env_bool("TARIK_ROTATE_UA", True) if rotate_ua is None
              else rotate_ua)

    ua_env = os.environ.get("TARIK_USER_AGENTS", "").strip()
    pool = [u.strip() for u in ua_env.split("|") if u.strip()] or None

    eh = dict(extra_headers or {})
    for part in os.environ.get("TARIK_HEADERS", "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            eh[k.strip()] = v.strip()

    vrf = (env_bool("TARIK_VERIFY", True) if verify is None else verify)
    # isolate: CLI > env > None (None = SecurityLayer pakai default = is_tor)
    if isolate is not None:
        iso = isolate
    elif os.environ.get("TARIK_ISOLATE") is not None:
        iso = env_bool("TARIK_ISOLATE", True)
    else:
        iso = None
    rev = (rotate_every if rotate_every is not None
           else int(os.environ.get("TARIK_ROTATE_EVERY", "0") or 0))
    rmode = (rotate_mode or os.environ.get("TARIK_ROTATE_MODE", "isolate")
             or "isolate").lower()
    ctrl = os.environ.get("TARIK_TOR_CONTROL", TOR_CONTROL_DEFAULT)
    ctrl_pw = os.environ.get("TARIK_TOR_CONTROL_PW") or None
    strict = (opsec_strict if opsec_strict is not None
              else env_bool("TARIK_OPSEC_STRICT", False))

    return SecurityLayer(
        proxy_url=proxy_url, rotate_ua=rotate, ua_pool=pool, jitter=jt,
        extra_headers=eh, impersonate=imp, rng=rng, debug=debug, verify=vrf,
        is_tor=is_tor, isolate_streams=iso, rotate_every=rev, rotate_mode=rmode,
        control_addr=ctrl, control_pw=ctrl_pw, opsec_strict=strict,
        jitter_dist=jdist, impersonate_pool=imp_pool)


def pretest_with_retry(security, real_ip=None, tries=3, light=False, log=None):
    """Jalankan pretest anonimitas; tiap kegagalan -> identitas (exit) BARU lalu
    coba lagi. Return (teks_laporan_terakhir, ok).

    Exit node yang lambat atau masuk blocklist situs itu LUMRAH di Tor. Kalau
    satu kegagalan langsung menggugurkan seluruh run, satu-satunya jalan keluar
    yang tersisa bagi operator adalah --force — persis refleks berbahaya yang
    gerbang ini ada untuk mencegah. Ganti exit dulu, baru menyerah.

    `real_ip` diambil sekali oleh pemanggil (capture_real_ip) dan dipakai ulang
    di semua percobaan, supaya IP asli tak dibongkar berkali-kali."""
    log = log or (lambda *a, **k: None)
    tries = max(1, int(tries))
    text, ok = "", False
    for attempt in range(1, tries + 1):
        text, ok = security.selftest_live(reveal_real_ip=False, real_ip=real_ip,
                                          light=light)
        if ok:
            return text, True
        if attempt < tries:
            log(f"pretest gagal (percobaan {attempt}/{tries}) — ganti exit node "
                f"lalu coba lagi", "!")
            security.new_identity()
    return text, False


def capture_real_ip(timeout=20):
    """Ambil IP publik asli SEKALI (koneksi langsung). Untuk dioper ke pretest
    tiap worker agar tak membongkar IP berulang. None bila gagal."""
    try:
        sess = plain_session(verify=True)
        _, body = sess.request("GET", "https://ipinfo.io/json", timeout=timeout)
        return json.loads(body).get("ip")
    except Exception as e:  # noqa: BLE001
        _warn("gagal ambil IP asli untuk pembanding pretest (" + type(e).__name__ + "); perbandingan IP dilewati — verifikasi anonimitas jadi kurang kuat.")
        return None


def _main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="Layer security/anonimitas.")
    p.add_argument("--selftest", action="store_true",
                   help="self-test NYATA: tembak endpoint & laporkan IP/JA3")
    p.add_argument("--config", action="store_true",
                   help="cetak konfigurasi saja (tanpa kirim)")
    p.add_argument("--tor", action="store_true", help="paksa pakai Tor")
    p.add_argument("--proxy", help="URL proxy (socks5h://...)")
    p.add_argument("--impersonate", help="target curl_cffi (mis. chrome131)")
    p.add_argument("--no-reveal-ip", action="store_true",
                   help="jangan hit langsung utk bandingkan IP asli")
    p.add_argument("--debug", action="store_true")
    a = p.parse_args(argv)

    sec = from_env(proxy=a.proxy, tor=a.tor, impersonate=a.impersonate,
                   debug=a.debug)
    if a.config or not a.selftest:
        print(sec.selftest_text())
    if a.selftest:
        print()
        print(sec.selftest_live(reveal_real_ip=not a.no_reveal_ip))
    return 0


if __name__ == "__main__":
    sys.exit(_main())