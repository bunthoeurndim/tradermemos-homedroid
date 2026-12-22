"""Unit tests for the wrapper's pure helpers (no network, no payload).
Run: python3 -m pytest tests/  or  python3 tests/test_wrapper.py
Full proxy/static behaviour was smoke-tested against a stub API binary
2026-12-22 (SPA, SPA fallback, asset cache header, /healthz + /api proxy,
POST body/auth passthrough, JWT secret file 0600)."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["TM_SKIP_FETCH"] = "1"
import main  # noqa: E402


def test_proxy_prefixes():
    for p in ("/api/v1/accounts", "/docs", "/openapi.yaml", "/healthz"):
        assert p.startswith(main.PROXY_PREFIXES)
    assert not "/trades".startswith(main.PROXY_PREFIXES)


def test_jwt_secret_generated_once_and_persisted():
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d)
        os.environ.pop("TM_JWT_SECRET", None)
        first = main.jwt_secret(dd)
        assert len(first) >= 32
        assert main.jwt_secret(dd) == first
        assert oct((dd / ".jwt_secret").stat().st_mode)[-3:] == "600"


def test_data_dir_env_override():
    os.environ["TM_DATA_DIR"] = "/tmp/somewhere"
    try:
        assert main.data_dir() == Path("/tmp/somewhere")
    finally:
        del os.environ["TM_DATA_DIR"]


if __name__ == "__main__":
    test_proxy_prefixes()
    test_jwt_secret_generated_once_and_persisted()
    test_data_dir_env_override()
    print("3/3 ok")
