import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import parallel as P

NUMERIC = {"int", "bigint", "smallint", "tinyint", "mediumint"}


def test_choose_lane():
    # single numeric PK -> pk_range
    assert P.choose_lane(["id"], {"id": "bigint"}) == "pk_range"
    assert P.choose_lane(["id"], {"id": "int"}) == "pk_range"
    # single non-numeric PK -> keyset
    assert P.choose_lane(["uuid"], {"uuid": "char"}) == "keyset"
    # composite PK -> keyset
    assert P.choose_lane(["a", "b"], {"a": "int", "b": "int"}) == "keyset"
    # no PK -> offset
    assert P.choose_lane([], {"x": "int"}) == "offset"
    assert P.choose_lane(None, {"x": "int"}) == "offset"


def test_pk_windows():
    # [10, 35) with batch 10 -> [10,20),[20,30),[30,35)
    assert P.pk_windows(10, 34, 10) == [(10, 20), (20, 30), (30, 35)]
    # exact multiple: [0, 20) batch 10 -> [0,10),[10,20)
    assert P.pk_windows(0, 19, 10) == [(0, 10), (10, 20)]
    # single value
    assert P.pk_windows(5, 5, 10) == [(5, 6)]
    # min == max+? guard: empty/None bounds -> []
    assert P.pk_windows(None, None, 10) == []
    # hi is exclusive and always covers max
    wins = P.pk_windows(0, 99, 25)
    assert wins[0] == (0, 25) and wins[-1] == (75, 100)


def _meta(table, pk_cols, col_types, rows, lane=None, mn=None, mx=None):
    return {
        "db": "d", "table": table, "pk_cols": pk_cols, "col_types": col_types,
        "columns": [(c, col_types[c]) for c in col_types],
        "rows": rows, "min_pk": mn, "max_pk": mx,
    }


def test_build_plan_lanes_and_order():
    metas = [
        _meta("small_off", [], {"x": "int"}, 50),                     # offset
        _meta("comp", ["a", "b"], {"a": "int", "b": "int"}, 9000),    # key_span
        _meta("big", ["id"], {"id": "bigint"}, 100000, mn=1, mx=100000),  # pk_range
    ]
    tasks = P.build_plan(metas, batch=25000)
    # pk_range table -> 4 window tasks; others -> 1 task each => 6 total
    assert len(tasks) == 6
    lanes = {(t.table, t.lane) for t in tasks}
    assert ("small_off", "offset") in lanes
    assert ("comp", "key_span") in lanes   # PK komposit: keyset tak aman
    assert ("big", "pk_range") in lanes
    # LPT: first task is the largest est_rows
    assert tasks[0].est_rows == max(t.est_rows for t in tasks)
    # pk_range windows carry lo/hi; whole-table tasks don't
    big = [t for t in tasks if t.lane == "pk_range"]
    assert {(t.lo, t.hi) for t in big} == {(1, 25001), (25001, 50001),
                                           (50001, 75001), (75001, 100001)}
    assert big[0].pk_col == "id"


def test_remaining_windows():
    wins = [(0, 10), (10, 20), (20, 30)]
    done = {(10, 20)}
    assert P.remaining_windows(wins, done) == [(0, 10), (20, 30)]
    assert P.remaining_windows(wins, set()) == wins
    assert P.remaining_windows(wins, {(0, 10), (10, 20), (20, 30)}) == []


def test_is_bookkeeping_table():
    import blind_dump_http as D
    assert D.is_bookkeeping("_dumpster_done") is True
    assert D.is_bookkeeping("_dumpster_anything") is True
    assert D.is_bookkeeping("users") is False
    assert D.is_bookkeeping("dumpster_x") is False  # must start with _dumpster


def test_range_key_and_parse():
    assert P.range_key(5, 15) == (5, 15)
    assert P.parse_done_rows([(0, 10), ("10", "20")]) == {(0, 10), (10, 20)}
