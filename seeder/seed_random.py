#!/usr/bin/env python3
"""
Random schema + seed generator untuk MariaDB/MySQL.

Membuat skema acak: jumlah tabel acak, tiap tabel punya kolom bertipe
acak, lengkap dengan PRIMARY KEY, UNIQUE, CHECK, FOREIGN KEY, DEFAULT,
NOT NULL, plus index sekunder & komposit. Lalu di-seed dengan data acak.

Output: file .sql (DDL + INSERT). Tidak butuh dependency eksternal —
cukup stdlib. Jalankan hasilnya lewat client mysql/mariadb.

Contoh:
    python3 seed_random.py --out seed.sql
    python3 seed_random.py --out seed.sql --seed 42 --db mydemo
"""

import argparse
import random
import string
import datetime

# ---------------------------------------------------------------------------
# Pool kata untuk bikin nama tabel/kolom yang "kelihatan" masuk akal
# ---------------------------------------------------------------------------
ENTITY_NOUNS = [
    "customer", "product", "order", "invoice", "supplier", "category",
    "employee", "warehouse", "shipment", "payment", "review", "ticket",
    "project", "task", "vendor", "subscription", "transaction", "asset",
    "department", "campaign",
]

ADJ_COLS = [
    "name", "title", "label", "description", "note", "code", "status",
    "amount", "quantity", "price", "rating", "score", "level", "balance",
    "weight", "height", "duration", "color", "city", "country",
]

ENUM_SETS = [
    ("status", ["active", "inactive", "pending", "archived"]),
    ("priority", ["low", "medium", "high", "urgent"]),
    ("kind", ["alpha", "beta", "gamma", "delta"]),
    ("grade", ["A", "B", "C", "D", "F"]),
]

WORDS = [
    "lorem", "ipsum", "dolor", "sit", "amet", "nusantara", "garuda",
    "merdeka", "samudra", "cakra", "wijaya", "tirta", "bumi", "angkasa",
    "surya", "permata", "kencana", "mega", "jaya", "sentosa",
]

ON_DELETE_OPTS = ["CASCADE", "SET NULL", "RESTRICT", "NO ACTION"]


# ---------------------------------------------------------------------------
# Random value generators
# ---------------------------------------------------------------------------
def rand_word(rng):
    return rng.choice(WORDS)


def rand_name(rng, n=2):
    return " ".join(rng.choice(WORDS) for _ in range(n)).title()


def rand_code(rng, prefix, seq):
    # dijamin unik via seq
    tag = "".join(rng.choices(string.ascii_uppercase, k=3))
    return f"{prefix[:3].upper()}-{tag}-{seq:06d}"


def rand_email(rng, seq):
    return f"{rand_word(rng)}{seq}@{rand_word(rng)}.com"


def rand_date(rng):
    start = datetime.date(2018, 1, 1)
    delta = rng.randint(0, 365 * 7)
    return (start + datetime.timedelta(days=delta)).isoformat()


def rand_datetime(rng):
    start = datetime.datetime(2018, 1, 1)
    delta = rng.randint(0, 60 * 60 * 24 * 365 * 7)
    return (start + datetime.timedelta(seconds=delta)).strftime("%Y-%m-%d %H:%M:%S")


def sql_str(s):
    s = s.replace("\\", "\\\\").replace("'", "\\'")
    return "'" + s + "'"


# ---------------------------------------------------------------------------
# Column model
# ---------------------------------------------------------------------------
class Column:
    def __init__(self, name, ddl_type, *, nullable=True, default=None,
                 gen=None, check=None, unique=False):
        self.name = name
        self.ddl_type = ddl_type
        self.nullable = nullable
        self.default = default
        self.gen = gen          # fungsi(rng, rowidx) -> literal SQL
        self.check = check      # ekspresi CHECK (string) atau None
        self.unique = unique

    def ddl(self):
        parts = [f"`{self.name}`", self.ddl_type]
        if not self.nullable:
            parts.append("NOT NULL")
        if self.default is not None:
            parts.append(f"DEFAULT {self.default}")
        return " ".join(parts)


def build_columns(rng, table_name):
    """Bangun daftar kolom acak untuk satu tabel (selain id & FK)."""
    cols = []

    # selalu ada kolom 'code' UNIQUE
    cols.append(Column(
        "code", "VARCHAR(32)", nullable=False, unique=True,
        gen=lambda rng, i, t=table_name: sql_str(rand_code(rng, t, i)),
    ))

    # nama / judul
    cols.append(Column(
        rng.choice(["name", "title", "label"]), "VARCHAR(120)", nullable=False,
        gen=lambda rng, i: sql_str(rand_name(rng, rng.randint(1, 3))),
    ))

    n_extra = rng.randint(2, 5)
    used = set()
    for _ in range(n_extra):
        kind = rng.choice(["int", "decimal", "enum", "date", "datetime",
                            "bool", "text", "email"])
        if kind == "int":
            name = uniq(rng.choice(["quantity", "level", "score", "count"]), used)
            lo, hi = 0, rng.choice([100, 1000, 9999])
            cols.append(Column(
                name, "INT", nullable=rng.random() < 0.3, default="0",
                check=f"`{name}` >= 0",
                gen=lambda rng, i, lo=lo, hi=hi: str(rng.randint(lo, hi)),
            ))
        elif kind == "decimal":
            name = uniq(rng.choice(["price", "amount", "balance", "rating"]), used)
            cols.append(Column(
                name, "DECIMAL(12,2)", nullable=rng.random() < 0.3,
                check=f"`{name}` >= 0",
                gen=lambda rng, i: f"{rng.uniform(0, 5000):.2f}",
            ))
        elif kind == "enum":
            ename, vals = rng.choice(ENUM_SETS)
            name = uniq(ename, used)
            enum_def = "ENUM(" + ", ".join(sql_str(v) for v in vals) + ")"
            default = sql_str(vals[0])
            cols.append(Column(
                name, enum_def, nullable=False, default=default,
                gen=lambda rng, i, vals=vals: sql_str(rng.choice(vals)),
            ))
        elif kind == "date":
            name = uniq(rng.choice(["due_date", "start_date", "issued_on"]), used)
            cols.append(Column(
                name, "DATE", nullable=rng.random() < 0.4,
                gen=lambda rng, i: sql_str(rand_date(rng)),
            ))
        elif kind == "datetime":
            name = uniq(rng.choice(["processed_at", "logged_at", "seen_at"]), used)
            cols.append(Column(
                name, "DATETIME", nullable=rng.random() < 0.4,
                gen=lambda rng, i: sql_str(rand_datetime(rng)),
            ))
        elif kind == "bool":
            name = uniq(rng.choice(["is_active", "is_verified", "archived"]), used)
            cols.append(Column(
                name, "TINYINT(1)", nullable=False, default="0",
                gen=lambda rng, i: str(rng.randint(0, 1)),
            ))
        elif kind == "text":
            name = uniq(rng.choice(["description", "note", "remark"]), used)
            cols.append(Column(
                name, "TEXT", nullable=True,
                gen=lambda rng, i: sql_str(" ".join(
                    rng.choice(WORDS) for _ in range(rng.randint(4, 12)))),
            ))
        elif kind == "email":
            name = uniq("email", used)
            cols.append(Column(
                name, "VARCHAR(160)", nullable=rng.random() < 0.2,
                gen=lambda rng, i: sql_str(rand_email(rng, i)),
            ))

    return cols


def uniq(base, used):
    name = base
    k = 2
    while name in used:
        name = f"{base}_{k}"
        k += 1
    used.add(name)
    return name


# ---------------------------------------------------------------------------
# Table model
# ---------------------------------------------------------------------------
class Table:
    def __init__(self, name):
        self.name = name
        self.columns = []          # list[Column] (non-id, non-fk)
        self.fks = []              # list of dict: col, ref_table, on_delete, nullable
        self.n_rows = 0

    def all_value_columns(self):
        return self.columns + [
            Column(fk["col"], "BIGINT UNSIGNED", nullable=fk["nullable"])
            for fk in self.fks
        ]


def pick_table_names(rng, n):
    pool = ENTITY_NOUNS[:]
    rng.shuffle(pool)
    names = []
    i = 0
    while len(names) < n:
        if i < len(pool):
            names.append(pool[i])
        else:
            names.append(f"{rng.choice(ENTITY_NOUNS)}_{len(names)}")
        i += 1
    return names


def build_schema(rng, n_tables):
    names = pick_table_names(rng, n_tables)
    tables = []
    for idx, name in enumerate(names):
        t = Table(name)
        t.columns = build_columns(rng, name)
        t.n_rows = rng.randint(25, 150)

        # FK ke tabel sebelumnya (kalau ada), peluang 70% untuk non-tabel-pertama
        if idx > 0 and rng.random() < 0.7:
            n_fk = 1 if rng.random() < 0.75 else 2
            parents = rng.sample(tables, min(n_fk, len(tables)))
            for p in parents:
                on_del = rng.choice(ON_DELETE_OPTS)
                nullable = on_del == "SET NULL" or rng.random() < 0.3
                col = uniq(f"{p.name}_id", {c.name for c in t.columns}
                           | {f["col"] for f in t.fks})
                t.fks.append({
                    "col": col,
                    "ref_table": p.name,
                    "ref_rows": p.n_rows,
                    "on_delete": on_del,
                    "nullable": nullable,
                })
        tables.append(t)
    return tables


# ---------------------------------------------------------------------------
# DDL emitter
# ---------------------------------------------------------------------------
def emit_create_table(t, rng):
    lines = []
    lines.append(f"CREATE TABLE `{t.name}` (")
    body = []
    body.append("  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT")

    for c in t.columns:
        body.append("  " + c.ddl())

    for fk in t.fks:
        nn = "" if fk["nullable"] else " NOT NULL"
        body.append(f"  `{fk['col']}` BIGINT UNSIGNED{nn}")

    # created_at standar
    body.append("  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP")

    # PRIMARY KEY
    body.append("  PRIMARY KEY (`id`)")

    # UNIQUE
    for c in t.columns:
        if c.unique:
            body.append(f"  UNIQUE KEY `uq_{t.name}_{c.name}` (`{c.name}`)")

    # INDEX untuk tiap kolom FK
    for fk in t.fks:
        body.append(f"  KEY `idx_{t.name}_{fk['col']}` (`{fk['col']}`)")

    # index sekunder pada satu kolom non-unik (kalau ada kandidat)
    idx_cands = [c.name for c in t.columns if not c.unique
                 and not c.ddl_type.startswith("TEXT")]
    if idx_cands:
        pick = rng.choice(idx_cands)
        body.append(f"  KEY `idx_{t.name}_{pick}` (`{pick}`)")

    # index komposit kadang-kadang
    if len(idx_cands) >= 2 and rng.random() < 0.5:
        a, b = rng.sample(idx_cands, 2)
        body.append(f"  KEY `idx_{t.name}_{a}_{b}` (`{a}`, `{b}`)")

    # CHECK constraints
    for c in t.columns:
        if c.check:
            body.append(f"  CONSTRAINT `chk_{t.name}_{c.name}` CHECK ({c.check})")

    # FOREIGN KEY constraints
    for fk in t.fks:
        body.append(
            f"  CONSTRAINT `fk_{t.name}_{fk['col']}` "
            f"FOREIGN KEY (`{fk['col']}`) "
            f"REFERENCES `{fk['ref_table']}` (`id`) "
            f"ON DELETE {fk['on_delete']} ON UPDATE CASCADE"
        )

    lines.append(",\n".join(body))
    lines.append(") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;")
    return "\n".join(lines)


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


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Random schema + seed generator")
    ap.add_argument("--out", default="seed.sql", help="file output SQL")
    ap.add_argument("--db", default="seed_random_db", help="nama database")
    ap.add_argument("--seed", type=int, default=None,
                    help="random seed (untuk reproducible); default: acak")
    ap.add_argument("--min-tables", type=int, default=5)
    ap.add_argument("--max-tables", type=int, default=10)
    args = ap.parse_args()

    # seed acak kalau tidak diberikan
    seed = args.seed
    if seed is None:
        seed = random.SystemRandom().randint(1, 2**31 - 1)
    rng = random.Random(seed)

    n_tables = rng.randint(args.min_tables, args.max_tables)
    tables = build_schema(rng, n_tables)

    total_rows = sum(t.n_rows for t in tables)
    total_fks = sum(len(t.fks) for t in tables)

    with open(args.out, "w", encoding="utf-8") as f:
        f.write(f"-- Random schema + seed (generator)\n")
        f.write(f"-- seed={seed}  tables={n_tables}  "
                f"rows={total_rows}  fks={total_fks}\n")
        f.write(f"-- Generated: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n\n")
        f.write("SET NAMES utf8mb4;\n")
        f.write("SET FOREIGN_KEY_CHECKS=0;\n")
        f.write(f"DROP DATABASE IF EXISTS `{args.db}`;\n")
        f.write(f"CREATE DATABASE `{args.db}` DEFAULT CHARACTER SET utf8mb4;\n")
        f.write(f"USE `{args.db}`;\n\n")

        for t in tables:
            f.write(f"-- ---- table: {t.name} "
                    f"({t.n_rows} rows, {len(t.fks)} fk) ----\n")
            f.write(emit_create_table(t, rng) + "\n\n")

        for t in tables:
            f.write(f"-- seed: {t.name}\n")
            f.write(emit_inserts(t, rng) + "\n\n")

        f.write("SET FOREIGN_KEY_CHECKS=1;\n")

    # ringkasan ke stdout
    print(f"seed       = {seed}")
    print(f"database   = {args.db}")
    print(f"tables     = {n_tables}")
    print(f"total rows = {total_rows}")
    print(f"total fks  = {total_fks}")
    print(f"output     = {args.out}")
    print()
    print("Daftar tabel:")
    for t in tables:
        fkinfo = ", ".join(f"{fk['col']}->{fk['ref_table']}" for fk in t.fks) or "-"
        print(f"  {t.name:<16} rows={t.n_rows:<4} cols={len(t.columns)+len(t.fks)+2:<3} fk: {fkinfo}")


if __name__ == "__main__":
    main()
