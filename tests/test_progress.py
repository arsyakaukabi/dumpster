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
    assert P.fmt_eta(float("inf")) == "?"

def test_render_bar():
    bar = P.render_bar(76, 100, 10)
    assert bar.startswith("|#######"), bar
    assert "76.0%" in bar
    assert P.render_bar(0, 0, 10).endswith("0.0%")
    assert P.render_bar(76, 100, 10) == "|#######   | 76.0%", P.render_bar(76, 100, 10)

if __name__ == "__main__":
    test_human_count(); test_fmt_eta(); test_render_bar()
    print("OK")
