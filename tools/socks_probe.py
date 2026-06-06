#!/usr/bin/env python3
"""
Probe SOCKS5 minimal untuk VALIDASI — bukan proxy produksi.

Menerima SOCKS5 (no-auth, CMD CONNECT), MENCATAT tiap target koneksi
(host:port) ke stderr, lalu merelay byte dua arah ke target.

Gunanya: membuktikan trafik dumpster benar-benar lewat proxy. Kalau di log
muncul `CONNECT localhost:8000`, berarti klien merutekan lewat probe ini,
bukan konek langsung.

Catatan: koneksi TLS bersifat end-to-end (klien<->server target), jadi probe
HANYA melihat host:port tujuan — bukan isi/header/User-Agent (terenkripsi).
- socks5h:// -> klien kirim NAMA host ("localhost") ke proxy (lihat di log)
- socks5://  -> klien resolve DNS lokal, kirim IP ke proxy

Pakai:
    python3 socks_probe.py --port 1080
"""

import argparse
import socket
import struct
import sys
import threading

LOCK = threading.Lock()
N = {"i": 0}


def log(msg):
    with LOCK:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()


def relay(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(client):
    try:
        # --- greeting: VER, NMETHODS, METHODS ---
        ver, nmeth = client.recv(2)
        if ver != 0x05:
            client.close()
            return
        client.recv(nmeth)                       # buang daftar metode
        client.sendall(b"\x05\x00")              # pilih NO-AUTH

        # --- request: VER, CMD, RSV, ATYP, ADDR, PORT ---
        ver, cmd, _rsv, atyp = client.recv(4)
        if atyp == 0x01:                         # IPv4
            host = socket.inet_ntoa(client.recv(4))
            shown = host
        elif atyp == 0x03:                       # domain (socks5h)
            ln = client.recv(1)[0]
            host = client.recv(ln).decode()
            shown = host + " (nama domain, resolve di proxy)"
        elif atyp == 0x04:                       # IPv6
            host = socket.inet_ntop(socket.AF_INET6, client.recv(16))
            shown = f"[{host}]"
        else:
            client.close()
            return
        port = struct.unpack("!H", client.recv(2))[0]

        with LOCK:
            N["i"] += 1
            idx = N["i"]
        log(f"[PROBE] #{idx} CONNECT {shown}:{port}")

        if cmd != 0x01:                          # hanya CONNECT
            client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
            client.close()
            return

        # sambung ke target
        try:
            target = socket.create_connection((host, port), timeout=10)
        except OSError as e:
            log(f"[PROBE] #{idx} gagal connect {host}:{port}: {e}")
            client.sendall(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
            client.close()
            return

        # balas sukses (BND.ADDR 0.0.0.0:0 cukup untuk CONNECT)
        client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")

        t1 = threading.Thread(target=relay, args=(client, target), daemon=True)
        t2 = threading.Thread(target=relay, args=(target, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except (OSError, ValueError) as e:
        log(f"[PROBE] error: {e}")
    finally:
        client.close()


def main():
    ap = argparse.ArgumentParser(description="Probe SOCKS5 pencatat (validasi)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1080)
    args = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(128)
    log(f"[PROBE] SOCKS5 listen di {args.host}:{args.port} — menunggu koneksi...")
    try:
        while True:
            client, _ = srv.accept()
            threading.Thread(target=handle, args=(client,), daemon=True).start()
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()


if __name__ == "__main__":
    main()
