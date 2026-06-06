# Layer Security — Isi & Cara Testing

Dokumen ini menjelaskan **isi** modul layer security (`dumpster/security.py`) dan
**cara mengujinya** memakai script reusable `tools/anon_check.py`.

> Konteks: layer ini menyamarkan trafik klien (dumpster) terhadap **server
> target**. "Anonim" bersifat relatif terhadap target — bukan absolut. Proxy/Tor
> tetap melihat tujuan koneksi; server target tetap mendekripsi & melihat isi SQL.

---

## 1. Isi layer security (`dumpster/security.py`)

Modul mandiri, dipakai **opsional** oleh dumpster. Tiga tanggung jawab: memilih
**transport**, menyiapkan **header per-request**, dan **jitter**.

### 1.1 Tiga layer fingerprint yang ditangani

| Layer | Ditutup oleh | Mekanisme |
|-------|--------------|-----------|
| **IP / lokasi** | proxy **remote** / **Tor** | SOCKS5h ke Tor daemon (`socks5h://127.0.0.1:9050`); DNS di-resolve sisi proxy (anti DNS-leak) |
| **TLS (JA3/JA4)** | **curl_cffi** impersonation | ClientHello meniru Chrome/Edge/Safari (BoringSSL + GREASE), bukan OpenSSL/Python |
| **Header HTTP** | curl_cffi (atau UA rotation) | curl_cffi mengirim set header browser lengkap & konsisten (`sec-ch-ua`, `Accept-Encoding: gzip…`) |

Yang **tidak** ditangani: pola perilaku (enumerasi `information_schema`) dan isi
SQL — itu di luar jangkauan transport.

### 1.2 Komponen utama

| Komponen | Peran |
|----------|-------|
| `DEFAULT_UA_POOL` | 8 User-Agent browser realistis (mode urllib) |
| `Proxy`, `parse_proxy(url)` | Parse `socks5h://[user:pass@]host:port` → objek proxy (PySocks) |
| `socks_handlers(proxy, ctx)` | Handler urllib HTTP/HTTPS via SOCKS (pengganti `sockshandler` yang rusak di Py3.12) |
| **`UrllibSession`** | Transport urllib (opsional lewat SOCKS). `request()` → `(status, text)` |
| **`CurlCffiSession`** | Transport curl_cffi: TLS-impersonation + proxy/Tor |
| `plain_opener` / `plain_session` | Transport polos (tanpa security) |
| **`SecurityLayer`** | Kelas inti: simpan konfigurasi + `make_session()`, `headers()`, `wait()` |
| `from_env(...)` | Factory: bangun `SecurityLayer` dari env `TARIK_*` (flag CLI menimpa env) |

### 1.3 Abstraksi `Session`

Semua transport mengekspos antarmuka sama sehingga dumpster tak peduli memakai
yang mana:

```python
session.request(method, url, data=None, headers=None, timeout=60) -> (status_code, body_text)
```

`make_session(verify)` memilih:
- `impersonate` diisi  → `CurlCffiSession` (menutup TLS + header sekaligus)
- selain itu           → `UrllibSession` (lewat SOCKS bila `proxy_url` ada)

### 1.4 `SecurityLayer` — field & method

```
proxy_url, impersonate, jitter=(lo,hi), rotate_ua, ua_pool, extra_headers, rng, debug, count

make_session(verify)  -> Session (urllib / curl_cffi)
headers()             -> dict per-request (impersonate -> {} agar curl_cffi yang isi)
wait()                -> tidur acak [min,max] detik (jitter), return durasi
describe()/selftest_text() -> introspeksi konfigurasi
```

### 1.5 Konfigurasi (env `TARIK_*` / flag CLI)

| Env | Flag | Arti | Default |
|-----|------|------|---------|
| `TARIK_TOR` | `--tor` | rute lewat Tor (`socks5h://127.0.0.1:9050`) | off |
| `TARIK_TOR_PROXY` | `--tor-port` | override URL/port SOCKS Tor | 9050 |
| `TARIK_PROXY` | `--proxy` | proxy manual (alternatif Tor) | — |
| `TARIK_IMPERSONATE` | `--impersonate` | target curl_cffi (`chrome124`, `edge101`, `safari17_0`…) | — |
| `TARIK_JITTER_MIN/MAX` | `--jitter min,max` | jeda acak antar request | 0 |
| `TARIK_ROTATE_UA` | `--no-rotate-ua` | rotasi UA (mode urllib) | true |
| `TARIK_USER_AGENTS` | — | pool UA custom (dipisah `\|`) | pool bawaan |
| `TARIK_HEADERS` | — | header tambahan (`K: V; K2: V2`) | — |

**Dependency:** `python3-socks` (urllib proxy), `tor` (apt), `curl_cffi`
(`pip install --break-system-packages curl_cffi`).

### 1.6 Aktivasi dari dumpster

Layer security **opsional**. Aktif bila salah satu diberikan: `--secure`,
`--tor`, `--impersonate`, `--proxy`, `--jitter`, `--no-rotate-ua`. Paksa nonaktif:
`--no-secure`.

```bash
# lokal (Tor TIDAK bisa localhost) → impersonate saja
python3 blind_dump_http.py --impersonate chrome124 --db seed_random_db

# remote publik → full anonim
python3 blind_dump_http.py --tor --impersonate chrome124 --verify \
    --endpoint https://target/tarik --db namadb
```

> ⚠️ **Tor tidak menjangkau `localhost`** — exit node tak bisa balik ke
> `127.0.0.1`-mu. `--tor` hanya untuk endpoint **remote publik**.

---

## 2. Testing layer security (`tools/anon_check.py`)

Script reusable untuk menguji **apa yang dilihat server eksternal** di tiga layer
fingerprint. Memakai **transport asli** dari `security.py` (bukan tiruan), jadi
hasilnya mewakili persis apa yang dumpster kirim.

### 2.1 Apa yang diuji

| Target | Layer | Yang dilihat |
|--------|-------|--------------|
| `ipinfo.io/json` | IP/lokasi | IP publik, kota, negara, ASN/org |
| `httpbin.org/headers` | Header | User-Agent, Accept-Encoding, sec-ch-ua, header bocoran (XFF/Via) |
| `check.ja3.zone/json` | TLS | JA3 hash + cipher suite urutan-pertama |

### 2.2 Mode

```bash
# TANPA layer security (transport polos)
python3 tools/anon_check.py --mode plain

# DENGAN layer security — baca env TARIK_* (TOR/IMPERSONATE/PROXY)
python3 tools/anon_check.py --mode secure
```

`--mode secure` memanggil `security.from_env()`, jadi konfigurasi diberikan lewat
env saat menjalankan:

```bash
# UA rotation saja (urllib)
python3 tools/anon_check.py --mode secure

# TLS-impersonation Chrome (tanpa proxy)
TARIK_IMPERSONATE=chrome124 python3 tools/anon_check.py --mode secure

# Tor + impersonation (full stack)
TARIK_TOR=true TARIK_IMPERSONATE=chrome124 python3 tools/anon_check.py --mode secure
```

### 2.3 Uji perbandingan 3-arah (rekomendasi)

Jalankan ketiganya berurutan dan bandingkan:

```bash
cd tools
echo "## PLAIN";                  env -u TARIK_TOR -u TARIK_IMPERSONATE python3 anon_check.py --mode plain
echo "## SECURE urllib";          env -u TARIK_TOR -u TARIK_IMPERSONATE python3 anon_check.py --mode secure
echo "## SECURE Tor+impersonate"; TARIK_TOR=true TARIK_IMPERSONATE=chrome124 python3 anon_check.py --mode secure
```

### 2.4 Cara membaca hasil (baseline tervalidasi)

| | IP | User-Agent | accept-encoding | sec-ch-ua | JA3 hash |
|---|---|---|---|---|---|
| **plain** | asli (mis. `103.3.x.x` ID) | `Python-urllib/3.12` | `identity` | — | `d39e1be3…2bc968` |
| **secure urllib** | asli | Chrome (palsu) | `identity` ❌ | — ❌ | `d39e1be3…2bc968` ❌ |
| **Tor + chrome124** | exit node (mis. `192.42.x.x` NL) | Chrome/124 | `gzip, deflate, br, zstd` | ✅ ada | `54525eaa…` (Chrome) |

**Patokan lulus:**
- **IP** berubah dari IP asli → exit node? (butuh Tor/proxy remote; proxy lokal TIDAK mengubah IP)
- **JA3 hash** ≠ `d39e1be3241d516b1f714bd47c2bc968` (itu sidik OpenSSL/Python)? Saat
  impersonate, hash **berubah-ubah tiap koneksi** — itu **autentik** (Chrome
  mengacak nilai GREASE), bukan bug.
- **Header** konsisten: UA Chrome **diiringi** `sec-ch-ua` + `accept-encoding: gzip…`?
  (UA browser tanpa header ini = kontradiksi yang menandai otomasi.)
- **header bocoran**: `x-forwarded-for`/`via` muncul hanya bila pakai **HTTP proxy**;
  SOCKS/Tor tidak menambahnya.

### 2.5 Uji proxy tanpa internet (offline)

`tools/socks_probe.py` = proxy SOCKS5 mini yang **mencatat tiap CONNECT**. Berguna
membuktikan trafik benar lewat proxy tanpa butuh Tor/remote:

```bash
python3 tools/socks_probe.py --port 1080 &        # terminal lain
TARIK_PROXY=socks5h://127.0.0.1:1080 python3 tools/anon_check.py --mode secure
# -> probe mencatat 'CONNECT <host> (nama domain...):443' = rute via proxy terbukti.
#    (IP tetap asli karena exit-nya mesin lokal — proxy lokal ≠ samar IP.)
```

### 2.6 Prasyarat & catatan

- `tor` harus aktif: `systemctl is-active tor`, SOCKS di `127.0.0.1:9050`.
- `--impersonate` butuh `curl_cffi`. Bila belum ada, layer akan memberi pesan
  install yang jelas.
- Ke target **remote**, gunakan verifikasi TLS valid (`--verify`); tanpa itu exit
  node bisa MITM koneksi "terenkripsi"-mu.
- Yang **tak pernah** tertutup transport: pola perilaku enumerasi + isi query SQL
  (server target tetap mendekripsi & melihatnya).

---

## 3. Testing via tunnel ke `/inspect` service sendiri (ground truth)

`tools/anon_check.py` (§2) bergantung pada situs pihak ketiga (ipinfo/httpbin/ja3.zone)
untuk melaporkan apa yang mereka lihat. Alternatif yang lebih kuat: tembak
**service kamu sendiri** (`service/app.py`) yang punya endpoint `/inspect` —
endpoint ini meng-echo **persis** apa yang server terima (IP sumber + semua
header). Itu **ground truth** dari sisi server, bukan laporan pihak ketiga.

Kendalanya: **Tor tidak menjangkau `localhost`**. Supaya exit node bisa balik ke
service-mu, service harus punya alamat publik sementara → pakai **tunnel**
(Cloudflare quick tunnel: tanpa akun, URL `*.trycloudflare.com` acak).

> ⚠️ **Bahaya:** tunnel mengekspos **seluruh app** ke publik, termasuk `/tarik`
> yang **mengeksekusi SQL arbitrer**. Siapa pun yang tahu URL-nya bisa menjalankan
> SQL apa pun ke DB-mu. Pakai hanya untuk tes singkat, **matikan tunnel segera**
> setelah selesai, dan jangan pakai DB berisi data nyata.

### 3.1 Prasyarat

- Service jalan: `python3 service/app.py` (HTTPS self-signed di `127.0.0.1:8000`).
- Tor aktif (`socks5h://127.0.0.1:9050`).
- `cloudflared` (sekali pasang):

```bash
mkdir -p ~/.local/bin
curl -fsSL -o ~/.local/bin/cloudflared \
  https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x ~/.local/bin/cloudflared
```

### 3.2 Start tunnel

Origin pakai cert self-signed → wajib `--no-tls-verify` (ini hanya antara
cloudflared↔service lokal; sisi klien tetap dapat cert Cloudflare yang valid):

```bash
cloudflared tunnel --url https://localhost:8000 --no-tls-verify
# catat URL yang muncul, mis. https://<acak>.trycloudflare.com
```

### 3.3 Baseline — direct (tanpa Tor)

```bash
curl -s "https://<acak>.trycloudflare.com/inspect" | python3 -m json.tool
```

Server akan melihat **IP aslimu**. Catatan: Cloudflare menambah header
`cf-connecting-ip` dan `x-forwarded-for` berisi IP yang konek ke CF — jadi lewat
Tor, kedua header itu harusnya berubah jadi IP exit Tor.

### 3.4 Lewat Tor + security layer

```bash
cd dumpster
TARIK_TOR=true python3 - <<'PY'
import json, security
sec = security.from_env()
URL = "https://<acak>.trycloudflare.com/inspect"
status, body = sec.fetch("GET", URL, timeout=40)
j = json.loads(body)
print("transport       :", sec.transport_name())
print("client_ip       :", j["client_ip"])
print("cf-connecting-ip:", j["headers"].get("cf-connecting-ip"))
print("x-forwarded-for :", j["headers"].get("x-forwarded-for"))
print("cf-ipcountry    :", j["headers"].get("cf-ipcountry"))
print("user-agent      :", j["headers"].get("user-agent"))
PY
```

### 3.5 Uji rotasi identitas

`TARIK_ROTATE_EVERY=1` → tiap request = identitas baru (cookie jar bersih + exit
baru via stream isolation). IP exit harus **berbeda tiap request**:

```bash
TARIK_TOR=true TARIK_ROTATE_EVERY=1 python3 - <<'PY'
import json, security
sec = security.from_env()
URL = "https://<acak>.trycloudflare.com/inspect"
for i in range(4):
    _, body = sec.fetch("GET", URL, timeout=40)
    print(f"req {i+1}: exit IP = {json.loads(body)['client_ip']}")
PY
```

### 3.6 Cara membaca hasil

| Yang dilihat server | Direct (baseline) | Lewat Tor + layer |
|---|---|---|
| `client_ip` / `cf-connecting-ip` | IP asli (mis. `103.3.x.x`, `cf-ipcountry: ID`) | IP exit Tor ✓ |
| `x-forwarded-for` | IP asli | IP exit Tor (tidak bocor IP asli) ✓ |
| `user-agent` | `curl/8.5.0` | `Chrome/...` dari UA pool ✓ |
| `cf-ipcountry` | `ID` | `T1` (kode Cloudflare untuk jaringan Tor) |
| rotasi (`ROTATE_EVERY=1`) | — | tiap request exit IP berbeda ✓ |

**Catatan `cf-ipcountry: T1`:** ini **bukan** kebocoran identitasmu — Cloudflare
hanya mencocokkan IP exit dengan daftar relay Tor publik. Bila target memblok/
men-CAPTCHA Tor, inilah pemicunya; solusinya bridge/proxy non-Tor, di luar
jangkauan layer ini.

### 3.7 Tear down (WAJIB)

```bash
pkill -f 'cloudflared tunnel'
# verifikasi mati: URL harus balas HTTP 530 (Cloudflare: tunnel down)
curl -s -o /dev/null -w "%{http_code}\n" "https://<acak>.trycloudflare.com/inspect"
```

---

## 4. Mode paralel (`--workers N`)

Fase dump bisa dijalankan banyak worker paralel. Aturan & jaminan:

- **`--workers > 1` wajib Tor/proxy** (diblokir tanpa transport remote).
- **Satu identitas per worker**: tiap worker punya circuit/exit/cookie/UA sendiri;
  dari sisi target terlihat seperti N pengunjung berbeda.
- **Pretest per worker** (check.torproject.org, ipinfo.io, tls.browserleaks.com)
  saat spawn; IP asli diambil sekali; gagal 3x → abort.
- **Tiga jalur otomatis** per tabel: PK numerik → partisi paralel; PK lain →
  keyset; tanpa PK → OFFSET.
- **Resume**: checkpoint `_dumpster_done` (tabel PK) + `COUNT`/`MAX(pk)` (lainnya).
  Aman di-Ctrl-C lalu dijalankan ulang.
- **Writer tunggal**: semua tulis lewat satu koneksi DB → tak ada race.

Contoh: `TARIK_TOR=true python3 blind_dump_http.py --tor --workers 4 --db namadb --live`

---

## Ringkas

- **Isi layer**: transport pluggable (`UrllibSession` / `CurlCffiSession`) +
  proxy/Tor + UA/jitter, dikemas di `SecurityLayer`, dikonfigurasi via `TARIK_*`.
- **Cara test**: `tools/anon_check.py --mode plain|secure` ke ipinfo/httpbin/ja3.zone,
  bandingkan IP, UA, encoding, sec-ch-ua, dan JA3 hash antar mode.
- **Test ground-truth**: ekspos `service/app.py` via Cloudflare tunnel lalu tembak
  `/inspect` lewat Tor (§3) — server sendiri yang melaporkan IP & header yang
  diterima. Matikan tunnel setelah selesai (`/tarik` = SQL arbitrer).
