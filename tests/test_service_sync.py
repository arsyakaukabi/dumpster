import os, sys, inspect
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))


def _load_app():
    import importlib
    import app as A
    importlib.reload(A)
    return A


def test_routes_are_not_coroutines():
    """async def + blocking pymysql serializes on the event loop. Routes MUST
    be plain functions so FastAPI runs them in its threadpool (real concurrency)."""
    A = _load_app()
    for name in ("tarik", "inspect", "health"):
        fn = getattr(A, name)
        assert not inspect.iscoroutinefunction(fn), f"{name} must be sync def"
