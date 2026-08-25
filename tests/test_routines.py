# tests/test_routines.py
"""Dump gagal membuat 4 view dengan `FUNCTION katam_new_fast.P does not exist`.

Dumpster merekonstruksi tabel dan view, tapi tidak pernah FUNCTION/PROCEDURE —
jadi view apa pun yang memanggil stored function selalu gagal di tujuan, berapa
pun worker-nya. Rutin harus dibuat SEBELUM view.

DEFINER juga di-strip: `DEFINER=`root`@`localhost`` tak bisa dibuat kalau user
itu tak ada di server tujuan (dan mysqldump pun melakukan ini).
"""
import os
import pytest
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


# --- strip_definer (murni) -----------------------------------------------

def test_strips_definer_from_function():
    ddl = ("CREATE DEFINER=`root`@`localhost` FUNCTION `P`(n INT) "
           "RETURNS int(11) RETURN n + 1")
    out = D.strip_definer(ddl)
    assert "DEFINER=" not in out
    assert out.startswith("CREATE FUNCTION `P`")


def test_strips_definer_but_keeps_sql_security_clause():
    """'SQL SECURITY DEFINER' kebetulan mengandung kata DEFINER — jangan ikut
    terhapus, itu klausa yang berbeda."""
    ddl = ("CREATE ALGORITHM=UNDEFINED DEFINER=`a`@`b` SQL SECURITY DEFINER "
           "VIEW `v` AS SELECT 1")
    out = D.strip_definer(ddl)
    assert "DEFINER=`a`@`b`" not in out
    assert "SQL SECURITY DEFINER" in out
    assert "VIEW `v`" in out


def test_strips_definer_with_quoted_host():
    ddl = "CREATE DEFINER='usr'@'10.0.0.%' PROCEDURE `p`() BEGIN END"
    out = D.strip_definer(ddl)
    assert "DEFINER" not in out
    assert out.startswith("CREATE PROCEDURE `p`")


def test_leaves_ddl_without_definer_untouched():
    ddl = "CREATE TABLE `t` (`a` int)"
    assert D.strip_definer(ddl) == ddl


# --- discovery -----------------------------------------------------------

class _RoutineClient:
    """Meniru bentuk baris SHOW CREATE FUNCTION/PROCEDURE yang SEBENARNYA.

    Kolomnya diverifikasi langsung ke MariaDB:
      SHOW CREATE FUNCTION  -> ['Function', 'sql_mode', 'Create Function', ...]
      SHOW CREATE PROCEDURE -> ['Procedure', 'sql_mode', 'Create Procedure', ...]

    Kolom `Function` berisi NAMA rutin, bukan DDL-nya. Versi awal fake ini
    menaruh DDL di 'Function' — cocok dengan bug di implementasi, jadi testnya
    hijau sementara dump sungguhan mengeksekusi string 'P' dan kena
    'syntax error near P'."""
    def __init__(self, rows, create=None):
        self.rows = rows
        self.create = create or {}
        self.queries = []

    def query(self, sql):
        self.queries.append(sql)
        if "information_schema.routines" in sql:
            return self.rows
        if sql.startswith("SHOW CREATE"):
            kind = "Function" if "FUNCTION" in sql else "Procedure"
            name = sql.split("`")[-2]
            return [{kind: name,
                     "sql_mode": "STRICT_TRANS_TABLES",
                     f"Create {kind}": self.create[name],
                     "character_set_client": "utf8mb4"}]
        return []


def test_discovers_functions_and_procedures():
    c = _RoutineClient([{"n": "P", "t": "FUNCTION"},
                        {"n": "do_thing", "t": "PROCEDURE"}])
    got = D.discover_routines(c, "katam")
    assert got == [("P", "FUNCTION"), ("do_thing", "PROCEDURE")]
    assert "katam" in c.queries[0]


def test_get_create_routine_returns_ddl_not_the_routine_name():
    """Regresi: kolom 'Function' berisi NAMA ('P'), DDL ada di 'Create
    Function'. Salah ambil -> yang dieksekusi adalah string 'P' -> 1064
    'syntax error near P', dan SEMUA rutin gagal dibuat."""
    c = _RoutineClient(
        [], create={"P": "CREATE DEFINER=`r`@`h` FUNCTION `P`() "
                         "RETURNS int RETURN 1"})
    out = D.get_create_routine(c, "katam", "P", "FUNCTION")
    assert out != "P"
    assert out.startswith("CREATE FUNCTION `P`")
    assert "SHOW CREATE FUNCTION `katam`.`P`" in c.queries[0]


def test_ddl_column_name_variants_are_tolerated():
    """`get_create` sudah lama menangani varian `'Create View '` (spasi di
    belakang), jadi variasi nama kolom memang terjadi di dunia nyata."""
    ddl = "CREATE FUNCTION `P`() RETURNS int RETURN 1"
    for key in ("Create Function", "Create Function ", "create function",
                "CREATE FUNCTION"):
        row = {"Function": "P", "sql_mode": "STRICT_TRANS_TABLES",
               key: ddl, "character_set_client": "utf8mb4"}
        assert D.pick_create_stmt(row, "FUNCTION") == ddl, key


def test_fallback_never_returns_a_non_create_string():
    """Regresi: saat lookup kunci meleset, fallback 'string terpanjang' memilih
    sql_mode (89 char) di atas DDL fungsi pendek (63 char) — lalu dumpster
    mengeksekusi 'STRICT_TRANS_TABLES,...' dan kena 1064. Fallback harus hanya
    mempertimbangkan string yang benar-benar sebuah CREATE."""
    ddl = "CREATE DEFINER=`u`@`%` FUNCTION `P`(x INT) RETURNS int RETURN x"
    row = {"Function": "P",
           "sql_mode": "STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO,"
                       "NO_AUTO_CREATE_USER,NO_ENGINE_SUBSTITUTION",
           "Definisi": ddl}                    # nama kolom tak dikenal
    assert D.pick_create_stmt(row, "FUNCTION") == ddl


def test_missing_ddl_raises_instead_of_executing_garbage():
    """Lebih baik gagal jelas daripada mengirim string sembarang ke server."""
    row = {"Function": "P", "sql_mode": "STRICT_TRANS_TABLES"}
    with pytest.raises(RuntimeError, match="DDL"):
        D.pick_create_stmt(row, "FUNCTION")


def test_get_create_routine_handles_procedure():
    c = _RoutineClient(
        [], create={"p": "CREATE DEFINER=`r`@`h` PROCEDURE `p`() BEGIN END"})
    out = D.get_create_routine(c, "katam", "p", "PROCEDURE")
    assert out != "p"
    assert out.startswith("CREATE PROCEDURE `p`")


# --- view DDL juga dibersihkan dari DEFINER ------------------------------

class _ViewClient:
    def __init__(self, stmt):
        self.stmt = stmt

    def query(self, sql):
        return [{"Create View": self.stmt}]


def test_view_ddl_has_definer_stripped():
    """View ber-DEFINER user yang tak ada di server tujuan akan ditolak."""
    c = _ViewClient("CREATE ALGORITHM=UNDEFINED DEFINER=`root`@`localhost` "
                    "SQL SECURITY DEFINER VIEW `katam`.`v` AS SELECT 1")
    out = D.get_create(c, "katam", "v", True)
    assert "DEFINER=`root`@`localhost`" not in out
    assert "`katam`." not in out          # qualifier tetap di-strip
