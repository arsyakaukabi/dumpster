#!/usr/bin/env python3
"""
Layer security/anonimitas — modul mandiri.

Berisi SEMUA hal terkait penyamaran trafik HTTP, terpisah dari logika dump:
  - transport: urllib+PySocks (default) ATAU curl_cffi (TLS-impersonation)
  - proxy / Tor (SOCKS5/5h/4/4a/HTTP)
  - rotasi User-Agent (mode urllib) — pada mode impersonate, header browser
    diisi oleh curl_cffi sendiri agar konsisten dengan JA3
  - jitter (jeda acak antar request)

Tiga layer fingerprint yang ditangani:
  IP      -> proxy/Tor (butuh proxy REMOTE; Tor = socks5h://127.0.0.1:9050)
  TLS JA3 -> curl_cffi impersonate=chromeXXX (urllib = JA3 python, ketahuan)
  Header  -> curl_cffi mengirim header browser lengkap & konsisten

Dipakai OPSIONAL oleh dumpster (blind_dump_http.py).

Config via env (semua opsional):
    TARIK_PROXY        socks5h://host:port | socks5:// | socks4a:// | http://
    TARIK_TOR          true  -> paksa proxy ke Tor (socks5h://127.0.0.1:9050)
    TARIK_TOR_PROXY    override URL SOCKS Tor
    TARIK_IMPERSONATE  mis. chrome124 | chrome120 | edge101 | safari17_0
                       (mengaktifkan transport curl_cffi)
    TARIK_JITTER_MIN / TARIK_JITTER_MAX   detik
    TARIK_ROTATE_UA    true/false (mode urllib)
    TARIK_USER_AGENTS  daftar UA dipisah '|'
    TARIK_HEADERS      header tambahan dipisah ';'
"""

import os
import re
import ssl
import time
import random
import urllib.request
import urllib.error


def env_bool(name, default=False):
    val = os.environ.get(name)
    return default if val is None else val.strip().lower() in (
        "1", "true", "yes", "on")


DEFAULT_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 "
    "Firefox/125.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 "
    "Safari/604.1",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Edg/124.0.0.0",
]

TOR_DEFAULT = "socks5h://127.0.0.1:9050"

_PROXY_SCHEMES = {
    # scheme : (socks_type_name, remote_dns)
    "socks5":  ("SOCKS5", False),
    "socks5h": ("SOCKS5", True),
    "socks4":  ("SOCKS4", False),
    "socks4a": ("SOCKS4", True),
    "http":    ("HTTP",   False),
    "https":   ("HTTP",   False),
}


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


# ---------------------------------------------------------------------------
# Session — abstraksi transport. request() -> (status_code, body_text).
# Tidak melempar untuk error HTTP; caller cek status.
# ---------------------------------------------------------------------------
def plain_opener(verify=False):
    ctx = (ssl.create_default_context() if verify
           else ssl._create_unverified_context())
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))


class UrllibSession:
    """Transport urllib (opsional lewat SOCKS handlers)."""
    def __init__(self, opener):
        self.opener = opener
        self.kind = "urllib"

    def request(self, method, url, data=None, headers=None, timeout=60):
        req = urllib.request.Request(
            url, data=data, headers=headers or {}, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return getattr(r, "status", 200), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")


class CurlCffiSession:
    """Transport curl_cffi dengan TLS-impersonation + (opsional) proxy/Tor."""
    def __init__(self, impersonate, proxy_url=None, verify=False):
        from curl_cffi import requests as _cc  # lazy
        self.kind = f"curl_cffi(impersonate={impersonate})"
        proxies = ({"http": proxy_url, "https": proxy_url} if proxy_url else None)
        self.s = _cc.Session(impersonate=impersonate, proxies=proxies,
                             verify=verify)

    def request(self, method, url, data=None, headers=None, timeout=60):
        r = self.s.request(method, url, data=data, headers=headers,
                           timeout=timeout)
        return r.status_code, r.text


def plain_session(verify=False):
    return UrllibSession(plain_opener(verify))


# ---------------------------------------------------------------------------
# SecurityLayer — konfigurasi & penerap per-request
# ---------------------------------------------------------------------------
class SecurityLayer:
    def __init__(self, proxy_url=None, rotate_ua=True, ua_pool=None,
                 jitter=(0.0, 0.0), extra_headers=None, impersonate=None,
                 rng=None, debug=False):
        self.proxy_url = proxy_url
        self.rotate_ua = rotate_ua
        self.ua_pool = list(ua_pool) if ua_pool else DEFAULT_UA_POOL
        self.jitter = jitter
        self.extra_headers = dict(extra_headers or {})
        self.impersonate = impersonate or None
        self.rng = rng or random.Random()
        self.debug = debug
        self.count = 0

    # --- transport ---
    def build_opener(self, verify=False):
        ctx = (ssl.create_default_context() if verify
               else ssl._create_unverified_context())
        handlers = [urllib.request.ProxyHandler({})]
        if self.proxy_url:
            handlers += socks_handlers(parse_proxy(self.proxy_url), ctx)
        else:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        return urllib.request.build_opener(*handlers)

    def make_session(self, verify=False):
        if self.impersonate:
            try:
                return CurlCffiSession(self.impersonate, self.proxy_url, verify)
            except ImportError as e:
                raise RuntimeError(
                    "curl_cffi belum terpasang untuk --impersonate. "
                    "Install: pip install --break-system-packages curl_cffi"
                ) from e
        return UrllibSession(self.build_opener(verify))

    # --- per-request ---
    def pick_ua(self):
        if not self.rotate_ua:
            return self.ua_pool[0]
        return self.rng.choice(self.ua_pool)

    def headers(self):
        # Mode impersonate: biarkan curl_cffi mengisi header browser (UA,
        # sec-ch-ua, Accept, Accept-Encoding gzip) agar konsisten dgn JA3.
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
        if hi and hi > 0:
            d = self.rng.uniform(min(lo, hi), hi)
            if d > 0:
                time.sleep(d)
            return d
        return 0.0

    # --- introspeksi ---
    def transport_name(self):
        return (f"curl_cffi (impersonate={self.impersonate})"
                if self.impersonate else "urllib + PySocks")

    def describe(self):
        lo, hi = self.jitter
        is_tor = self.proxy_url == TOR_DEFAULT
        return (f"transport: {self.transport_name()}\n"
                f"proxy    : {self.proxy_url or 'TIDAK ADA (langsung)'}"
                f"{'  <-- Tor' if is_tor else ''}\n"
                f"rotateUA : {self.rotate_ua if not self.impersonate else 'n/a (curl_cffi)'}"
                f" (pool={len(self.ua_pool)} UA)\n"
                f"jitter   : {lo:.3f}–{hi:.3f} detik/req"
                f"{' (nonaktif)' if not hi else ''}\n"
                f"headers+ : {self.extra_headers or '-'}")

    def selftest_text(self, endpoint="-"):
        lines = ["=== Konfigurasi layer security ===",
                 f"endpoint: {endpoint}", self.describe()]
        if not self.impersonate:
            lines.append("\nContoh 5 User-Agent:")
            for _ in range(5):
                lines.append("  - " + self.pick_ua()[:70])
        else:
            lines.append("\n(User-Agent & header browser di-handle curl_cffi "
                         "agar konsisten dengan fingerprint TLS)")
        lo, hi = self.jitter
        lines.append("\nContoh 5 jitter (detik):")
        lines.append("   " + (", ".join(f"{self.rng.uniform(lo, hi):.3f}"
                                         for _ in range(5)) if hi
                              else "(nonaktif)"))
        return "\n".join(lines)


def from_env(proxy=None, tor=False, tor_proxy=None, jitter=None,
             rotate_ua=None, impersonate=None, seed=None, debug=False,
             extra_headers=None):
    """Bangun SecurityLayer dari env TARIK_*; argumen (CLI) menimpa env."""
    rng = random.Random(seed) if seed is not None else random.Random()

    proxy_url = proxy or os.environ.get("TARIK_PROXY") or None
    if tor or env_bool("TARIK_TOR", False):
        proxy_url = (tor_proxy or os.environ.get("TARIK_TOR_PROXY")
                     or TOR_DEFAULT)

    imp = impersonate or os.environ.get("TARIK_IMPERSONATE") or None

    if jitter:
        lo, _, hi = jitter.partition(",")
        jt = (float(lo or 0), float(hi or lo or 0))
    else:
        jt = (float(os.environ.get("TARIK_JITTER_MIN", "0") or 0),
              float(os.environ.get("TARIK_JITTER_MAX", "0") or 0))

    env_rotate = env_bool("TARIK_ROTATE_UA", True)
    rotate = env_rotate if rotate_ua is None else (rotate_ua and env_rotate)

    ua_env = os.environ.get("TARIK_USER_AGENTS", "").strip()
    pool = [u.strip() for u in ua_env.split("|") if u.strip()] or None

    eh = dict(extra_headers or {})
    for part in os.environ.get("TARIK_HEADERS", "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            eh[k.strip()] = v.strip()

    return SecurityLayer(proxy_url=proxy_url, rotate_ua=rotate, ua_pool=pool,
                         jitter=jt, extra_headers=eh, impersonate=imp,
                         rng=rng, debug=debug)
