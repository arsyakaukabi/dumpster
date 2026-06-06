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
