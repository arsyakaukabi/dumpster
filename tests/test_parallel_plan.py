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
