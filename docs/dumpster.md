# Dumpster — `dumpster/blind_dump_http.py`

Blind dumper: rekonstruksi **seluruh database** dari nol (tak tahu skema apa pun),
**hanya** lewat endpoint `/tarik`, lalu tulis ke **MariaDB tujuan**. Layer
security **aktif secara default**; matikan dengan `--no-secure` untuk server
sendiri di localhost.

> Layer security didokumentasikan terpisah: [security-layer.md](security-layer.md).
> Dokumen ini fokus ke dumpster & cara pakainya.

---

## 1. Cara kerja singkat

1. **Discovery** (semua via `information_schema`, dikirim sebagai SQL ke `/tarik`):
   - database → `schemata`
   - tabel + view → `tables`
   - kolom + `DATA_TYPE` → `columns` (satu request untuk seluruh DB)
   - primary key → `statistics` (untuk paginasi stabil)
   - `AVG_ROW_LENGTH` + `DATA_LENGTH` → `tables` (ukuran batch & progres byte)
   - stored routine → `routines`
2. **Katalog**: hasil discovery (jumlah baris eksak, ukuran, kolom PK terdepan,
   batas partisi) disimpan di tabel `_dumpster_catalog` pada **db tujuan**,
   **satu baris per tabel, langsung setelah tabel itu selesai**. Run berikutnya
   memakai ulang katalog dan hanya men-discovery tabel yang belum ada di sana —
   jadi proses yang mati di tengah tak membuang kerja yang sudah selesai.
   Sumber diasumsikan **statis**; `--rediscover` memaksa discovery ulang.
3. **DDL**: `SHOW CREATE TABLE/VIEW` apa adanya (index, FK, CHECK ikut). Qualifier
   db sumber di-strip (mis. `` `seed_random_db`.`latest` `` → `` `latest` ``) agar
   objek mendarat di db tujuan saat di-remap — seperti `mysqldump`. Klausa
   `DEFINER=user@host` juga dibuang (user sumber biasanya tak ada di tujuan).
4. **Stored routine** (`FUNCTION`/`PROCEDURE`) dibuat **sebelum view**: view yang
   memanggil stored function tak bisa dibuat kalau fungsinya belum ada.
5. **Data**: tiap tabel masuk salah satu dari empat jalur (lane) — lihat §9.
   Endpoint mengembalikan JSON (tipe sudah di-convert: datetime→ISO,
   Decimal→number, biner→`0x…`hex), jadi literal SQL **direkonstruksi** dari
   `DATA_TYPE` kolom.
6. **Tulis** ke sink: MariaDB tujuan, lewat **satu** writer thread.

Hanya butuh stdlib untuk inti; `pymysql` untuk menulis ke MariaDB tujuan;
`curl_cffi` untuk transport cepat (default), `python3-socks` untuk jalur urllib.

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
| `--batch N` | **batas atas** baris per request | 10000 |
| `--target-bytes N` | sasaran ukuran payload per request (byte); 0 = matikan | 4000000 |
| `--key-cap N` | maks nilai kunci berbeda yang dienumerasi untuk memparalelkan tabel ber-PK komposit | 10000 |

**`--batch` vs `--target-bytes`.** Yang menyebabkan timeout adalah **byte**,
bukan jumlah baris: satu angka baris yang sama menghasilkan payload 100x berbeda
antara tabel sempit dan tabel lebar. Jadi ukuran nyata diturunkan **per tabel**
dari `AVG_ROW_LENGTH`, lalu dikoreksi dari byte respons yang benar-benar
diterima. `--batch` hanya langit-langit — pengaman untuk tabel yang begitu
sempit sampai 4 MB berarti jumlah baris tak masuk akal.

| avg_row_len | batch awal (target 4 MB, ceiling 40000) | yang mengikat |
|---|---|---|
| 100 B | 40 000 | `--batch` |
| 1 100 B | 3 636 | `--target-bytes` |
| 4 096 B | 976 | `--target-bytes` |

Saat request timeout, ukuran **dibagi dua** dan dicoba lagi; setelah sukses
beruntun ia tumbuh kembali pelan-pelan, tak pernah melewati `--batch`.

### Destination (tujuan tulis)
| Flag | Arti | Default |
|------|------|---------|
| `--dest-db NAMA` | nama db tujuan (remap) | `DEST_DB_NAME` |
| `--fresh` | DROP DATABASE tujuan dulu (mulai bersih, bukan resume) | off (resume) |
| `--rediscover` | abaikan `_dumpster_catalog`, discovery ulang | off |

### Paralel
| Flag | Arti | Default |
|------|------|---------|
| `--workers N` | jumlah worker paralel di fase dump. **>1 wajib Tor/proxy** | 1 |
| `--live` | dashboard multi-worker (progres byte, kecepatan, ETA) | off |

### Diagnostik & transcript
| Flag | Arti | Default |
|------|------|---------|
| `--timeout N` | timeout per-request, detik | 60 |
| `--retries N` | percobaan ULANG untuk kegagalan transient (bukan timeout — lihat §7c) | 2 |
| `--retry-wait N` | backoff dasar antar percobaan (×nomor percobaan) | 3 |
| `--no-rotate-on-retry` | jangan ganti identitas saat retry | off |
| `--log-file PATH` | transcript JSONL semua request/response | auto `dump_http_<ts>.jsonl` |
| `--no-log-file` | matikan transcript | off |
| `--log-max-resp N` | batas char response yang ditulis (0 = tanpa batas) | 100000 |
| `--anon-selftest-live` | pretest anonimitas nyata lalu keluar | — |

Transcript mencatat `latency_s` **dan** `resp_bytes` per request, jadi throughput
nyata bisa dihitung langsung dari file itu tanpa instrumentasi tambahan.

### Security (AKTIF default) — lihat [security-layer.md](security-layer.md)
`--no-secure` (matikan), `--tor`, `--tor-port N`, `--impersonate chrome|tor145|off`,
`--proxy socks5h://…`, `--jitter min,max`, `--rotate-every N`, `--seed N`,
`--debug`, `--anon-selftest`, `--no-pretest`, `--force`.

---

## 3. Konfigurasi `.env`

Dibaca otomatis dari root proyek (loader stdlib; env shell tetap menang).

| Var | Dipakai |
|-----|---------|
| `TARIK_ENDPOINT`, `TARIK_KUNCI`, `TARIK_VERIFY` | source endpoint |
| `DEST_DB_HOST/PORT/USER/PASS`, `DEST_DB_NAME` | MariaDB tujuan |
| `TARIK_TOR`, `TARIK_IMPERSONATE`, `TARIK_PROXY`, `TARIK_JITTER_*`, … | layer security |

---

## 4. Cara pakai — target lokal / tepercaya (`--no-secure`)

Layer security **AKTIF secara default** (lihat §5). Untuk server sendiri di
localhost, matikan dengan `--no-secure`: Tor tak bisa menjangkau `localhost`, dan
pretest anonimitas akan (dengan benar) menggagalkan run tanpa proxy.

```bash
cd dumpster

# intip: ada database/tabel apa (tanpa menulis apa pun)
python3 blind_dump_http.py --no-secure --list

# dump satu db -> tulis LANGSUNG ke MariaDB tujuan (DEST_DB_* di .env)
python3 blind_dump_http.py --no-secure --db seed_random_db

# mulai bersih (DROP dest dulu, bukan resume)
python3 blind_dump_http.py --no-secure --db seed_random_db --fresh

# remap nama db tujuan, naikkan langit-langit batch, skip DDL
python3 blind_dump_http.py --no-secure --db seed_random_db \
    --dest-db salinan --batch 20000 --no-create
```

Baris status saat dump menampilkan `Security : tidak (koneksi langsung)`.

---

## 5. Cara pakai — DENGAN layer security (default)

Layer security **menyala secara default**; `--secure` dipertahankan hanya untuk
kompatibilitas dan tak melakukan apa-apa. Paksa nonaktif: `--no-secure`.

Transport default adalah **curl_cffi** dengan profil `chrome` (bukan urllib),
karena urllib membuka TCP+TLS BARU tiap request — di atas Tor itu berarti stream
baru + handshake 3-hop setiap kali. Diukur: ~0.5-1.7 dtk/request lewat curl_cffi
vs ~3.3-4.9 dtk lewat urllib. curl_cffi juga menangani gzip otomatis dan menutup
layer JA3 sekaligus. Paksa urllib dengan `--impersonate off`.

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

# (d) paksa transport urllib (lebih lambat; hanya untuk debug)
python3 blind_dump_http.py --impersonate off --db seed_random_db

# (e) intip konfigurasi security tanpa mengirim apa pun
python3 blind_dump_http.py --tor --impersonate chrome124 --anon-selftest

# (f) debug: cetak transport/UA/sleep tiap request
python3 blind_dump_http.py --impersonate chrome124 --db seed_random_db --debug
```

Baris status menampilkan `Security : AKTIF (Tor, curl_cffi (impersonate=chrome))`.
Kalau tak ada proxy, baris itu berbunyi `TANPA proxy — IP ASLI terlihat target`.
Konfigurasi default bisa ditaruh di `.env` (`TARIK_TOR`, `TARIK_IMPERSONATE`, …).

> ⚠️ **Tor tidak menjangkau `localhost`.** `--tor` hanya untuk endpoint **remote
> publik**. Untuk endpoint lokal, pakai `--impersonate` saja.

---

## 6. Wrapper `run_dump.sh`

Dari root proyek (memastikan service hidup + memakai `--db` dari `.env` bila tak
disebut; argumen diteruskan apa adanya ke dumper):

```bash
./run_dump.sh --list                # intip
./run_dump.sh --fresh               # mulai bersih (DROP dest)
```

> ⚠️ `run_dump.sh` memanggil `python3` SISTEM dan mensyaratkan service lokal
> hidup di `PORT`. Kalau dependency ada di virtualenv, atau targetnya remote,
> panggil langsung: `cd dumpster && ../.venv/bin/python blind_dump_http.py …`

---

## 7. Output

- **MariaDB tujuan**: koneksi di-set `SET FOREIGN_KEY_CHECKS=0`. Untuk tiap db:
  `CREATE DATABASE IF NOT EXISTS <target>` + `USE`, lalu stored routine, tabel,
  view (`CREATE TABLE IF NOT EXISTS` / `CREATE OR REPLACE VIEW` — idempotent,
  **tanpa DROP per objek**), diikuti `INSERT` data. `target` = `--dest-db` atau
  nama db sumber. Default **resume-safe**; `--fresh` = `DROP DATABASE` dulu.
- **Tabel bookkeeping** milik dumpster (di-skip saat discovery, prefix
  `_dumpster`):

| Tabel | Isi |
|---|---|
| `_dumpster_catalog` | hasil discovery per tabel (baris, ukuran, batas partisi) |
| `_dumpster_done` | jendela PK (`lo`/`hi` integer) yang sudah selesai |
| `_dumpster_done_kv` | potongan nilai kunci yang sudah selesai (lane `key_range`/`key_span`) |
| `_dumpster_cursor` | posisi PK **di dalam** span yang belum selesai (lane `key_span`) |

---

## 7b. Progress, resume & pause (sink MariaDB)

- **Progress dihitung dari BYTE, bukan baris.** 271 juta baris tak berarti apa-apa
  bagi operator, dan baris bisa berbeda ukuran sampai 100x sehingga persentase
  berbasis baris menyesatkan. Penyebutnya `SUM(DATA_LENGTH)` dari discovery:

  ```
   overall  █░░░░░░░░░░░░░░  2.0GB/24.0GB  8%   10.2MB/s wire  ETA 1h50m
   in-flight 5   retries 0   deferred 0   rows 23.11M/271.72M
  ```

  Dua angka byte sengaja **tidak** dicampur: posisi memakai byte **sumber**
  (`DATA_LENGTH`), kecepatan memakai byte **kawat** (JSON nyata di jaringan,
  biasanya jauh lebih besar). Non-TTY → baris berkala tiap 5 detik.
- **Resume** bertingkat, semuanya idempotent:
  - `_dumpster_catalog` → discovery dilewati (per tabel; lihat §1)
  - `_dumpster_done` / `_dumpster_done_kv` → partisi selesai dilewati
  - `_dumpster_cursor` → span `key_span` yang terpotong lanjut dari halaman
    terakhir, bukan dari awal span
  - **rekonsiliasi frontier** → kalau tujuan ternyata memuat LEBIH JAUH dari
    yang tercatat (run lama yang mengulang span tanpa pernah checkpoint),
    titik lanjut diambil dari tuple PK terbesar yang benar-benar tersimpan di
    span itu — setelah dibuktikan tak berlubang (§7d)
  - lane keyset/offset → lanjut dari `MAX(pk)` / `COUNT(*)` di tujuan
  Jalankan ulang perintah yang **sama** untuk melanjutkan.
- **Pause**: Ctrl-C → selesaikan batch berjalan lalu berhenti (exit 130); rerun =
  lanjut. Ctrl-C kedua = abort segera; resume tetap aman.
- **Mati paksa (SIGKILL) juga aman**: katalog ditulis per tabel, checkpoint
  ditulis setelah data commit, dan semua INSERT partisi memakai `INSERT IGNORE`.
- **Granularitas resume = satu halaman.** Checkpoint span (`done_kv`) baru
  ditulis saat span habis, jadi dulu span yang sedang jalan diulang DARI AWAL —
  giga-byte ditarik ulang lewat Tor hanya untuk dibuang `INSERT IGNORE`. Kini
  tiap halaman menitipkan posisi PK-nya ke `_dumpster_cursor` (ditulis SETELAH
  datanya masuk, jadi kursor tak pernah mendahului data). Diukur: mematikan
  paksa 4 worker lalu resume menarik ~0% data ulang; tanpa kursor ~30%.

### 7d. Rekonsiliasi frontier

Checkpoint hanya tahu sejauh mana run YANG MENULIS KURSOR berjalan. Tujuan bisa
memuat jauh lebih banyak: sebelum ada `_dumpster_cursor`, tiap run mengulang
span dari awal dan tak pernah mencatat apa pun — barisnya tetap masuk. Terukur
pada `katam_new`: 113 juta baris `t2_katam` tersimpan, **0** span tercatat
selesai, tiap kursor tertinggal 0,3-2,7 juta baris di belakang isi tujuan.
Resume dari kursor saja berarti menarik ulang ~38 juta baris (±4 jam) yang
semuanya dibuang `INSERT IGNORE`.

Karena itu tiap span `key_span` direkonsiliasi saat resume:

1. **Frontier** = tuple PK terbesar yang tersimpan di dalam span itu
   (`ORDER BY pk DESC LIMIT 1` di bawah predikat rentang — satu seek, bukan
   pemindaian).
2. Kalau frontier sama dengan kursor tersimpan (keadaan normal), **tak ada
   request sama sekali**.
3. Kalau frontier lebih jauh, dibuktikan dulu: jumlah baris `(lo, frontier]`
   di tujuan harus sama dengan di sumber. `span_where()` membangun predikat
   untuk KEDUA sisi supaya perbandingannya sah.
4. Cocok → frontier dipakai & disimpan sebagai kursor (jadi cek ini sekali
   saja). Beda → **ada lubang**; melompat akan MELEWATI baris selamanya, jadi
   kursor lama yang dipakai dan span itu dijalani ulang.

Aman karena isi satu span selalu prefiks: satu span dimiliki satu worker, yang
berjalan urut PK, dan writer berhenti pada kegagalan tulis pertama sehingga tak
ada yang mendarat di seberang lubang. Yang bisa melanggar asumsi itu hanya
batas span yang berubah antar-run — dan batas itu dipaku di `bounds_json`.

- **Progres = yang tersimpan, bukan yang ditarik.** `INSERT IGNORE` membuang
  duplikat diam-diam; kalau progres menghitung baris yang ditarik, angkanya
  melar melewati isi tujuan dan run berikutnya — yang menghitung ulang dari
  `COUNT(*)` — terlihat seperti MUNDUR. Writer memakai `affected_rows`, jadi
  posisi selalu sama dengan isi tujuan. Byte **kawat** tidak dipotong: duplikat
  tetap lewat kabel, dan kecepatan unduh mengukur jaringan.
- Syarat resume benar: data sumber **statis** + `ORDER BY` deterministik
  (PK → else semua kolom).

---

## 7c. Timeout & ukuran batch adaptif

Kegagalan transient **tidak** diperlakukan sama:

| Kegagalan | Reaksi |
|---|---|
| **timeout** | payload kebesaran → batch dibagi dua, identitas & circuit **tetap** |
| **koneksi putus** | socket baru, identitas & circuit **tetap** |
| **HTTP 504** | sama dengan timeout → batch dikecilkan, identitas **tetap** |
| **HTTP 502/503/429** | gateway sibuk → backoff & ulangi sampai `--retries` habis |
| **HTTP 4xx/5xx lain** | fatal, tidak di-retry (jawaban nyata server = bug) |
| gagal berulang | baru rotasi identitas |

Status gateway sengaja **tidak** ikut jalur fatal. 504 adalah peristiwa yang
sama persis dengan timeout soket kita sendiri — upstream tak menjawab tepat
waktu; yang berbeda hanya SIAPA yang melapor (proxy di depan target, bukan
socket kita). Sebelum ini, satu 504 memasang `ctx["fatal"]` dan mematikan 20
worker sekaligus setelah 8 menit kerja pada run `katam` yang nyata.

**PK komposit tak pernah boleh memakai `keyset`.** Lane itu berpaginasi dengan
`WHERE lead > terakhir`, yang hanya benar kalau kolom terdepan UNIK. Pada PK
komposit, begitu satu halaman berakhir di tengah kelompok baris yang berbagi
nilai lead, sisa kelompok itu DILEWATI selamanya — dan saat resume `MAX(lead)`
sudah berada di ujung tabel, jadi tabelnya terlihat SELESAI padahal bolong.
Terukur pada endpoint nyata, tabel 360.000 baris dengan 36 baris per nilai lead:
`keyset` mengembalikan 359.716 (hilang 284), `key_span` mengembalikan 360.000.
Di `katam_new`.`t3_katam_lahan` (47,7 juta baris, 1,34 juta lead unik) gejalanya:
kurang 458.509 baris dengan angka yang PERSIS SAMA tiap run.

Karena itu PK komposit tanpa partisi apa pun tetap SATU task, tapi lewat
`key_span` dengan rentang `(None, None)`: tuple PK penuh, batas bawah sargable,
kursor per halaman, dan rekonsiliasi frontier yang mendeteksi lubangnya.

**Kursor span harus sargable.** Perbandingan tuple `(a,b,c,d) > (...)` benar
secara logika tapi tak bisa dipakai optimizer untuk MEMPOSISIKAN indeks. Kalau
batas bawah span tetap dipatok di `lo`, server memindai dari awal span lalu
membuang semua baris sampai lewat kursor — biayanya sebanding JARAK kursor dari
`lo`, dan sama sekali tak terpengaruh `LIMIT`. Karena itu batas bawah dimajukan
ke nilai kursor (sudah tersirat oleh tuple-nya, jadi cakupan tak berubah):

| | `Handler_read_next` untuk 2.808 baris |
|---|---|
| `lead > lo` (dipatok di awal span) | 902.802 |
| `lead >= kursor` | 2.812 |

Gejalanya di run `katam`: `LIMIT` dikecilkan 16x (2808 → 175) sementara latensi
TIDAK bergerak (~61 detik, mentok di batas gateway 60s), jadi tiap halaman
berakhir 504 dan tak ada data yang masuk. Ukuran batch tak pernah bisa menolong
kalau biayanya ada di PENCARIAN, bukan di muatan.

**Jebakan identitas modul.** `blind_dump_http.py` adalah entry point sekaligus
library: dijalankan sebagai skrip namanya `__main__`, lalu `parallel.py`
meng-`import blind_dump_http` — file yang SAMA — sehingga Python memuatnya DUA
KALI. Kelas hasil dua pemuatan itu beda objek, jadi `except D.QueryTimeout` di
lane fetch tak pernah cocok dengan `QueryTimeout` yang dilempar `Tarik` milik
`__main__`, dan SELURUH tabel di jalur ini mati diam-diam: tiap timeout lolos ke
handler umum `worker_loop` dan MENGGUGURKAN tabelnya alih-alih mengecilkan
batch. `register_as_library()` dipanggil saat modul dimuat untuk mendaftarkan
`__main__` di `sys.modules` dengan nama library-nya. Diukur (endpoint lokal,
`--timeout 2`, 4 worker): tanpa alias 9 tabel ditunda & 0 baris tersimpan;
dengan alias 32 timeout, 0 ditunda, 400.000/400.000 baris.

Mengulang SQL yang sama setelah timeout hanya membakar timeout berikutnya, dan
membuang circuit yang sehat justru memperlambat. Untuk lane `pk_range`/`key_range`
"mengecilkan batch" berarti **membelah partisi**, karena partisi adalah satuan
checkpoint; tiap belahan dicatat sendiri.

---

## 8. Catatan & batasan

- Verifikasi hasil (round-trip) gampang: bandingkan `COUNT(*)` atau
  `BIT_XOR(CRC32(...))` antara db sumber dan db tujuan.
- Ke target **remote**: selalu `--verify` (cert valid) — tanpa itu exit
  node/proxy bisa MITM koneksi "terenkripsi".
- Layer security **tidak** menutup: **pola perilaku** (enumerasi
  `information_schema`) dan **isi SQL** — server target tetap mendekripsi &
  melihatnya. "Anonim" relatif terhadap target.
- Pagination `LIMIT/OFFSET` diurutkan deterministik: by PK bila ada, else
  **semua kolom** (`ORDER BY 1, 2, …, n`) — bukan `ORDER BY 1`. Syarat agar
  OFFSET-resume stabil pada data statis.

---

## 9. Empat jalur (lane) per tabel

Lane menentukan seberapa paralel sebuah tabel bisa dikerjakan. Dipilih otomatis
saat discovery — **tanpa asumsi apa pun tentang skema target**:

| Lane | Syarat | Paralel dalam-tabel? |
|---|---|---|
| `pk_range` | PK satu kolom & numerik | ya — rentang PK dibagi jendela |
| `key_range` | PK komposit / non-numerik, dan nilai kunci terdepan bisa dienumerasi (≤ `--key-cap`) | ya — daftar nilai dibagi potongan |
| `keyset` | PK ada tapi nilai kunci terlalu banyak untuk dienumerasi | **tidak** — 1 task/tabel |
| `offset` | tanpa PK sama sekali | **tidak** — 1 task/tabel |

`key_range` menemukan batas partisinya saat runtime dengan satu request
berbatas: `SELECT DISTINCT <pk_terdepan> … LIMIT key_cap+1` (loose index scan,
murah berapa pun besar tabelnya). Kalau kardinalitasnya melebihi cap, tabel itu
**mundur ke `keyset` dan dilaporkan**, bukan diam-diam.

Baris rencana sebelum dump dimulai memberi tahu seberapa paralel run ini:

```
1200 task dari 64 tabel key_range=1180, keyset=18, offset=2 — 20 tabel TIDAK paralel
```

`keyset` besar → naikkan `--key-cap`. Tanpa lane `key_range`, tabel ber-PK
komposit hanya dapat SATU task, jadi worker lain kehabisan kerja lalu **keluar**
(slot yang tampak `idle` di dashboard adalah worker yang sudah selesai & mati).

---

## Ringkas

| | `--no-secure` | Default (security aktif) |
|---|---|---|
| Transport | urllib langsung | curl_cffi (keep-alive + gzip) |
| Server lihat UA | `Python-urllib/3.x` | browser (impersonate `chrome`) |
| IP | asli | exit Tor/proxy (bila `--tor`/`--proxy`) |
| JA3 | python | Chrome |
| Pretest anonimitas | tidak | ya (3x ganti exit sebelum menyerah) |
| `--workers > 1` | diblokir | boleh (wajib Tor/proxy) |
