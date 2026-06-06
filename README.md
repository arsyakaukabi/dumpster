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
| `dumpster/` | `blind_dump_http.py`, `security.py` | **Dumpster** (`blind_dump_http.py`): hit endpoint + rekonstruksi seluruh DB tanpa tahu skema awal → tulis langsung ke MariaDB tujuan. Resume otomatis (rerun melanjutkan), Ctrl-C pause, `--fresh` untuk mulai bersih. **Layer security** (`security.py`): modul terpisah berisi proxy + UA rotation + jitter; dipakai opsional via `--secure`. |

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
./run_dump.sh --list                       # intip skema/tabel, tanpa nulis
./run_dump.sh --db seed_big_db             # dump -> DEST_DB_NAME (.env)
./run_dump.sh --db seed_big_db --dest-db salinan        # remap nama DB tujuan
./run_dump.sh --db seed_big_db --fresh     # mulai bersih (DROP dest dulu)
# manual setara: cd dumpster && python3 blind_dump_http.py --db seed_big_db
```

- **Resume**: kalau koneksi putus / di-pause, jalankan **perintah yang sama lagi** —
  lanjut otomatis dari baris terakhir (offset diturunkan dari `COUNT(*)` dest).
- **Pause**: tekan **Ctrl-C** → batch berjalan diselesaikan lalu berhenti; rerun = lanjut.
- **Progress bar** tampil di terminal (per-tabel + overall, rows/s, ETA).
- Verifikasi hasil: bandingkan `COUNT(*)` sumber vs tujuan.

`run_dump.sh` otomatis memastikan service hidup dan memakai `--db` dari `.env`
bila tak disebut; argumen lain diteruskan apa adanya ke dumper. Detail opsi:
[docs/dumpster.md](docs/dumpster.md).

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
- Opsi CLI: `--endpoint`/`--url`, `--db`, `--dest-db`, `--list`, `--batch N`, `--no-create`, `--include-system`, `--verify`, `--fresh`.

**`security.py` (layer security — modul terpisah)** — transport pluggable (urllib+PySocks / **curl_cffi**) + proxy/**Tor** + rotasi UA + jitter. **Opsional**: dumpster jalan tanpa layer ini secara default.
- Aktifkan: `--secure` (atau otomatis bila `--proxy`/`--tor`/`--impersonate`/`--jitter` diberikan). Paksa nonaktif: `--no-secure`.
- Opsi: `--tor` (Tor SOCKS 9050), `--impersonate chrome124` (TLS-impersonation), `--proxy socks5h://host:port`, `--jitter min,max`, `--no-rotate-ua`, `--seed N`, `--debug`, `--secure --anon-selftest`.
- Env (`.env`): `TARIK_TOR`, `TARIK_IMPERSONATE`, `TARIK_PROXY`, `TARIK_JITTER_MIN/MAX`, `TARIK_ROTATE_UA`, `TARIK_USER_AGENTS`, `TARIK_HEADERS`.
- Dependency: `python3-socks` (proxy urllib), `tor` (apt), `curl_cffi` (`pip install --break-system-packages curl_cffi`).

**3 layer fingerprint** (lihat `tools/anon_check.py` untuk validasi):
| Layer | Ditutup oleh | Tanpa | Dengan (Tor+chrome124) |
|---|---|---|---|
| IP/lokasi | **Tor**/proxy remote | IP asli | exit node (mis. Amsterdam) |
| TLS JA3 | **curl_cffi** impersonate | `d39e1be…` (python) | `54525eaa…` (Chrome) |
| Header | curl_cffi (header browser) | `identity`, no sec-ch-ua | `gzip,…`, `sec-ch-ua` ada |

⚠️ **Tor TIDAK bisa menjangkau localhost** — hanya untuk endpoint REMOTE publik. Untuk dump endpoint lokal pakai `--impersonate` saja.

```bash
python3 blind_dump_http.py --db seed_random_db                       # TANPA security
python3 blind_dump_http.py --impersonate chrome124 --db seed_random_db   # JA3 Chrome (lokal OK)
python3 blind_dump_http.py --tor --impersonate chrome124 --endpoint https://target/tarik --db X  # full anon (remote)
python3 tools/anon_check.py --mode plain         # uji fingerprint; bandingkan:
TARIK_TOR=true TARIK_IMPERSONATE=chrome124 python3 tools/anon_check.py --mode secure
```

## Konfigurasi (.env)
Semua kredensial & endpoint di `.env` (root, **di-gitignore**). Salin dari
`.env.example`. Override per-run tetap bisa via flag CLI atau env shell.

| Var | Dipakai | Default |
|-----|---------|---------|
| `TARIK_ENDPOINT` | dumpster | `https://localhost:8000/tarik` |
| `DB_*` | service (source) | `admin@127.0.0.1:3306` / `seed_random_db` |
| `DEST_DB_*` | dumpster (destination) | `admin@127.0.0.1:3306` / `restored_db` |
