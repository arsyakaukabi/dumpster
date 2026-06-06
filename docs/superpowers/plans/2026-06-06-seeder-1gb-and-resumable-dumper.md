# Seeder 1GB + Resumable Dumper Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** (1) Perbesar seeder agar mengisi MariaDB sampai ~1 GB data dengan tabel dominan (skewed); (2) jadikan dumpster punya progress bar, bisa di-pause (Ctrl-C) & resume, lewat satu worker, menulis hanya ke MariaDB.

**Architecture:** Seeder konek langsung (pymysql), bikin skema acak + 1–2 tabel "big" berkolom padding, lalu bulk-insert sampai `SUM(DATA_LENGTH) ≥ target`. Dumpster tetap **blind**: paginasi **pure OFFSET** dengan `ORDER BY` deterministik (PK/unique → else semua kolom); **resume diturunkan dari `COUNT(*)` dest** (offset lanjut = jumlah baris yang sudah ada di tujuan), schema resume-safe (`CREATE … IF NOT EXISTS`, `--fresh` untuk mulai bersih); pause = Ctrl-C graceful (selesaikan batch lalu berhenti), rerun = lanjut.

**Tech Stack:** Python 3.12 stdlib, `pymysql` (sudah terpasang), MariaDB 10.11. Service `/tarik` (FastAPI) sudah ada. Layer security (`security.py`) sudah ada & tetap kompatibel.

---

## Konvensi plan ini (baca dulu)

- **Tidak ada pytest/git di repo ini.** Test untuk fungsi murni ditulis sebagai
  skrip `assert` stdlib di `tests/`, dijalankan `python3 tests/<file>.py` (exit 0 =
  lulus, mencetak `OK`). Verifikasi DB/integrasi = perintah `mysql`/menjalankan
  script + cek output. Ini gaya validasi proyek (empiris terhadap MariaDB live).
- **Git opsional.** Repo belum di-`git init`. Langkah `git commit` boleh dilewati,
  atau jalankan **Task 0** dulu. Bila git dipakai: jangan commit di branch default
  tanpa branch baru.
- Semua perintah diasumsikan dijalankan dari root proyek
  `/home/arsyakaukabi/Desktop/Siap Tanam 2.0/dumpster` kecuali disebut lain.
- Kredensial: MariaDB `127.0.0.1:3306` user `admin`/`admin`. Service `/tarik` di
  `https://localhost:8000`. Service harus hidup untuk semua verifikasi dumper:
  `./run_service.sh status` (start: `./run_service.sh`).

---

## File Structure

| File | Aksi | Tanggung jawab |
|------|------|----------------|
| `seeder/seed_random.py` | modify | Refactor: ekstrak `render_row_values()` agar bisa dipakai ulang oleh seeder bulk |
| `seeder/seed_big.py` | create | Engine seeder 1GB: skema acak + tabel big + bulk-insert sampai target byte |
| `dumpster/progress.py` | create | Progress bar (TTY + fallback non-TTY) + formatter murni |
| `dumpster/blind_dump_http.py` | modify | OFFSET deterministik, resume dari COUNT(*) dest, pause Ctrl-C, schema resume-safe, DB-only (buang FileSink/`--out`) |
| `run_dump.sh` | modify | Tambah catatan flag `--fresh`; tetap default tanpa security |
| `docs/dumpster.md` | modify | Dokumentasikan progress/resume/pause/`--fresh` |
| `tests/test_seed_render.py` | create | Test refactor seeder |
| `tests/test_progress.py` | create | Test formatter progress |
| `tests/test_order_by.py` | create | Test `order_by_clause` |

---

## Task 0 (opsional): init git

- [ ] **Step 1: init repo & commit baseline**

```bash
cd "/home/arsyakaukabi/Desktop/Siap Tanam 2.0/dumpster"
git init -q && git add -A && git commit -q -m "chore: baseline before 1GB seeder + resumable dumper" && echo COMMITTED
```

Bila tak memakai git, lewati semua langkah `git commit` di bawah.

---

# PHASE A — Seeder sampai 1 GB

## Task A1: Ekstrak `render_row_values()` di seeder

**Files:**
- Modify: `seeder/seed_random.py` (tambah fungsi sebelum `emit_inserts` di ~baris 325; ubah `emit_inserts` ~baris 326-356)
- Test: `tests/test_seed_render.py`

- [ ] **Step 1: Tulis test yang gagal**

`tests/test_seed_render.py`:

```python
import os, sys, random
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "seeder"))
import seed_random as S

def test_render_row_values_shape():
    rng = random.Random(1)
    t = S.build_schema(rng, 1)[0]
    row = S.render_row_values(t, rng, 1)
    assert isinstance(row, str) and row.startswith("(") and row.endswith(")"), row

def test_emit_inserts_uses_renderer():
    rng = random.Random(2)
    t = S.build_schema(rng, 1)[0]
    t.n_rows = 3
    sql = S.emit_inserts(t, rng)
    assert f"INSERT INTO `{t.name}`" in sql
    assert sql.strip().endswith(";")

if __name__ == "__main__":
    test_render_row_values_shape()
    test_emit_inserts_uses_renderer()
    print("OK")
```

- [ ] **Step 2: Jalankan, pastikan GAGAL**

Run: `python3 tests/test_seed_render.py`
Expected: `AttributeError: module 'seed_random' has no attribute 'render_row_values'`

- [ ] **Step 3: Tambah `render_row_values` + refactor `emit_inserts`**

Di `seeder/seed_random.py`, sisipkan fungsi baru tepat sebelum `def emit_inserts`:

```python
def render_row_values(t, rng, i):
    """Bangun satu baris '(v1, v2, ...)' untuk INSERT memakai generator kolom.

    `i` = indeks baris GLOBAL (mulai 1). Penting: kolom `code` UNIQUE memakai
    `i` sebagai seq, jadi `i` harus strictly increasing lintas batch agar unik."""
    vals = []
    for c in t.columns:
        v = c.gen(rng, i)
        if c.nullable and not c.unique and rng.random() < 0.1:
            v = "NULL"
        vals.append(v)
    for fk in t.fks:
        if fk["nullable"] and rng.random() < 0.2:
            vals.append("NULL")
        else:
            vals.append(str(rng.randint(1, max(1, fk["ref_rows"]))))
    return "(" + ", ".join(vals) + ")"
```

Ganti seluruh body `emit_inserts` (baris 326-356) menjadi:

```python
def emit_inserts(t, rng, batch=100):
    col_names = [c.name for c in t.all_value_columns()]
    col_list = ", ".join(f"`{c}`" for c in col_names)
    out, buf = [], []
    for i in range(1, t.n_rows + 1):
        buf.append(render_row_values(t, rng, i))
        if len(buf) >= batch:
            out.append(f"INSERT INTO `{t.name}` ({col_list}) VALUES\n"
                       + ",\n".join(buf) + ";")
            buf = []
    if buf:
        out.append(f"INSERT INTO `{t.name}` ({col_list}) VALUES\n"
                   + ",\n".join(buf) + ";")
    return "\n".join(out)
```

- [ ] **Step 4: Jalankan test, pastikan LULUS**

Run: `python3 tests/test_seed_render.py`
Expected: `OK`

- [ ] **Step 5: Regression — generator .sql lama masih jalan**

Run: `cd seeder && python3 seed_random.py --out /tmp/seed_check.sql --seed 1 && grep -c "INSERT INTO" /tmp/seed_check.sql && cd ..`
Expected: angka > 0 (mis. 5), tanpa error.

- [ ] **Step 6: Commit**

```bash
git add seeder/seed_random.py tests/test_seed_render.py && git commit -q -m "refactor(seeder): extract render_row_values" && echo OK
```

---

## Task A2: Skeleton `seed_big.py` (skema + tabel big + padding)

**Files:**
- Create: `seeder/seed_big.py`

- [ ] **Step 1: Tulis skeleton**

`seeder/seed_big.py`:

```python
#!/usr/bin/env python3
"""
Seeder skala besar: isi MariaDB sampai ~target byte (default 1 GB) dengan
skema acak + 1-2 tabel "big" (skewed). Konek langsung (pymysql), bulk
multi-row INSERT, ukur via SUM(DATA_LENGTH) (di-refresh ANALYZE TABLE).

Menulis ke DB SUMBER (yang dibaca service /tarik). Kredensial dari .env (DB_*).

Contoh:
    python3 seed_big.py --db seed_big_db --target-bytes 1000000000
    python3 seed_big.py --db seed_big_db --target-bytes 50000000   # 50MB cepat
"""
import argparse
import os
import sys
import time
import random

import pymysql

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import seed_random as S


def load_dotenv():
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(os.getcwd(), ".env"),
                 os.path.join(here, ".env"),
                 os.path.join(os.path.dirname(here), ".env")):
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(),
                                              v.strip().strip('"').strip("'"))
            return path
    return None


def pad_gen(width):
    def _gen(rng, i):
        return S.sql_str(" ".join(rng.choice(S.WORDS)
                                  for _ in range(max(1, width // 6))))
    return _gen


def main():
    load_dotenv()
    ap = argparse.ArgumentParser(description="Seeder MariaDB sampai ~target byte")
    ap.add_argument("--db", default="seed_big_db")
    ap.add_argument("--target-bytes", type=int, default=1_000_000_000)
    ap.add_argument("--tables", type=int, default=None, help="jumlah tabel (default acak 6-8)")
    ap.add_argument("--big", type=int, default=2, help="berapa tabel 'big'")
    ap.add_argument("--pad-width", type=int, default=800, help="lebar kolom payload (byte)")
    ap.add_argument("--rows-per-stmt", type=int, default=1000)
    ap.add_argument("--commit-every", type=int, default=50000)
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    seed = args.seed if args.seed is not None else random.SystemRandom().randint(1, 2**31 - 1)
    rng = random.Random(seed)
    n_tables = args.tables or rng.randint(6, 8)
    tables = S.build_schema(rng, n_tables)

    big = rng.sample(tables, min(args.big, len(tables)))
    for bt in big:
        bt.columns.append(S.Column("payload", "TEXT", nullable=False,
                                   gen=pad_gen(args.pad_width)))

    print(f"seed={seed} tables={n_tables} big={[b.name for b in big]} "
          f"target={args.target_bytes/1e6:.0f}MB")
    # koneksi & sisanya diisi Task A3-A5
    print("TODO: connect & seed")


if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Jalankan skeleton (tanpa konek DB)**

Run: `cd seeder && python3 seed_big.py --db seed_big_db --target-bytes 50000000 --seed 7 && cd ..`
Expected: baris `seed=7 tables=... big=[...] target=50MB` lalu `TODO: connect & seed`.

- [ ] **Step 3: Commit**

```bash
git add seeder/seed_big.py && git commit -q -m "feat(seeder): seed_big skeleton (schema + big tables + padding)" && echo OK
```

---

## Task A3: `seed_big` — buat schema di DB (fresh)

**Files:**
- Modify: `seeder/seed_big.py` (ganti baris `print("TODO: connect & seed")`)

- [ ] **Step 1: Tambah helper koneksi + pembuatan schema**

Di `seed_big.py`, tambah fungsi-fungsi ini sebelum `def main`:

```python
def connect(db=None):
    return pymysql.connect(
        host=os.environ.get("DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DB_PORT", "3306")),
        user=os.environ.get("DB_USER", "admin"),
        password=os.environ.get("DB_PASS", "admin"),
        database=db, charset="utf8mb4", autocommit=False)


def create_schema(cur, db, tables, rng):
    cur.execute("SET FOREIGN_KEY_CHECKS=0")
    cur.execute(f"DROP DATABASE IF EXISTS `{db}`")
    cur.execute(f"CREATE DATABASE `{db}` DEFAULT CHARACTER SET utf8mb4")
    cur.execute(f"USE `{db}`")
    for t in tables:
        ddl = S.emit_create_table(t, rng).rstrip().rstrip(";")
        cur.execute(ddl)
```

- [ ] **Step 2: Panggil dari `main` (ganti baris TODO)**

Ganti `print("TODO: connect & seed")` dengan:

```python
    conn = connect()
    cur = conn.cursor()
    create_schema(cur, args.db, tables, rng)
    conn.commit()
    print(f"schema dibuat: {n_tables} tabel di `{args.db}`")
    # insert data diisi Task A4-A5
    conn.close()
```

- [ ] **Step 3: Verifikasi schema terbuat**

Run:
```bash
cd seeder && python3 seed_big.py --db seed_big_db --target-bytes 50000000 --seed 7 && cd ..
mysql -h 127.0.0.1 -u admin -padmin 2>/dev/null -e "SELECT COUNT(*) AS tabel FROM information_schema.tables WHERE table_schema='seed_big_db';"
```
Expected: `schema dibuat: N tabel`, lalu `tabel` = N (6-8).

- [ ] **Step 4: Commit**

```bash
git add seeder/seed_big.py && git commit -q -m "feat(seeder): seed_big create schema in DB" && echo OK
```

---

## Task A4: `seed_big` — insert tabel kecil penuh

**Files:**
- Modify: `seeder/seed_big.py`

- [ ] **Step 1: Tambah helper `insert_rows`**

Sebelum `def main`, tambah:

```python
def insert_rows(cur, t, rng, count, start_i, rows_per_stmt=1000):
    """Insert `count` baris ke `t`, mulai indeks global `start_i`.
    Return indeks `i` berikutnya (untuk lanjut batch)."""
    col_names = [c.name for c in t.all_value_columns()]
    col_list = ", ".join(f"`{c}`" for c in col_names)
    i = start_i
    remaining = count
    while remaining > 0:
        n = min(rows_per_stmt, remaining)
        buf = [S.render_row_values(t, rng, i + k) for k in range(n)]
        cur.execute(f"INSERT INTO `{t.name}` ({col_list}) VALUES " + ", ".join(buf))
        i += n
        remaining -= n
    return i
```

- [ ] **Step 2: Insert tabel kecil di `main`**

Tepat setelah `conn.commit()` (post-schema) dan sebelum `conn.close()`, tambah:

```python
    big_set = {b.name for b in big}
    for t in tables:
        if t.name in big_set:
            continue
        insert_rows(cur, t, rng, count=t.n_rows, start_i=1,
                    rows_per_stmt=args.rows_per_stmt)
    conn.commit()
    print(f"tabel kecil terisi ({len(tables) - len(big)} tabel)")
```

- [ ] **Step 3: Verifikasi tabel kecil terisi**

Run:
```bash
cd seeder && python3 seed_big.py --db seed_big_db --target-bytes 50000000 --seed 7 && cd ..
mysql -h 127.0.0.1 -u admin -padmin seed_big_db 2>/dev/null -e "SELECT table_name, table_rows FROM information_schema.tables WHERE table_schema='seed_big_db';"
```
Expected: tabel non-big punya baris > 0 (25-150), tabel big masih 0.

- [ ] **Step 4: Commit**

```bash
git add seeder/seed_big.py && git commit -q -m "feat(seeder): seed_big insert small tables" && echo OK
```

---

## Task A5: `seed_big` — bulk-insert tabel big sampai target byte

**Files:**
- Modify: `seeder/seed_big.py`

- [ ] **Step 1: Tambah helper ukur & analyze**

Sebelum `def main`:

```python
def data_length(cur, db):
    cur.execute("SELECT IFNULL(SUM(DATA_LENGTH),0) "
                "FROM information_schema.tables WHERE table_schema=%s", (db,))
    return int(cur.fetchone()[0])


def analyze(cur, names):
    cur.execute("ANALYZE TABLE " + ", ".join(f"`{n}`" for n in names))
    cur.fetchall()  # ANALYZE mengembalikan baris status
```

- [ ] **Step 2: Loop bulk di `main`**

Tepat setelah blok "tabel kecil terisi" dan sebelum `conn.close()`, tambah:

```python
    next_i = {b.name: 1 for b in big}
    inserted = {b.name: 0 for b in big}
    big_names = [b.name for b in big]
    t0 = time.monotonic()
    size = data_length(cur, args.db)
    while size < args.target_bytes:
        for bt in big:
            next_i[bt.name] = insert_rows(cur, bt, rng,
                                          count=args.commit_every,
                                          start_i=next_i[bt.name],
                                          rows_per_stmt=args.rows_per_stmt)
            inserted[bt.name] += args.commit_every
            conn.commit()
        analyze(cur, big_names)
        size = data_length(cur, args.db)
        total_rows = sum(inserted.values())
        rate = total_rows / max(1e-6, time.monotonic() - t0)
        sys.stderr.write(
            f"\r{size/1e6:8.1f}/{args.target_bytes/1e6:.0f} MB  "
            f"rows={total_rows:,}  {rate:,.0f} rows/s")
        sys.stderr.flush()
    sys.stderr.write("\n")
    print(f"selesai: {size/1e6:.1f} MB, rows_big={inserted}")
    conn.close()
```

(Hapus baris `conn.close()` lama yang ada sebelumnya agar tidak dobel.)

- [ ] **Step 3: Verifikasi target byte tercapai (target kecil dulu)**

Run:
```bash
cd seeder && python3 seed_big.py --db seed_big_db --target-bytes 50000000 --seed 7 && cd ..
mysql -h 127.0.0.1 -u admin -padmin 2>/dev/null -e "SELECT ROUND(SUM(DATA_LENGTH)/1e6,1) AS mb FROM information_schema.tables WHERE table_schema='seed_big_db';"
```
Expected: `selesai: >=50.0 MB`; query `mb` ≥ 50. Tabel big mendominasi (cek per-tabel bila perlu).

- [ ] **Step 4: Commit**

```bash
git add seeder/seed_big.py && git commit -q -m "feat(seeder): bulk-fill big tables to target bytes" && echo OK
```

- [ ] **Step 5: (Manual, lama) Jalankan target 1 GB sungguhan**

Run: `cd seeder && python3 seed_big.py --db seed_big_db --target-bytes 1000000000 --seed 7 && cd ..`
Expected: berhenti di ≥ 1000 MB. (Bisa beberapa menit; ini dataset uji dumper di Phase B.)

---

# PHASE B — Dumpster: progress + resume + pause (DB-only)

## Task B1: `progress.py` — formatter murni (TDD)

**Files:**
- Create: `dumpster/progress.py`
- Test: `tests/test_progress.py`

- [ ] **Step 1: Tulis test yang gagal**

`tests/test_progress.py`:

```python
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import progress as P

def test_human_count():
    assert P.human_count(1_520_000) == "1.52M", P.human_count(1_520_000)
    assert P.human_count(42_000) == "42.0k", P.human_count(42_000)
    assert P.human_count(950) == "950", P.human_count(950)

def test_fmt_eta():
    assert P.fmt_eta(11) == "11s"
    assert P.fmt_eta(200) == "3m20s"
    assert P.fmt_eta(3725) == "1h02m"
    assert P.fmt_eta(None) == "?"

def test_render_bar():
    bar = P.render_bar(76, 100, 10)
    assert bar.startswith("|#######"), bar
    assert "76.0%" in bar
    assert P.render_bar(0, 0, 10).endswith("0.0%")

if __name__ == "__main__":
    test_human_count(); test_fmt_eta(); test_render_bar()
    print("OK")
```

- [ ] **Step 2: Jalankan, pastikan GAGAL**

Run: `python3 tests/test_progress.py`
Expected: `ModuleNotFoundError: No module named 'progress'`

- [ ] **Step 3: Tulis formatter**

`dumpster/progress.py`:

```python
#!/usr/bin/env python3
"""Progress bar untuk dumpster: bar carriage-return saat TTY, baris berkala
saat non-TTY (background/log/pipe). Plus formatter murni."""
import sys
import time


def human_count(n):
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def fmt_eta(seconds):
    if seconds is None or seconds != seconds or seconds < 0:
        return "?"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def render_bar(done, total, width=20):
    frac = 0.0 if total <= 0 else min(1.0, done / total)
    fill = int(frac * width)
    return "|" + "#" * fill + " " * (width - fill) + f"| {frac * 100:4.1f}%"
```

- [ ] **Step 4: Jalankan test, pastikan LULUS**

Run: `python3 tests/test_progress.py`
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add dumpster/progress.py tests/test_progress.py && git commit -q -m "feat(dumpster): progress formatters" && echo OK
```

---

## Task B2: `progress.py` — kelas `Progress`

**Files:**
- Modify: `dumpster/progress.py`
- Test: `tests/test_progress.py` (tambah satu test)

- [ ] **Step 1: Tambah test non-TTY**

Tambahkan ke `tests/test_progress.py` (sebelum blok `if __name__`):

```python
def test_progress_non_tty():
    import io
    buf = io.StringIO()
    pr = P.Progress(grand_total=100, done_already=0, out=buf, tty=False, min_interval=0)
    pr.start_table("orders", 100, 0)
    pr.update(50)
    pr.close()
    s = buf.getvalue()
    assert "orders" in s and "overall" in s, s
```

Dan panggil di blok main: tambah `test_progress_non_tty()` sebelum `print("OK")`.

- [ ] **Step 2: Jalankan, pastikan GAGAL**

Run: `python3 tests/test_progress.py`
Expected: `AttributeError: module 'progress' has no attribute 'Progress'`

- [ ] **Step 3: Tambah kelas `Progress`**

Tambahkan ke akhir `dumpster/progress.py`:

```python
class Progress:
    """Lacak progress per-tabel + overall. TTY -> bar \\r; non-TTY -> baris."""
    def __init__(self, grand_total, done_already=0, out=None, tty=None,
                 min_interval=2.0):
        self.grand = max(0, int(grand_total))
        self.overall = int(done_already)
        self.base = int(done_already)
        self.out = out or sys.stderr
        self.tty = self.out.isatty() if tty is None else tty
        self.min_interval = min_interval
        self.start = time.monotonic()
        self.last = 0.0
        self.cur = None
        self.cur_done = 0
        self.cur_total = 0

    def start_table(self, name, total, done):
        self.cur = name
        self.cur_total = int(total)
        self.cur_done = int(done)
        self._render(force=True)

    def update(self, delta):
        self.cur_done += delta
        self.overall += delta
        self._render()

    def finish_table(self):
        self._render(force=True)
        if self.tty:
            self.out.write("\n")
            self.out.flush()

    def paused(self):
        self.finish_table()

    def close(self):
        self._render(force=True)
        if self.tty:
            self.out.write("\n")
            self.out.flush()

    def _render(self, force=False):
        now = time.monotonic()
        gap = 0.1 if self.tty else self.min_interval
        if not force and now - self.last < gap:
            return
        self.last = now
        elapsed = now - self.start
        session = self.overall - self.base
        rate = session / elapsed if elapsed > 0 else 0
        eta = fmt_eta((self.grand - self.overall) / rate) if rate > 0 else "?"
        line = (f"[{(self.cur or '-'):<12}] "
                f"{human_count(self.cur_done)}/{human_count(self.cur_total)} "
                f"{render_bar(self.cur_done, self.cur_total, 10)}  "
                f"overall {render_bar(self.overall, self.grand, 8)}  "
                f"{human_count(int(rate))}/s ETA {eta}")
        if self.tty:
            self.out.write("\r" + line + "    ")
            self.out.flush()
        else:
            self.out.write(line + "\n")
            self.out.flush()
```

- [ ] **Step 4: Jalankan test, pastikan LULUS**

Run: `python3 tests/test_progress.py`
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add dumpster/progress.py tests/test_progress.py && git commit -q -m "feat(dumpster): Progress class (TTY + non-TTY)" && echo OK
```

---

## Task B3: `order_by_clause` di dumpster (TDD)

**Files:**
- Modify: `dumpster/blind_dump_http.py` (tambah fungsi setelah `discover_pk`, ~baris 228)
- Test: `tests/test_order_by.py`

- [ ] **Step 1: Tulis test yang gagal**

`tests/test_order_by.py`:

```python
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D

def test_order_by_clause():
    assert D.order_by_clause(["a", "b"], 5) == "`a`, `b`"
    assert D.order_by_clause([], 3) == "1, 2, 3"
    assert D.order_by_clause(None, 2) == "1, 2"

if __name__ == "__main__":
    test_order_by_clause()
    print("OK")
```

- [ ] **Step 2: Jalankan, pastikan GAGAL**

Run: `python3 tests/test_order_by.py`
Expected: `AttributeError: module 'blind_dump_http' has no attribute 'order_by_clause'`

- [ ] **Step 3: Tambah fungsi**

Di `dumpster/blind_dump_http.py`, tepat setelah fungsi `discover_pk` (sebelum `def get_create`):

```python
def order_by_clause(pk_cols, n_cols):
    """ORDER BY deterministik: pakai PK/unique bila ada, else semua kolom
    posisional (1..n). Syarat agar OFFSET-resume stabil antar-run."""
    if pk_cols:
        return ", ".join(f"`{c}`" for c in pk_cols)
    return ", ".join(str(i) for i in range(1, n_cols + 1))
```

- [ ] **Step 4: Jalankan test, pastikan LULUS**

Run: `python3 tests/test_order_by.py`
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add dumpster/blind_dump_http.py tests/test_order_by.py && git commit -q -m "feat(dumpster): deterministic order_by_clause" && echo OK
```

---

## Task B4: `MariaDBSink` resume-safe + buang FileSink/`--out`

**Files:**
- Modify: `dumpster/blind_dump_http.py` (kelas `MariaDBSink` ~baris 313-333; kelas `FileSink` ~baris 291-310; tambah helper `idempotent_ddl`)

- [ ] **Step 1: Hapus `FileSink`**

Hapus seluruh kelas `FileSink` (baris ~291-310, dari `class FileSink:` sampai sebelum `class MariaDBSink:`).

- [ ] **Step 2: Ganti `MariaDBSink` menjadi resume-safe**

Ganti seluruh kelas `MariaDBSink` dengan:

```python
class MariaDBSink:
    """Tulis dump LANGSUNG ke MariaDB tujuan, resume-safe."""
    def __init__(self, conf):
        import pymysql
        self.label = f"{conf['user']}@{conf['host']}:{conf['port']}"
        self.conn = pymysql.connect(autocommit=True, **conf)
        self.cur = self.conn.cursor()
        self.cur.execute("SET FOREIGN_KEY_CHECKS=0")

    def execute(self, sql):
        self.cur.execute(sql)

    def ensure_database(self, db, fresh=False):
        if fresh:
            self.cur.execute(f"DROP DATABASE IF EXISTS `{db}`")
        self.cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db}` "
                         f"DEFAULT CHARACTER SET utf8mb4")
        self.cur.execute(f"USE `{db}`")

    def count_dest(self, table):
        self.cur.execute(f"SELECT COUNT(*) FROM `{table}`")
        return int(self.cur.fetchone()[0])

    def finish(self):
        self.cur.close()
        self.conn.close()
        sys.stderr.write(f"\nSelesai -> MariaDB {self.label}\n")
```

- [ ] **Step 3: Tambah helper `idempotent_ddl`**

Tepat sebelum `class MariaDBSink:`:

```python
def idempotent_ddl(ddl, is_view):
    """Ubah DDL hasil SHOW CREATE jadi idempotent (resume-safe, tanpa DROP)."""
    if is_view:
        return ddl.replace("CREATE ", "CREATE OR REPLACE ", 1)
    return ddl.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
```

- [ ] **Step 4: Cek sintaks (belum jalan penuh, main belum diubah)**

Run: `python3 -c "import ast; ast.parse(open('dumpster/blind_dump_http.py').read()); print('SYNTAX OK')"`
Expected: `SYNTAX OK` (error referensi `FileSink`/`order_by_clause` belum, itu di `main` yang diganti Task B7).

- [ ] **Step 5: Commit**

```bash
git add dumpster/blind_dump_http.py && git commit -q -m "feat(dumpster): resume-safe MariaDBSink, drop FileSink" && echo OK
```

---

## Task B5: Signal handler (pause) + exception `Paused`

**Files:**
- Modify: `dumpster/blind_dump_http.py` (tambah `import signal`; tambah blok setelah import)

- [ ] **Step 1: Tambah import & handler**

Di blok import atas, tambah baris `import signal` (dekat `import sys`).

Tepat setelah definisi `DATETIME_TYPES = {...}` (sebelum `def plain_opener`), tambah:

```python
# ---------------------------------------------------------------------------
# Pause: Ctrl-C graceful. Handler set flag; loop dump berhenti di sela batch.
# Ctrl-C kedua -> KeyboardInterrupt (abort; batch in-flight rollback, aman).
# ---------------------------------------------------------------------------
_STOP = {"flag": False}


class Paused(Exception):
    pass


def install_pause_handler():
    def handler(signum, frame):
        if _STOP["flag"]:
            raise KeyboardInterrupt
        _STOP["flag"] = True
        sys.stderr.write("\n[pause] menyelesaikan batch berjalan lalu "
                         "berhenti... (Ctrl-C lagi = abort)\n")
    signal.signal(signal.SIGINT, handler)
```

- [ ] **Step 2: Cek sintaks**

Run: `python3 -c "import ast; ast.parse(open('dumpster/blind_dump_http.py').read()); print('SYNTAX OK')"`
Expected: `SYNTAX OK`

- [ ] **Step 3: Commit**

```bash
git add dumpster/blind_dump_http.py && git commit -q -m "feat(dumpster): pause via SIGINT handler" && echo OK
```

---

## Task B6: `dump_table_data` — OFFSET + resume + progress + pause

**Files:**
- Modify: `dumpster/blind_dump_http.py` (ganti `dump_table_data` ~baris 256-288)

- [ ] **Step 1: Ganti `dump_table_data`**

Ganti seluruh fungsi `dump_table_data` dengan:

```python
def dump_table_data(t, db, table, columns, sink, batch, progress):
    """Dump data satu tabel via OFFSET. Resume: offset awal = COUNT(*) dest.
    Pause: berhenti di sela batch bila _STOP diset (raise Paused)."""
    col_names = [c[0] for c in columns]
    col_types = {c[0]: c[1] for c in columns}
    col_list = ", ".join(f"`{c}`" for c in col_names)

    pk = discover_pk(t, db, table)
    order = order_by_clause(pk, len(col_names))

    src_n = table_count(t, db, table)        # COUNT(*) eksak (denominator)
    done = sink.count_dest(table)            # resume offset (baris sudah di dest)
    progress.start_table(table, src_n, done)
    if done >= src_n:
        progress.finish_table()
        return

    offset = done
    while offset < src_n:
        if _STOP["flag"]:
            progress.paused()
            raise Paused()
        rows = t.query(
            f"SELECT {col_list} FROM `{db}`.`{table}` "
            f"ORDER BY {order} LIMIT {batch} OFFSET {offset}")
        if not rows:
            break
        values = ["(" + ", ".join(fmt_value(r[c], col_types[c])
                                  for c in col_names) + ")" for r in rows]
        sink.execute(f"INSERT INTO `{table}` ({col_list}) VALUES\n"
                     + ",\n".join(values))
        offset += len(rows)
        progress.update(len(rows))
    progress.finish_table()
```

- [ ] **Step 2: Cek sintaks**

Run: `python3 -c "import ast; ast.parse(open('dumpster/blind_dump_http.py').read()); print('SYNTAX OK')"`
Expected: `SYNTAX OK`

- [ ] **Step 3: Commit**

```bash
git add dumpster/blind_dump_http.py && git commit -q -m "feat(dumpster): offset+resume+progress+pause dump_table_data" && echo OK
```

---

## Task B7: Rewrite `main` — schema pass, grand total, dump pass, `--fresh`

**Files:**
- Modify: `dumpster/blind_dump_http.py` (impor `progress`; tambah `--fresh`; hapus `--out`; ganti badan eksekusi `main`)

- [ ] **Step 1: Impor progress**

Di `load_security_module`/atas, tambah impor `progress` via path. Tepat setelah `def load_security_module(): ...` tambah:

```python
def load_progress_module():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import progress
    return progress
```

- [ ] **Step 2: Hapus argumen `--out`, tambah `--fresh`**

Di `main`, hapus baris argumen `--out` (blok destination). Pada grup destination, tambah:

```python
    ap.add_argument("--fresh", action="store_true",
                    help="DROP DATABASE tujuan dulu (mulai dari 0, bukan resume)")
```

- [ ] **Step 3: Ganti seluruh badan eksekusi setelah `--anon-selftest`**

Cari blok `t = Tarik(...)` sampai akhir `main` (mulai dari pembuatan `Tarik` di bawah `if args.anon_selftest:`). Ganti dari baris `t = Tarik(endpoint, ...)` sampai akhir fungsi dengan:

```python
    t = Tarik(endpoint, kunci=args.kunci, verify=args.verify, security=security)

    if args.db:
        dbs = [args.db]
    else:
        dbs = discover_databases(t, args.include_system)

    if args.list:
        for db in dbs:
            print(f"[{db}]")
            for name, ttype in discover_tables(t, db):
                cnt = table_count(t, db, name) if ttype == "BASE TABLE" else "-"
                print(f"   {name:<40} {ttype:<12} rows={cnt}")
        return

    progmod = load_progress_module()
    install_pause_handler()

    dest_conf = dict(
        host=os.environ.get("DEST_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DEST_DB_PORT", "3306")),
        user=os.environ.get("DEST_DB_USER", "admin"),
        password=os.environ.get("DEST_DB_PASS", "admin"),
        charset="utf8mb4",
    )
    sink = MariaDBSink(dest_conf)
    sys.stderr.write(f"Source : {endpoint}\n")
    sys.stderr.write(f"Security: {'AKTIF' if security else 'tidak (langsung)'}\n")

    try:
        for db in dbs:
            target = args.dest_db or db
            sink.ensure_database(target, fresh=args.fresh)
            sys.stderr.write(f"DB: {db} -> {target}\n")

            tables = discover_tables(t, db)
            # pass 1: pastikan schema ada (idempotent) supaya count_dest aman
            if not args.no_create:
                for name, ttype in tables:
                    is_view = (ttype == "VIEW")
                    sink.execute(idempotent_ddl(
                        get_create(t, db, name, is_view), is_view))

            base = [name for name, ttype in tables if ttype != "VIEW"]
            src_counts = {n: table_count(t, db, n) for n in base}
            grand = sum(src_counts.values())
            done0 = sum(sink.count_dest(n) for n in base)
            progress = progmod.Progress(grand, done_already=done0)

            # pass 2: dump data
            for name in base:
                columns = discover_columns(t, db, name)
                dump_table_data(t, db, name, columns, sink, args.batch, progress)
            progress.close()

        sink.finish()
    except Paused:
        sink.finish()
        sys.stderr.write("[berhenti] jalankan perintah yang sama untuk lanjut.\n")
        sys.exit(130)
```

- [ ] **Step 4: Ubah default `--batch` jadi 10000**

Cari `ap.add_argument("--batch", type=int, default=500)` dan ganti `default=500` → `default=10000`.

- [ ] **Step 5: Cek sintaks + `--help`**

Run:
```bash
python3 -c "import ast; ast.parse(open('dumpster/blind_dump_http.py').read()); print('SYNTAX OK')"
cd dumpster && python3 blind_dump_http.py --help | grep -E "fresh|out|batch" ; cd ..
```
Expected: `SYNTAX OK`; ada `--fresh` & `--batch` (default 10000); **tidak** ada `--out`.

- [ ] **Step 6: Commit**

```bash
git add dumpster/blind_dump_http.py && git commit -q -m "feat(dumpster): resumable main (schema pass, grand total, --fresh, DB-only)" && echo OK
```

---

## Task B8: Verifikasi integrasi — dump, resume, pause

**Prasyarat:** service hidup (`./run_service.sh status` → JALAN) dan `seed_big_db`
sudah terisi (Task A5; boleh target kecil mis. 50MB agar cepat). `.env`: set
`TARIK_ENDPOINT=https://localhost:8000/tarik` (sudah ada).

- [ ] **Step 1: Dump penuh ke DB tujuan, hitung cocok**

Run:
```bash
mysql -h 127.0.0.1 -u admin -padmin -e "DROP DATABASE IF EXISTS dumpos;" 2>/dev/null
cd dumpster && python3 blind_dump_http.py --db seed_big_db --dest-db dumpos --fresh ; cd ..
mysql -h 127.0.0.1 -u admin -padmin 2>/dev/null -e "
SELECT s.table_name, s.n AS src, d.n AS dst FROM
 (SELECT table_name, table_rows n FROM information_schema.tables WHERE table_schema='seed_big_db') s;"
```
Verifikasi tegas (counts eksak per tabel):
```bash
for T in $(mysql -N -h 127.0.0.1 -u admin -padmin -e "SELECT table_name FROM information_schema.tables WHERE table_schema='seed_big_db' AND table_type='BASE TABLE';" 2>/dev/null); do
  S=$(mysql -N -h 127.0.0.1 -u admin -padmin -e "SELECT COUNT(*) FROM seed_big_db.\`$T\`;" 2>/dev/null)
  D=$(mysql -N -h 127.0.0.1 -u admin -padmin -e "SELECT COUNT(*) FROM dumpos.\`$T\`;" 2>/dev/null)
  echo "$T src=$S dst=$D $([ "$S" = "$D" ] && echo OK || echo MISMATCH)"
done
```
Expected: tiap tabel `OK` (src == dst).

- [ ] **Step 2: Resume — simulasi interupsi prefix lalu lanjut**

Hapus **ekor** (id terbesar) salah satu tabel big agar dest = prefix, lalu rerun:
```bash
T=$(mysql -N -h 127.0.0.1 -u admin -padmin -e "SELECT table_name FROM information_schema.tables WHERE table_schema='dumpos' AND table_type='BASE TABLE' ORDER BY table_rows DESC LIMIT 1;" 2>/dev/null)
echo "tabel uji resume: $T"
mysql -h 127.0.0.1 -u admin -padmin -e "DELETE FROM dumpos.\`$T\` ORDER BY \`id\` DESC LIMIT 5000;" 2>/dev/null
mysql -N -h 127.0.0.1 -u admin -padmin -e "SELECT COUNT(*) FROM dumpos.\`$T\`;" 2>/dev/null   # berkurang 5000
cd dumpster && python3 blind_dump_http.py --db seed_big_db --dest-db dumpos ; cd ..   # TANPA --fresh = resume
mysql -N -h 127.0.0.1 -u admin -padmin -e "
SELECT (SELECT COUNT(*) FROM seed_big_db.\`$T\`) AS src,
       (SELECT COUNT(*) FROM dumpos.\`$T\`) AS dst,
       (SELECT COUNT(DISTINCT id) FROM dumpos.\`$T\`) AS distinct_id;" 2>/dev/null
```
Expected: setelah resume `src == dst` dan `distinct_id == dst` (tak ada baris dobel).

- [ ] **Step 3: Pause — SIGINT graceful lalu rerun lanjut**

```bash
mysql -h 127.0.0.1 -u admin -padmin -e "DROP DATABASE IF EXISTS dumpos;" 2>/dev/null
cd dumpster
python3 blind_dump_http.py --db seed_big_db --dest-db dumpos --fresh --batch 2000 > /tmp/dmp.out 2>&1 &
PID=$!; sleep 2; kill -INT $PID; wait $PID; echo "exit=$?"
grep -i "pause\|berhenti" /tmp/dmp.out | head -2
cd ..
mysql -N -h 127.0.0.1 -u admin -padmin -e "SELECT (SELECT COUNT(*) FROM seed_big_db.\`$T\`) src, (SELECT COUNT(*) FROM dumpos.\`$T\`) partial;" 2>/dev/null
# rerun -> selesai
cd dumpster && python3 blind_dump_http.py --db seed_big_db --dest-db dumpos ; cd ..
```
Expected: setelah SIGINT ada pesan `[pause]`/`[berhenti]`, `exit=130`, `partial < src`; setelah rerun semua tabel cocok (ulangi cek Step 1 untuk dumpos).

- [ ] **Step 4: Progress non-TTY (log bersih)**

Run: `cd dumpster && python3 blind_dump_http.py --db seed_big_db --dest-db dumpos 2>&1 | tail -3 ; cd ..`
Expected: baris berkala `[<tabel>] x/y |..| overall |..| .../s ETA ...` (bukan bar `\r`), karena pipe = non-TTY.

- [ ] **Step 5: Commit (tak ada perubahan kode; tandai verifikasi)**

```bash
git commit -q --allow-empty -m "test(dumpster): verify dump/resume/pause integration" && echo OK
```

---

## Task B9: Update `run_dump.sh` + dokumentasi

**Files:**
- Modify: `run_dump.sh`, `docs/dumpster.md`

- [ ] **Step 1: Tambah catatan `--fresh` di `run_dump.sh`**

Setelah baris komentar contoh penggunaan di `run_dump.sh`, tambah:

```bash
#   ./run_dump.sh --fresh           # mulai bersih (DROP dest) — bukan resume
#   ./run_dump.sh                   # default = resume bila dest sudah ada sebagian
```

- [ ] **Step 2: Dokumentasikan progress/resume/pause di `docs/dumpster.md`**

Tambah section sebelum "## 8. Catatan & batasan":

```markdown
## 7b. Progress, resume & pause (sink MariaDB)

- **Progress**: bar per-tabel + overall (rows, %, rows/s, ETA) ke stderr; saat
  non-TTY (background/log/pipe) otomatis jadi baris berkala.
- **Resume**: offset lanjut diturunkan dari `COUNT(*)` dest — tabel dilewati bila
  `COUNT dest == COUNT sumber`. Jalankan ulang perintah yang sama untuk lanjut.
  Tanpa file checkpoint; aman dari baris dobel (tiap batch = 1 INSERT atomik).
- **Pause**: Ctrl-C → selesaikan batch berjalan lalu berhenti (exit 130); rerun =
  lanjut. Ctrl-C kedua = abort segera (batch in-flight rollback, tetap aman).
- **Mulai bersih**: `--fresh` (DROP DATABASE tujuan dulu).
- Syarat resume benar: data sumber **statis** + `ORDER BY` deterministik
  (PK/unique → else semua kolom). Hanya berlaku untuk sink MariaDB.
```

- [ ] **Step 3: Verifikasi dokumen konsisten dengan `--help`**

Run: `cd dumpster && python3 blind_dump_http.py --help | grep -E "fresh|batch" ; cd ..`
Expected: `--fresh` ada; `--batch` default 10000.

- [ ] **Step 4: Commit**

```bash
git add run_dump.sh docs/dumpster.md && git commit -q -m "docs: progress/resume/pause + --fresh" && echo OK
```

---

## Self-Review (sudah dijalankan saat menulis)

**Spec coverage:**
- Seeder 1GB (DATA_LENGTH, direct batched INSERT, skema acak + tabel big, padding) → Task A1-A5. ✓
- Pure OFFSET + ORDER BY (PK/unique → semua kolom) → B3, B6. ✓
- Denominator COUNT(*) → B6, B7. ✓
- Resume dari COUNT(*) dest, skip bila done == src → B4 (`count_dest`), B6, B7. ✓
- Schema resume-safe (IF NOT EXISTS / OR REPLACE) + `--fresh` → B4 (`idempotent_ddl`,
  `ensure_database`), B7. ✓
- Pause Ctrl-C graceful + rerun resume → B5, B6, B7. ✓
- Progress bar TTY + non-TTY → B1, B2, B7. ✓
- DB-only (buang `.sql`/`--out`/FileSink) → B4, B7. ✓
- Batch default 10000 → B7. ✓
- Paralel ditunda → tidak ada task (sesuai keputusan). ✓

**Type/nama konsisten:** `order_by_clause(pk, n)`, `MariaDBSink.count_dest(table)`,
`MariaDBSink.ensure_database(db, fresh)`, `idempotent_ddl(ddl, is_view)`,
`Progress(grand_total, done_already)` + `.start_table/.update/.finish_table/.paused/.close`,
`_STOP`, `Paused`, `render_row_values(t, rng, i)` — dipakai konsisten lintas task.

**Placeholder scan:** tidak ada TODO/“handle edge cases” yang tak berkode (skeleton
seed_big punya placeholder `print("TODO")` tapi diganti eksplisit di A3).

**Catatan risiko (sudah disepakati saat grilling):**
- OFFSET O(n²) — dimitigasi batch besar (default 10000); tabel big punya PK → `ORDER
  BY id` pakai index (tanpa filesort).
- Tabel tanpa PK + baris identik 100% → celah kecil di batas batch (diterima).
- `--no-create` pada run pertama (tabel belum ada) → `count_dest` gagal; jangan
  pakai `--no-create` saat fresh (didokumentasikan via default schema-pass on).
