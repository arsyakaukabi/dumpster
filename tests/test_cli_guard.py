# tests/test_cli_guard.py
import os, sys, pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dumpster"))
import blind_dump_http as D


def test_validate_workers():
    # workers==1 always fine
    D.validate_workers(1, has_remote=False)
    # workers>1 requires remote transport
    with pytest.raises(SystemExit):
        D.validate_workers(4, has_remote=False)
    # workers>1 with remote ok (returns None, no raise)
    assert D.validate_workers(4, has_remote=True) is None
    # >8 warns but does not raise
    assert D.validate_workers(12, has_remote=True) is None
