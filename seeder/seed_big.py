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
        ddl = S.emit_create_table(t, rng).rstrip()
        if ddl.endswith(";"):
            ddl = ddl[:-1]
        cur.execute(ddl)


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
    conn = connect()
    try:
        cur = conn.cursor()
        create_schema(cur, args.db, tables, rng)
        conn.commit()
        print(f"schema dibuat: {n_tables} tabel di `{args.db}`")
        big_set = {b.name for b in big}
        for t in tables:
            if t.name in big_set:
                continue
            insert_rows(cur, t, rng, count=t.n_rows, start_i=1,
                        rows_per_stmt=args.rows_per_stmt)
        conn.commit()
        print(f"tabel kecil terisi ({len(tables) - len(big)} tabel)")
        # bulk big tables diisi Task A5
    finally:
        conn.close()


if __name__ == "__main__":
    main()
