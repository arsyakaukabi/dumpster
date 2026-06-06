# Dumpster — `dumpster/blind_dump_http.py`

Blind dumper: rekonstruksi **seluruh database** dari nol (tak tahu skema apa pun),
**hanya** lewat endpoint `/tarik`, lalu tulis ke **MariaDB tujuan**. Bisa jalan
**tanpa** maupun **dengan** layer security.

> Layer security didokumentasikan terpisah: [security-layer.md](security-layer.md).
> Dokumen ini fokus ke dumpster & cara pakainya.

---

## 1. Cara kerja singkat

1. **Discovery** (semua via `information_schema`, dikirim sebagai SQL ke `/tarik`):
   - database → `schemata`
   - tabel + view → `tables`
   - kolom + `DATA_TYPE` → `columns`
   - primary key → `statistics` (untuk paginasi stabil)
2. **DDL**: `SHOW CREATE TABLE/VIEW` apa adanya (index, FK, CHECK ikut). Qualifier
   db sumber di-strip (mis. `` `seed_random_db`.`latest` `` → `` `latest` ``) agar
   objek mendarat di db tujuan saat di-remap — seperti `mysqldump`.
3. **Data**: `SELECT … LIMIT/OFFSET` per batch. Endpoint mengembalikan JSON
   (tipe sudah di-convert: datetime→ISO, Decimal→number, biner→`0x…`hex), jadi
   literal SQL **direkonstruksi** dari `DATA_TYPE` kolom.
4. **Tulis** ke sink: MariaDB tujuan.

Hanya butuh stdlib untuk inti; `pymysql` untuk menulis ke MariaDB tujuan;
`curl_cffi`/`python3-socks` hanya bila layer security dipakai.

---

## 2. Opsi CLI

### Source (endpoint)
| Flag | Arti | Default |
|------|------|---------|
| `--endpoint URL` | URL lengkap `/tarik` | `TARIK_ENDPOINT` (`.env`) |
| `--url BASE` | base URL, otomatis +`/tarik` | — |
| `--kunci MODE` | mode endpoint | `TARIK_KUNCI` / `direct` |
| `--verify` | verifikasi TLS | `TARIK_VERIFY` / off |
| `--db NAMA` | batasi ke satu database sumber | semua (non-sistem) |
| `--include-system` | ikutkan `mysql`/`sys`/dll | off |
| `--list` | list saja, tanpa dump | — |
| `--no-create` | jangan keluarkan DDL `CREATE` | off |
| `--batch N` | baris per `INSERT`/halaman | 10000 |

### Destination (tujuan tulis)
| Flag | Arti | Default |
|------|------|---------|
| `--dest-db NAMA` | nama db tujuan (remap) | `DEST_DB_NAME` |
| `--fresh` | DROP DATABASE tujuan dulu (mulai bersih, bukan resume) | off (resume) |

### Security (opsional) — lihat [security-layer.md](security-layer.md)
`--secure`, `--no-secure`, `--tor`, `--tor-port N`, `--impersonate chrome124`,
`--proxy socks5h://…`, `--jitter min,max`, `--no-rotate-ua`, `--seed N`,
`--debug`, `--anon-selftest`.

---

## 3. Konfigurasi `.env`

Dibaca otomatis dari root proyek (loader stdlib; env shell tetap menang).

| Var | Dipakai |
|-----|---------|
| `TARIK_ENDPOINT`, `TARIK_KUNCI`, `TARIK_VERIFY` | source endpoint |
| `DEST_DB_HOST/PORT/USER/PASS`, `DEST_DB_NAME` | MariaDB tujuan |
| `TARIK_TOR`, `TARIK_IMPERSONATE`, `TARIK_PROXY`, `TARIK_JITTER_*`, … | layer security |

---

## 4. Cara pakai — TANPA layer security (default)

Transport polos: koneksi langsung, header minimal (server target melihat
`User-Agent: Python-urllib/3.x`). Cocok untuk target lokal/tepercaya.

```bash
cd dumpster

# intip: ada database/tabel apa (tanpa menulis apa pun)
python3 blind_dump_http.py --list

# dump satu db -> tulis LANGSUNG ke MariaDB tujuan (DEST_DB_* di .env)
python3 blind_dump_http.py --db seed_random_db

# mulai bersih (DROP dest dulu, bukan resume)
python3 blind_dump_http.py --db seed_random_db --fresh

# dump semua database non-sistem
python3 blind_dump_http.py

# remap nama db tujuan, naikkan batch, skip DDL
python3 blind_dump_http.py --db seed_random_db --dest-db salinan --batch 20000 --no-create
```

Baris status saat dump menampilkan `Security : tidak (langsung)`.

---

## 5. Cara pakai — DENGAN layer security

Aktif otomatis bila salah satu flag security diberikan (`--secure`, `--tor`,
`--impersonate`, `--proxy`, `--jitter`, `--no-rotate-ua`), atau paksa dengan
`--secure`. Paksa nonaktif walau env terisi: `--no-secure`.

```bash
cd dumpster

# (a) TLS-impersonation Chrome — JA3 jadi Chrome (cocok utk endpoint LOKAL,
#     karena Tor tak bisa localhost). Header browser konsisten.
python3 blind_dump_http.py --impersonate chrome124 --db seed_random_db

# (b) Full anonim ke endpoint REMOTE publik: Tor + impersonation + verify TLS
python3 blind_dump_http.py --tor --impersonate chrome124 --verify \
    --endpoint https://target.example/tarik --db namadb

# (c) Proxy manual (mis. SOCKS lain) + jitter antar request
python3 blind_dump_http.py --proxy socks5h://127.0.0.1:1080 --jitter 0.3,1.5 \
    --db seed_random_db

# (d) UA rotation saja (urllib), tanpa proxy
python3 blind_dump_http.py --secure --db seed_random_db

# (e) intip konfigurasi security tanpa mengirim apa pun
python3 blind_dump_http.py --tor --impersonate chrome124 --anon-selftest

# (f) debug: cetak transport/UA/sleep tiap request
python3 blind_dump_http.py --impersonate chrome124 --db seed_random_db --debug
```

Baris status menampilkan `Security : AKTIF`. Konfigurasi default bisa juga
ditaruh di `.env` (`TARIK_TOR`, `TARIK_IMPERSONATE`, …) lalu cukup `--secure`.

> ⚠️ **Tor tidak menjangkau `localhost`.** `--tor` hanya untuk endpoint **remote
> publik**. Untuk endpoint lokal, pakai `--impersonate` saja.

---

## 6. Wrapper `run_dump.sh`

Dari root proyek (memastikan service hidup + memakai `--db` dari `.env` bila tak
disebut; argumen diteruskan apa adanya ke dumper):

```bash
./run_dump.sh                       # tanpa security -> MariaDB tujuan (resume-safe)
./run_dump.sh --list                # intip
./run_dump.sh --fresh               # mulai bersih (DROP dest)
./run_dump.sh --impersonate chrome124   # dengan security
```

---

## 7. Output

- **MariaDB tujuan**: koneksi di-set `SET FOREIGN_KEY_CHECKS=0`. Untuk tiap db:
  `CREATE DATABASE IF NOT EXISTS <target>` + `USE`, lalu per objek
  `CREATE TABLE IF NOT EXISTS` / `CREATE OR REPLACE VIEW` (idempotent, **tanpa
  DROP per objek**) diikuti `INSERT` data. `target` = `--dest-db` atau nama db
  sumber. Default **resume-safe** (tidak menghapus data lama); `--fresh` =
  `DROP DATABASE` tujuan dulu untuk mulai dari nol.

---

## 7b. Progress, resume & pause (sink MariaDB)

- **Progress**: bar per-tabel + overall (rows, %, rows/s, ETA) ke stderr; saat
  non-TTY (background/log/pipe) otomatis jadi baris berkala.
- **Resume**: offset lanjut diturunkan dari `COUNT(*)` dest — tabel dilewati bila
  `COUNT dest == COUNT sumber`. Jalankan ulang perintah yang sama untuk lanjut.
  Tanpa file checkpoint; aman dari baris dobel (tiap batch = 1 INSERT atomik).
- **Pause**: Ctrl-C → selesaikan batch berjalan lalu berhenti (exit 130); rerun =
  lanjut. Ctrl-C kedua = abort segera (batch in-flight, resume tetap aman karena
  offset diturunkan dari COUNT(*) dest).
- **Mulai bersih**: `--fresh` (DROP DATABASE tujuan dulu).
- **Batch**: default `--batch 10000` (kompromi biaya OFFSET vs memori response).
- Syarat resume benar: data sumber **statis** + `ORDER BY` deterministik
  (PK/unique → else semua kolom). Hanya berlaku untuk sink MariaDB.

---

## 8. Catatan & batasan

- Verifikasi hasil (round-trip) gampang: bandingkan `COUNT(*)` atau
  `BIT_XOR(CRC32(...))` antara db sumber dan db tujuan.
- Ke target **remote**: selalu `--verify` (cert valid) — tanpa itu exit
  node/proxy bisa MITM koneksi "terenkripsi".
- Layer security **tidak** menutup: **pola perilaku** (enumerasi
  `information_schema`) dan **isi SQL** — server target tetap mendekripsi &
  melihatnya. "Anonim" relatif terhadap target.
- Pagination `LIMIT/OFFSET` diurutkan deterministik: by PK/unique bila ada, else
  **semua kolom** (`ORDER BY 1, 2, …, n`) — bukan `ORDER BY 1`. Syarat agar
  OFFSET-resume stabil pada data statis.

---

## Ringkas

| | Tanpa security | Dengan security |
|---|---|---|
| Transport | urllib langsung | urllib+PySocks **atau** curl_cffi |
| Server lihat UA | `Python-urllib/3.x` | browser (rotasi / impersonate) |
| IP | asli | exit Tor/proxy (bila remote) |
| JA3 | python | Chrome (bila `--impersonate`) |
| Aktivasi | default | `--secure`/`--tor`/`--impersonate`/… |
