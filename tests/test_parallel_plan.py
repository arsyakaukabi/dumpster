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
