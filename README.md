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

## Cara cepat (script)

Dari root proyek:

```bash
./run_service.sh            # start service (background) + cek health
./run_service.sh status     # cek status      (juga: stop | restart | fg)

./run_dump.sh               # dump DB_NAME (.env) -> DEST_DB_NAME (.env)
./run_dump.sh --list        # intip saja, tanpa nulis
./run_dump.sh --fresh       # mulai bersih (DROP dest dulu, lalu dump)
```

`run_dump.sh` otomatis memastikan service hidup dan memakai `--db` dari `.env`
kalau tak disebut. Argumen lain diteruskan apa adanya ke dumper.

## Alur manual (tanpa script)

```bash
# 1. SEED — buat database acak (source)
cd seeder
python3 seed_random.py --out seed.sql
mysql -h 127.0.0.1 -P 3306 -u admin -padmin < seed.sql

# 2. SERVICE — jalankan endpoint query (HTTPS, baca .env)
cd ../service
python3 app.py                       # butuh cert.pem & key.pem di folder ini

# 3. DUMP — blind dump: baca via endpoint, tulis LANGSUNG ke MariaDB tujuan
cd ../dumpster
python3 blind_dump_http.py --list                 # intip (endpoint dari .env)
python3 blind_dump_http.py --db seed_random_db     # -> tulis ke DEST_DB_NAME (.env)
python3 blind_dump_http.py --db seed_random_db --fresh   # mulai bersih (DROP dest dulu)
```

## Catatan komponen

### seeder/
- Hanya stdlib, tanpa dependency.
- `--seed N` untuk reproducible; `--min-tables/--max-tables`; `--db` ganti nama DB.
- Tiap import **DROP DATABASE** dulu (DB hasil generate, fresh tiap kali).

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
