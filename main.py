#!/usr/bin/env python3
"""TraderMemos single-deployment wrapper for Homedroid (no Docker).

Why this exists: TraderMemos ships as two Docker containers (Go API on
:8080 + nginx serving the React SPA and proxying /api). Homedroid has no
Docker daemon and each deployment gets one public port. This wrapper:

1. Downloads the pinned official multi-arch Docker Hub images
   (sinhong2011/tradermemos-api + -web), picks the linux/arm64 variant,
   verifies layer digests, and extracts ONLY the API binary (/server)
   and the built SPA (/usr/share/nginx/html) into the data dir.
   One-time ~76 MB; skipped while the pinned tag is unchanged.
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


def _download_layer(repo, tok, layer, dest: Path):
    url = f"https://registry-1.docker.io/v2/{repo}/blobs/{layer['digest']}"
    h = hashlib.sha256()
    with _get(url, {"Authorization": f"Bearer {tok}"}, timeout=300) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            f.write(chunk)
    if "sha256:" + h.hexdigest() != layer["digest"]:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"layer digest mismatch for {repo} {layer['digest']}")


def _extract_selected(tar_path: Path, wanted, out: Path):
    """wanted: fn(member_name) -> relative dest path or None."""
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf:
            name = member.name.lstrip("./")
            rel = wanted(name)
            if rel is None or not member.isfile():
                continue
            target = out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            with open(target, "wb") as f:
                shutil.copyfileobj(src, f)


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
    log(f"fetching TraderMemos {tag} arm64 payload from Docker Hub ...")
    tmp = dd / "payload.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "web").mkdir(parents=True)
    jobs = [
        (API_REPO, lambda n: n if n in ("server", "tradermemos") else None),
        (WEB_REPO, lambda n: n[len("usr/share/nginx/html/"):]
         if n.startswith("usr/share/nginx/html/") and len(n) > 21 else None),
    ]
    for repo, wanted in jobs:
        tok, layers = _arm64_layers(repo, tag)
        for i, layer in enumerate(layers):
            blob = dd / f".layer-{i}.tar"
            _download_layer(repo, tok, layer, blob)
            try:
                _extract_selected(blob, wanted, tmp)
            finally:
                blob.unlink(missing_ok=True)
    if not (tmp / "server").exists() or not (tmp / "web" / "index.html").exists():
        raise RuntimeError("payload extraction incomplete (server or web/index.html missing)")
    os.chmod(tmp / "server", 0o755)
    if (tmp / "tradermemos").exists():
        os.chmod(tmp / "tradermemos", 0o755)
    (tmp / ".version").write_text(tag)
    shutil.rmtree(payload, ignore_errors=True)
    tmp.rename(payload)
    log(f"payload {tag} ready")
    return payload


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
    payload = ensure_payload(dd, tag)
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
