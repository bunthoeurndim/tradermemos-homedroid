#!/usr/bin/env python3
"""TraderMemos single-deployment wrapper for Homedroid (no Docker).

Why this exists: TraderMemos ships as two Docker containers (Go API on
:8080 + nginx serving the React SPA and proxying /api). Homedroid has no
Docker daemon and each deployment gets one public port. This wrapper:

1. Downloads the pinned official multi-arch Docker Hub images
   (sinhong2011/tradermemos-api + -web), picks the linux/arm64 variant,
   verifies layer digests, and extracts ONLY the API binary (/server)
   and the built SPA (/usr/share/nginx/html) into the data dir.
   For the pinned tag only the 3 layers that actually contain those
   files are downloaded (~16 MB, verified 2026-12-22; base-OS/nginx
   layers skipped); other tags download all layers. Layers are cached
   in the data dir (resumable) until extraction succeeds, so a crash
   loop never re-hammers Docker Hub. Skipped while tag unchanged.
2. Runs the API binary on a private localhost port with SQLite +
   attachments + backups under the data dir (phone Home, persistent).
3. Serves the SPA and reverse-proxies /api/, /docs, /openapi.yaml,
   /healthz on the public $PORT — same-origin, exactly like the
   upstream nginx config, so no CORS and the login Server field
   stays blank.

Stdlib only. Env: PORT (public, default 3003), TM_API_PORT (default
18080), TM_IMAGE_TAG (default pinned below), TM_DATA_DIR,
TM_JWT_SECRET (else generated once into <data>/.jwt_secret),
TM_SKIP_FETCH=1 (tests / pre-seeded payload).
"""
import hashlib
import json
import mimetypes
import os
import platform
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

PINNED_TAG = "0.17.0"
API_REPO = "sinhong2011/tradermemos-api"
WEB_REPO = "sinhong2011/tradermemos-web"
# Layers of pinned 0.17.0 that contain payload files (both arches,
# verified against Docker Hub 2026-12-22): api /server + /tradermemos,
# web SPA under usr/share/nginx/html. All other layers are base OS /
# nginx and are skipped for the pinned tag only.
KNOWN_PAYLOAD_LAYERS = {
    API_REPO: {
        "sha256:e952a582e0144f6614bf99a2b9eb1d9693b90d04affdcc1199edc45b16d93ff4",  # arm64 /server
        "sha256:9bb508aa353f3b816b3d1cca5d65108755db3b83250b650fbceb2b4934e70937",  # arm64 /tradermemos
        "sha256:5f1b8c575b8efb07d4395925fbaccd569c94b87361e4e0aa2cdcfe57ccf680ad",  # amd64 /server
        "sha256:7dbc9cf81cd33c06a15dc6f7811a6dac7e46ec93b041a8035a538ac8318c339d",  # amd64 /tradermemos
    },
    WEB_REPO: {
        "sha256:e9a360acb755927b896b5ad4265ab8c424e443c0a6247190e71510ae12249416",  # arm64 SPA
        "sha256:1a0dd49053d92391da2e0794dd46a26a533b5177ebea74d7c8acb49042886401",  # amd64 SPA
    },
}
PROXY_PREFIXES = ("/api/", "/docs", "/openapi.yaml", "/healthz")
HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "te",
               "trailer", "upgrade", "proxy-authorization", "proxy-authenticate"}


def log(*a):
    print("[tradermemos]", *a, flush=True)


def data_dir() -> Path:
    env = os.environ.get("TM_DATA_DIR")
    if env:
        return Path(env)
    if Path("/mnt/homedroid").is_dir():
        return Path("/mnt/homedroid/.tradermemos")
    return Path(__file__).resolve().parent / "data"


# ---------- payload fetch (Docker Hub registry API, arm64 layers) ----------

def _get(url, headers=None, timeout=120):
    req = urllib.request.Request(url, headers=headers or {})
    return urllib.request.urlopen(req, timeout=timeout)


def _arm64_layers(repo, tag):
    tok = json.load(_get(
        f"https://auth.docker.io/token?service=registry.docker.io"
        f"&scope=repository:{repo}:pull"))["token"]
    headers = {"Authorization": f"Bearer {tok}",
               "Accept": "application/vnd.oci.image.index.v1+json,"
                         "application/vnd.docker.distribution.manifest.list.v2+json,"
                         "application/vnd.docker.distribution.manifest.v2+json"}
    index = json.load(_get(f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}", headers))
    arch = {"aarch64": "arm64", "arm64": "arm64",
            "x86_64": "amd64", "amd64": "amd64"}.get(platform.machine(), "arm64")
    digest = None
    for m in index.get("manifests", []):
        p = m.get("platform", {})
        if p.get("architecture") == arch and p.get("os") == "linux":
            digest = m["digest"]
            break
    if digest is None:  # single-arch manifest fallback
        return tok, index.get("layers", [])
    manifest = json.load(_get(f"https://registry-1.docker.io/v2/{repo}/manifests/{digest}", headers))
    return tok, manifest.get("layers", [])


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _download_layer(repo, tok, layer, cache: Path) -> Path:
    """Download a layer into the cache dir, resumable and reusable.

    A verified cached layer is reused with no network. A partial
    download (.part) resumes via Range when the CDN honours it and
    restarts cleanly when it does not. Digest always verified.
    """
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / (layer["digest"].split(":", 1)[1] + ".tar")
    if dest.exists():
        if _sha256_file(dest) == layer["digest"]:
            log(f"layer cache hit {layer['digest'][:19]}")
            return dest
        dest.unlink()
    part = dest.with_suffix(".part")
    offset = part.stat().st_size if part.exists() else 0
    if offset >= layer.get("size", 0) and offset:
        if _sha256_file(part) == layer["digest"]:
            part.rename(dest)
            return dest
        part.unlink()
        offset = 0
    url = f"https://registry-1.docker.io/v2/{repo}/blobs/{layer['digest']}"
    headers = {"Authorization": f"Bearer {tok}"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    with _get(url, headers, timeout=300) as r:
        append = bool(offset) and getattr(r, "status", 200) == 206
        h = hashlib.sha256()
        if append:
            with open(part, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    h.update(chunk)
            log(f"resuming layer {layer['digest'][:19]} at {offset} bytes")
        with open(part, "ab" if append else "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
    if "sha256:" + h.hexdigest() != layer["digest"]:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"layer digest mismatch for {repo} {layer['digest']}")
    part.rename(dest)
    return dest


def _api_wanted(name: str):
    """Real 0.17.0 layout: /server and /tradermemos at image root."""
    base = name.rsplit("/", 1)[-1]
    if base in ("server", "tradermemos") and name.count("/") <= 2:
        return base
    return None


WEB_ROOTS = ("usr/share/nginx/html/", "var/www/html/", "app/dist/",
             "app/build/", "dist/", "build/")


def _web_wanted(name: str):
    """Real 0.17.0 layout: usr/share/nginx/html/{index.html,assets/...}.

    Destination MUST keep the web/ prefix: extraction root is the
    payload dir, the SPA lives in payload/web (the 2026-12-22 bug was
    stripping the image prefix without re-adding web/, so index.html
    landed in payload/ and the completeness check always failed).
    """
    for root in WEB_ROOTS:
        if name.startswith(root) and len(name) > len(root):
            return "web/" + name[len(root):]
    return None


def _extract_selected(tar_path: Path, wanted, out: Path) -> int:
    """wanted: fn(member_name) -> relative dest path or None."""
    count = 0
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf:
            name = member.name.lstrip("./")
            if "/.wh." in "/" + name:  # OCI whiteout marker
                continue
            rel = wanted(name)
            if rel is None or not (member.isfile() or member.islnk()):
                continue
            if rel.startswith("/") or ".." in Path(rel).parts:
                continue
            target = out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with open(target, "wb") as f:
                shutil.copyfileobj(src, f)
            count += 1
    return count


def _select_layers(repo, tag, layers):
    """Pinned tag: only layers known to contain payload files."""
    if tag == PINNED_TAG:
        known = [l for l in layers if l["digest"] in KNOWN_PAYLOAD_LAYERS.get(repo, set())]
        if known:
            if len(known) < len(layers):
                log(f"{repo}: downloading {len(known)}/{len(layers)} layers (rest are base OS)")
            return known
    return layers


def ensure_payload(dd: Path, tag: str) -> Path:
    payload = dd / "payload"
    marker = payload / ".version"
    if (marker.exists() and marker.read_text().strip() == tag
            and (payload / "server").exists()
            and (payload / "web" / "index.html").exists()):
        log(f"payload {tag} already present")
        return payload
    if os.environ.get("TM_SKIP_FETCH") == "1":
        raise RuntimeError("TM_SKIP_FETCH=1 but payload missing/incomplete")
    log(f"fetching TraderMemos {tag} payload from Docker Hub ...")
    tmp = dd / "payload.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "web").mkdir(parents=True)
    cache = dd / ".layer-cache"
    for repo, wanted in ((API_REPO, _api_wanted), (WEB_REPO, _web_wanted)):
        tok, layers = _arm64_layers(repo, tag)
        for layer in _select_layers(repo, tag, layers):
            blob = _download_layer(repo, tok, layer, cache)
            n = _extract_selected(blob, wanted, tmp)
            log(f"{repo} layer {layer['digest'][:19]}: extracted {n} files")
    if not (tmp / "server").exists() or not (tmp / "web" / "index.html").exists():
        found = sorted(p.name for p in tmp.iterdir())
        raise RuntimeError(
            "payload extraction incomplete (server or web/index.html "
            f"missing); extracted top-level: {found}; layer cache kept "
            f"in {cache} for retry")
    os.chmod(tmp / "server", 0o755)
    if (tmp / "tradermemos").exists():
        os.chmod(tmp / "tradermemos", 0o755)
    (tmp / ".version").write_text(tag)
    shutil.rmtree(payload, ignore_errors=True)
    tmp.rename(payload)
    shutil.rmtree(cache, ignore_errors=True)  # success: reclaim ~16 MB
    log(f"payload {tag} ready")
    return payload


def ensure_payload_or_backoff(dd: Path, tag: str) -> Path:
    """On failure sleep before exiting so a Homedroid restart loop is
    gentle (default 60s) instead of hammering Docker Hub."""
    try:
        return ensure_payload(dd, tag)
    except Exception as e:
        wait = float(os.environ.get("TM_FAIL_BACKOFF_S", "60"))
        log(f"payload fetch failed: {e}; sleeping {wait:g}s before exit")
        if wait > 0:
            time.sleep(wait)
        raise


# ---------- API child process ----------

def jwt_secret(dd: Path) -> str:
    env = os.environ.get("TM_JWT_SECRET")
    if env:
        return env
    f = dd / ".jwt_secret"
    if f.exists() and len(f.read_text().strip()) >= 32:
        return f.read_text().strip()
    value = secrets.token_hex(32)
    f.write_text(value)
    os.chmod(f, 0o600)
    log("generated JWT secret into data dir (value not logged)")
    return value


class ApiProcess:
    def __init__(self, payload: Path, dd: Path, api_port: int):
        self.payload, self.dd, self.api_port = payload, dd, api_port
        self.proc = None
        self.stop_flag = threading.Event()

    def env(self):
        env = dict(os.environ)
        env.update({
            "TM_HTTP_PORT": str(self.api_port),
            "TM_DATABASE_URL": f"sqlite://{self.dd}/tradermemos.db",
            "TM_ATTACH_DIR": str(self.dd / "attachments"),
            "TM_BACKUP_DIR": str(self.dd / "backups"),
            "TM_JWT_SECRET": jwt_secret(self.dd),
            "TM_ALLOW_REGISTRATION": os.environ.get("TM_ALLOW_REGISTRATION", "false"),
            "TM_ALLOW_INSECURE_JWT": "false",
            "TM_MARKET_DATA_ENABLED": os.environ.get("TM_MARKET_DATA_ENABLED", "false"),
            "TM_ECON_CALENDAR_ENABLED": os.environ.get("TM_ECON_CALENDAR_ENABLED", "false"),
            "TM_SHARE_LINKS_ENABLED": "false",
            "TM_MCP_ENABLED": os.environ.get("TM_MCP_ENABLED", "false"),
            "TM_OCR_ENABLED": "false",
            "TZ": os.environ.get("TZ", "Asia/Phnom_Penh"),
        })
        env.pop("PORT", None)  # PORT is the public proxy port, not the API's
        return env

    def run_forever(self):
        backoff = 2
        while not self.stop_flag.is_set():
            log(f"starting API on 127.0.0.1:{self.api_port}")
            self.proc = subprocess.Popen(
                [str(self.payload / "server")], env=self.env(),
                cwd=str(self.dd))
            rc = self.proc.wait()
            if self.stop_flag.is_set():
                break
            log(f"API exited rc={rc}; restarting in {backoff}s")
            self.stop_flag.wait(backoff)
            backoff = min(backoff * 2, 60)

    def stop(self):
        self.stop_flag.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# ---------- public HTTP: SPA static + /api proxy ----------

def make_handler(web_root: Path, api_port: int):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _proxy(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP_HEADERS and k.lower() != "host"}
            headers["X-Forwarded-For"] = self.client_address[0]
            headers["X-Forwarded-Proto"] = self.headers.get("X-Forwarded-Proto", "https")
            req = urllib.request.Request(
                f"http://127.0.0.1:{api_port}{self.path}",
                data=body, headers=headers, method=self.command)
            try:
                resp = urllib.request.urlopen(req, timeout=300)
                status, resp_headers, stream = resp.status, resp.headers, resp
            except urllib.error.HTTPError as e:
                status, resp_headers, stream = e.code, e.headers, e
            except Exception as e:
                payload = json.dumps({"error": f"api unavailable: {e}"}).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)
                return
            self.send_response(status)
            for k, v in resp_headers.items():
                if k.lower() not in HOP_HEADERS and k.lower() != "content-length":
                    self.send_header(k, v)
            data = stream.read()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _static(self):
            path = unquote(urlparse(self.path).path)
            candidate = (web_root / path.lstrip("/")).resolve()
            if not str(candidate).startswith(str(web_root.resolve())) or not candidate.is_file():
                candidate = web_root / "index.html"  # SPA fallback
            data = candidate.read_bytes()
            ctype = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if "/assets/" in path:
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            else:
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _handle(self):
            if self.path.startswith(PROXY_PREFIXES):
                self._proxy()
            elif self.command in ("GET", "HEAD"):
                self._static()
            else:
                self._proxy()

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _handle

    return Handler


def main():
    dd = data_dir()
    dd.mkdir(parents=True, exist_ok=True)
    (dd / "attachments").mkdir(exist_ok=True)
    (dd / "backups").mkdir(exist_ok=True)
    tag = os.environ.get("TM_IMAGE_TAG", PINNED_TAG)
    payload = ensure_payload_or_backoff(dd, tag)
    api_port = int(os.environ.get("TM_API_PORT", "18080"))
    public_port = int(os.environ.get("PORT", "3003"))

    api = ApiProcess(payload, dd, api_port)
    thread = threading.Thread(target=api.run_forever, daemon=True)
    thread.start()

    server = ThreadingHTTPServer(("0.0.0.0", public_port),
                                 make_handler(payload / "web", api_port))
    log(f"journal on :{public_port} (api :{api_port}, data {dd}, tag {tag})")

    def shutdown(signum, frame):
        log("shutting down")
        api.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server.serve_forever()


if __name__ == "__main__":
    main()
