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
