# MariaDB seed / service / dumpster

Tiga komponen terpisah yang membentuk satu alur demo. Source dibaca **hanya
lewat endpoint** `/tarik`, lalu ditulis **langsung ke MariaDB tujuan**:

```
seeder/ --(skema+data acak)--> MariaDB(source) <--query-- service/(/tarik)
                                                               ^ HTTP
                                                          dumpster/ --tulis--> MariaDB(dest)
```

📄 **Dokumen**: [Dumpster — script & cara pakai](docs/dumpster.md) · [Layer Security — isi & cara testing](docs/security-layer.md)

## Struktur

| Folder | Isi | Tugas |
|--------|-----|-------|
| `seeder/`   | `seed_random.py`, `seed.sql` | Generate skema acak (jumlah tabel/kolom/relasi acak) lengkap dengan PK, UNIQUE, CHECK, FOREIGN KEY, index — lalu seed data acak. |
| `service/`  | `app.py`, `cert.pem`, `key.pem` | Endpoint `POST /tarik` (FastAPI + uvicorn, HTTPS) yang mengeksekusi SQL ke MariaDB dan membalas JSON. |
| `dumpster/` | `blind_dump_http.py`, `security.py`, `parallel.py`, `progress.py` | **Dumpster** (`blind_dump_http.py`): hit endpoint + rekonstruksi seluruh DB tanpa tahu skema awal → tulis langsung ke MariaDB tujuan. Resume otomatis (rerun melanjutkan), Ctrl-C pause, `--fresh` untuk mulai bersih. **Layer security** (`security.py`): proxy/Tor + TLS-impersonation + rotasi identitas + jitter — **aktif default**, opt-out `--no-secure`. **Paralel** (`parallel.py`): perencanaan partisi + mesin worker untuk `--workers N`. |

Konfigurasi terpusat di **`.env`** (root) — endpoint, kredensial source &
destination. Lihat `.env.example`. Loader `.env` minimal sudah tertanam di tiap
script (tanpa `python-dotenv`); env yang sudah diset di shell tetap menang.

## Cara pakai (seed → service → dumpster)

Jalankan dari root proyek. Konfigurasi (host, kredensial, endpoint, nama DB)
diambil dari `.env` — salin dari `.env.example` lebih dulu bila belum ada.

### 1) SEED — isi MariaDB **sumber**

Dua pilihan, tergantung butuhnya:

```bash
# a) Kecil & acak (cepat) — 5–10 tabel, puluhan baris. Lewat file .sql.
python3 seeder/seed_random.py --out seed.sql
mysql -h 127.0.0.1 -P 3306 -u admin -padmin < seed.sql      # -> DB: seed_random_db

# b) Besar ~1 GB (skewed: 1–2 tabel dominan) — untuk uji progress/resume.
#    Konek langsung & bulk-insert sampai SUM(DATA_LENGTH) >= target. Butuh pymysql.
python3 seeder/seed_big.py --db seed_big_db --target-bytes 1000000000
#    (uji cepat: pakai --target-bytes 50000000 untuk ~50MB)
```

> Seeder menulis ke DB **sumber** yang dibaca service. Set `DB_NAME` di `.env`
> ke DB yang mau di-expose (mis. `seed_big_db`).

### 2) SERVICE — endpoint `/tarik`

```bash
./run_service.sh            # start (background) + cek health
./run_service.sh status     # cek status   (juga: logs | stop | restart | fg)
# manual: cd service && python3 app.py     (butuh cert.pem & key.pem di folder itu)
```

### 3) DUMPSTER — blind dump ke MariaDB **tujuan**

Baca sumber **hanya** lewat endpoint; tulis langsung ke DB tujuan (`DEST_DB_*`).

```bash
# --- server sendiri di localhost (matikan security: Tor tak bisa localhost) ---
cd dumpster
python3 blind_dump_http.py --no-secure --list                 # intip, tanpa nulis
python3 blind_dump_http.py --no-secure --db seed_big_db       # -> DEST_DB_NAME
python3 blind_dump_http.py --no-secure --db seed_big_db --fresh   # mulai bersih

# --- target REMOTE, anonim + paralel ---
python3 blind_dump_http.py --endpoint https://target/tarik \
    --db namadb --dest-db salinan \
    --tor --rotate-every 0 --jitter 0,0 \
    --workers 30 --batch 40000 --target-bytes 4000000 --timeout 45 \
    --verify --live
```

- **Resume**: kalau koneksi putus / di-pause, jalankan **perintah yang sama lagi**.
  Discovery disimpan di `_dumpster_catalog` (per tabel, tahan mati paksa) dan
  partisi yang selesai dicatat di `_dumpster_done`/`_dumpster_done_kv`.
- **Pause**: tekan **Ctrl-C** → batch berjalan diselesaikan lalu berhenti; rerun = lanjut.
- **Progress berbasis byte** (posisi, kecepatan unduh nyata, ETA), bukan jumlah baris.
- **Paralel**: `--workers N` (wajib Tor/proxy). Tabel dipartisi otomatis.
- Verifikasi hasil: bandingkan `COUNT(*)` atau `BIT_XOR(CRC32(...))` sumber vs tujuan.

`run_dump.sh` memakai `--db` dari `.env` bila tak disebut, tapi ia memanggil
`python3` **sistem** dan mensyaratkan service lokal hidup — jadi untuk
virtualenv atau target remote, panggil `blind_dump_http.py` langsung. Detail
opsi: [docs/dumpster.md](docs/dumpster.md).

## Catatan komponen

### seeder/
- **`seed_random.py`** — generator skema+data acak ke file `.sql` (stdlib, tanpa dependency). `--seed N` reproducible; `--min-tables/--max-tables`; `--db`/`--out`.
- **`seed_big.py`** — isi MariaDB sampai ~target byte (skewed, 1–2 tabel dominan berkolom padding); konek & bulk-insert langsung (butuh `pymysql`). `--target-bytes`, `--big`, `--pad-width`, `--seed`. DROP+CREATE DB tiap run (fresh).

### service/
- Dependency: `python3-fastapi python3-uvicorn python3-pymysql` (via apt).
- Konfigurasi env: `DB_HOST DB_PORT DB_USER DB_PASS DB_NAME HOST PORT SSL_CERT SSL_KEY`.
- `kunci` = mode eksekusi; saat ini hanya `"direct"` (SQL mentah).
- Regenerate cert: `openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 365 -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"`
- ⚠️ Endpoint mengeksekusi SQL apa pun = akses penuh DB. Aman hanya untuk dev lokal; jangan ekspos publik tanpa auth + user read-only.

### dumpster/
**`blind_dump_http.py` (dumpster)** — baca DB **hanya** lewat `/tarik`; rekonstruksi literal SQL dari `DATA_TYPE` kolom. Saat remap nama DB, qualifier db sumber di DDL di-strip (seperti mysqldump).
- **Tujuan tulis:** MariaDB destination (`DEST_DB_*` di `.env`), butuh `pymysql`. Resume otomatis; `--fresh` untuk DROP dest sebelum dump.
- Ikut men-dump **stored routine** (`FUNCTION`/`PROCEDURE`) sebelum view, dengan `DEFINER` di-strip — view yang memanggil stored function butuh ini.
- Opsi CLI: `--endpoint`/`--url`, `--db`, `--dest-db`, `--list`, `--batch N` (langit-langit), `--target-bytes N` (sasaran payload), `--key-cap N`, `--workers N`, `--live`, `--rediscover`, `--no-create`, `--include-system`, `--verify`, `--fresh`.

**`security.py` (layer security — modul terpisah)** — transport pluggable (**curl_cffi** default / urllib+PySocks) + proxy/**Tor** + rotasi identitas + jitter. **AKTIF secara default.**
- Matikan: `--no-secure` (untuk server sendiri di localhost — Tor tak bisa localhost).
- Transport default `curl_cffi` profil `chrome`: koneksi keep-alive + gzip + JA3 browser. Terukur ~2-4x lebih cepat per request lewat Tor dibanding urllib. Paksa urllib: `--impersonate off`.
- **Pretest anonimitas** jalan sebelum menyentuh endpoint; gagal → dump dibatalkan. Mencoba 3 exit node berbeda dulu.
- Opsi: `--tor` (Tor SOCKS 9050), `--impersonate chrome|tor145|off`, `--proxy socks5h://host:port`, `--jitter min,max`, `--rotate-every N`, `--seed N`, `--debug`, `--anon-selftest`.
- Env (`.env`): `TARIK_TOR`, `TARIK_IMPERSONATE`, `TARIK_PROXY`, `TARIK_JITTER_MIN/MAX`, `TARIK_ROTATE_UA`, `TARIK_USER_AGENTS`, `TARIK_HEADERS`.
- Dependency: `python3-socks` (proxy urllib), `tor` (apt), `curl_cffi` (`pip install --break-system-packages curl_cffi`).

**3 layer fingerprint** (lihat `tools/anon_check.py` untuk validasi):
| Layer | Ditutup oleh | Tanpa | Dengan (Tor+chrome124) |
|---|---|---|---|
| IP/lokasi | **Tor**/proxy remote | IP asli | exit node (mis. Amsterdam) |
| TLS JA3 | **curl_cffi** impersonate | `d39e1be…` (python) | `54525eaa…` (Chrome) |
| Header | curl_cffi (header browser) | `identity`, no sec-ch-ua | `gzip,…`, `sec-ch-ua` ada |

Kolom "Tanpa" = jalur `--no-secure`/`--impersonate off`. Default sudah menutup
layer TLS & header; layer IP butuh `--tor`/`--proxy`.

⚠️ **Tor TIDAK bisa menjangkau localhost** — hanya untuk endpoint REMOTE publik.
Untuk endpoint lokal pakai `--no-secure`.

```bash
python3 tools/anon_check.py --mode plain         # uji fingerprint; bandingkan:
TARIK_TOR=true python3 tools/anon_check.py --mode secure
```

## Konfigurasi (.env)
Semua kredensial & endpoint di `.env` (root, **di-gitignore**). Salin dari
`.env.example`. Override per-run tetap bisa via flag CLI atau env shell.

| Var | Dipakai | Default |
|-----|---------|---------|
| `TARIK_ENDPOINT` | dumpster | `https://localhost:8000/tarik` |
| `DB_*` | service (source) | `admin@127.0.0.1:3306` / `seed_random_db` |
| `DEST_DB_*` | dumpster (destination) | `admin@127.0.0.1:3306` / `restored_db` |
