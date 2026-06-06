#!/usr/bin/env python3
"""
Uji anonimitas transport dumpster terhadap 3 layer fingerprint:
  - IP/lokasi   : ipinfo.io/json
  - header HTTP : httpbin.org/headers
  - TLS (JA3)   : check.ja3.zone   (peet.ws sering down)

Memakai transport ASLI script (modul security.py):
  --mode plain  -> plain_session (urllib, header minimal) — TANPA security
  --mode secure -> SecurityLayer.from_env().make_session()
                   (baca TARIK_PROXY / TARIK_TOR / TARIK_IMPERSONATE dari env)

Contoh:
  python3 anon_check.py --mode plain
  python3 anon_check.py --mode secure                       # urllib + UA rotation
  TARIK_TOR=true TARIK_IMPERSONATE=chrome124 python3 anon_check.py --mode secure
"""

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DUMP = os.path.join(os.path.dirname(HERE), "dumpster")
sys.path.insert(0, DUMP)

import security as S  # noqa: E402

IP_URL = "https://ipinfo.io/json"
HDR_URL = "https://httpbin.org/headers"
JA3_ZONE = "https://check.ja3.zone/json"


def mask_ip(ip):
    parts = str(ip).split(".")
    return f"{parts[0]}.{parts[1]}.x.x" if len(parts) == 4 else str(ip)[:6] + "…"


def build(mode, seed):
    if mode == "secure":
        sl = S.from_env(seed=seed)
        return sl.make_session(verify=True), sl
    return S.plain_session(verify=True), None


def get(session, headers, url, timeout=45):
    status, text = session.request("GET", url, headers=dict(headers),
                                   timeout=timeout)
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    return json.loads(text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["plain", "secure"], required=True)
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    session, sl = build(args.mode, args.seed)
    hdr = (lambda: sl.headers()) if sl else (lambda: {})

    label = sl.transport_name() if sl else "urllib (plain)"
    proxy = sl.proxy_url if sl else None
    print(f"===== MODE: {args.mode.upper()}  |  {label}"
          f"{'  via ' + proxy if proxy else '  (langsung)'} =====")

    # 1) IP / lokasi
    try:
        d = get(session, hdr(), IP_URL)
        print("[IP]   ip=%s  city=%s  region=%s  country=%s  org=%s"
              % (mask_ip(d.get("ip")), d.get("city"), d.get("region"),
                 d.get("country"), d.get("org")))
    except Exception as e:
        print(f"[IP]   ERR {e}")

    # 2) Header
    try:
        d = get(session, hdr(), HDR_URL)
        h = {k.lower(): v for k, v in d.get("headers", {}).items()}
        leaks = [k for k in ("x-forwarded-for", "via", "forwarded", "x-real-ip")
                 if k in h]
        print("[HDR]  user-agent      = %s" % h.get("user-agent"))
        print("       accept-encoding = %s" % h.get("accept-encoding"))
        print("       sec-ch-ua       = %s" % h.get("sec-ch-ua", "TIDAK ADA"))
        print("       header bocoran   = %s"
              % (", ".join(leaks) if leaks else "tidak ada"))
    except Exception as e:
        print(f"[HDR]  ERR {e}")

    # 3) TLS JA3
    try:
        d = get(session, hdr(), JA3_ZONE)
        print("[TLS]  ja3.zone hash = %s" % d.get("hash"))
        print("       cipher#1      = %s"
              % str(d.get("ciphers", "")).split(",")[0])
    except Exception as e:
        print(f"[TLS]  ERR {e}")


if __name__ == "__main__":
    main()
