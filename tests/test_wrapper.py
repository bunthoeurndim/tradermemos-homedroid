"""Unit tests for the wrapper's pure helpers (no network, no payload).
Run: python3 -m pytest tests/  or  python3 tests/test_wrapper.py
Full proxy/static behaviour was smoke-tested against a stub API binary
2026-12-22 (SPA, SPA fallback, asset cache header, /healthz + /api proxy,
POST body/auth passthrough, JWT secret file 0600)."""
import hashlib
import io
import os
import sys
import tarfile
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


def _make_tar(path, files):
    with tarfile.open(path, "w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))


def test_extract_real_0170_layout():
    """Regression 2026-12-22: api /server at root, SPA under
    usr/share/nginx/html/ must land in payload/web/, not payload/."""
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d)
        api_tar, web_tar = dd / "api.tar", dd / "web.tar"
        _make_tar(api_tar, {"server": b"ELF-server", "tradermemos": b"ELF-cli",
                            "etc/passwd": b"nope"})
        _make_tar(web_tar, {"usr/share/nginx/html/index.html": b"<html>spa",
                            "usr/share/nginx/html/assets/app.js": b"js",
                            "etc/nginx/nginx.conf": b"nope"})
        layers = {main.API_REPO: ("tok", [{"digest": "sha256:api", "size": 1}]),
                  main.WEB_REPO: ("tok", [{"digest": "sha256:web", "size": 1}])}
        blobs = {"sha256:api": api_tar, "sha256:web": web_tar}
        orig_layers, orig_dl = main._arm64_layers, main._download_layer
        main._arm64_layers = lambda repo, tag: layers[repo]
        main._download_layer = lambda repo, tok, layer, cache: blobs[layer["digest"]]
        os.environ.pop("TM_SKIP_FETCH", None)
        try:
            payload = main.ensure_payload(dd, "9.9.9-test")
        finally:
            main._arm64_layers, main._download_layer = orig_layers, orig_dl
            os.environ["TM_SKIP_FETCH"] = "1"
        assert (payload / "server").read_bytes() == b"ELF-server"
        assert (payload / "web" / "index.html").read_bytes() == b"<html>spa"
        assert (payload / "web" / "assets" / "app.js").exists()
        assert not (payload / "index.html").exists()
        assert (payload / ".version").read_text() == "9.9.9-test"


def test_select_layers_pinned_skips_base_os():
    known = next(iter(main.KNOWN_PAYLOAD_LAYERS[main.WEB_REPO]))
    layers = [{"digest": "sha256:base"}, {"digest": known}]
    assert main._select_layers(main.WEB_REPO, main.PINNED_TAG, layers) == [layers[1]]
    assert main._select_layers(main.WEB_REPO, "other", layers) == layers


class _FakeResp:
    def __init__(self, data, status=200):
        self._buf, self.status = io.BytesIO(data), status
    def read(self, n=-1):
        return self._buf.read(n)
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def test_download_layer_cache_and_resume():
    data = b"x" * 1000 + b"payload"
    layer = {"digest": "sha256:" + hashlib.sha256(data).hexdigest(),
             "size": len(data)}
    calls = []
    orig_get = main._get
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d)
        # partial .part present -> Range resume honoured (206)
        part = cache / (layer["digest"].split(":")[1] + ".part")
        part.write_bytes(data[:400])
        def fake_get(url, headers=None, timeout=120):
            calls.append(headers)
            assert headers.get("Range") == "bytes=400-"
            return _FakeResp(data[400:], status=206)
        main._get = fake_get
        try:
            dest = main._download_layer("repo", "tok", layer, cache)
            assert dest.read_bytes() == data
            # second call: verified cache hit, no network
            main._get = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network"))
            assert main._download_layer("repo", "tok", layer, cache) == dest
        finally:
            main._get = orig_get
    assert len(calls) == 1


def test_failure_backoff_sleeps_before_raise():
    sleeps = []
    orig_ensure, orig_sleep = main.ensure_payload, main.time.sleep
    main.ensure_payload = lambda dd, tag: (_ for _ in ()).throw(RuntimeError("boom"))
    main.time.sleep = sleeps.append
    os.environ["TM_FAIL_BACKOFF_S"] = "7"
    try:
        try:
            main.ensure_payload_or_backoff(Path("/tmp"), "x")
            raise AssertionError("should have raised")
        except RuntimeError:
            pass
    finally:
        main.ensure_payload, main.time.sleep = orig_ensure, orig_sleep
        del os.environ["TM_FAIL_BACKOFF_S"]
    assert sleeps == [7.0]


if __name__ == "__main__":
    test_proxy_prefixes()
    test_jwt_secret_generated_once_and_persisted()
    test_data_dir_env_override()
    test_extract_real_0170_layout()
    test_select_layers_pinned_skips_base_os()
    test_download_layer_cache_and_resume()
    test_failure_backoff_sleeps_before_raise()
    print("7/7 ok")
