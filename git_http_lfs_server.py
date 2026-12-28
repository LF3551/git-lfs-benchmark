#!/usr/bin/env python3
"""
Minimal, deterministic Git Smart HTTP + Git LFS Batch API v1 server in pure Python stdlib.
Wraps `git http-backend` for Git pack negotiation (including partial-clone `--filter=blob:none`
and shallow `--depth 1`) and implements the Git LFS Batch API so every clone runs over real HTTP
with exact byte and request accounting.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


class TrafficStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.git_requests = 0
            self.git_response_bytes = 0
            self.lfs_batch_requests = 0
            self.lfs_object_downloads = 0
            self.lfs_response_bytes = 0

    def record_git(self, nbytes: int) -> None:
        with self._lock:
            self.git_requests += 1
            self.git_response_bytes += nbytes

    def record_lfs_batch(self, nbytes: int) -> None:
        with self._lock:
            self.lfs_batch_requests += 1
            self.lfs_response_bytes += nbytes

    def record_lfs_download(self, nbytes: int) -> None:
        with self._lock:
            self.lfs_object_downloads += 1
            self.lfs_response_bytes += nbytes

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "git_requests": self.git_requests,
                "git_response_bytes": self.git_response_bytes,
                "lfs_batch_requests": self.lfs_batch_requests,
                "lfs_object_downloads": self.lfs_object_downloads,
                "lfs_response_bytes": self.lfs_response_bytes,
                "total_http_requests": self.git_requests + self.lfs_batch_requests + self.lfs_object_downloads,
                "total_response_bytes": self.git_response_bytes + self.lfs_response_bytes,
            }


LFS_BATCH_RE = re.compile(r"^/([^/]+\.git)/info/lfs/objects/batch$")
LFS_OBJ_RE = re.compile(r"^/_lfs_objects/([^/]+\.git)/([0-9a-f]{64})$")


def make_handler(git_root: Path, lfs_root: Path, git_http_backend: str, stats: TrafficStats):
    class GitAndLfsHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            return  # quiet benchmark logs

        def _read_body(self) -> bytes:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                chunks: list[bytes] = []
                while True:
                    line = self.rfile.readline().strip()
                    size = int(line.split(b";")[0], 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
                return b"".join(chunks)
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length > 0 else b""

        def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _handle_all(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/_stats" and self.command == "GET":
                body = json.dumps(stats.snapshot()).encode()
                self._send_bytes(200, "application/json", body)
                return

            if path == "/_reset_stats" and self.command == "POST":
                _ = self._read_body()
                stats.reset()
                self._send_bytes(200, "application/json", b'{"ok":true}')
                return

            m_batch = LFS_BATCH_RE.match(path)
            if m_batch and self.command == "POST":
                repo_name = m_batch.group(1)
                req = json.loads(self._read_body().decode("utf-8"))
                op = req.get("operation", "download")
                host = self.headers.get("Host", "127.0.0.1:18080")
                repo_store = lfs_root / repo_name
                repo_store.mkdir(parents=True, exist_ok=True)
                out_objs = []
                for obj in req.get("objects", []):
                    oid = obj["oid"]
                    size = int(obj["size"])
                    target = repo_store / oid
                    obj_url = f"http://{host}/_lfs_objects/{repo_name}/{oid}"
                    entry: dict[str, object] = {"oid": oid, "size": size, "authenticated": True}
                    if op == "upload":
                        if not target.exists():
                            entry["actions"] = {"upload": {"href": obj_url}}
                    else:
                        if target.exists():
                            entry["actions"] = {"download": {"href": obj_url}}
                        else:
                            entry["error"] = {"code": 404, "message": "Object does not exist"}
                    out_objs.append(entry)
                resp = json.dumps({"transfer": "basic", "objects": out_objs}).encode("utf-8")
                stats.record_lfs_batch(len(resp))
                self._send_bytes(200, "application/vnd.git-lfs+json", resp)
                return

            m_obj = LFS_OBJ_RE.match(path)
            if m_obj:
                repo_name, oid = m_obj.group(1), m_obj.group(2)
                target = lfs_root / repo_name / oid
                if self.command == "PUT":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    data = self._read_body()
                    target.write_bytes(data)
                    self._send_bytes(200, "application/octet-stream", b"")
                    return
                if self.command in ("GET", "HEAD"):
                    if not target.exists():
                        self._send_bytes(404, "text/plain", b"Not Found")
                        return
                    data = target.read_bytes()
                    stats.record_lfs_download(len(data))
                    self._send_bytes(200, "application/octet-stream", data)
                    return

            # Delegate everything else to git-http-backend CGI
            req_body = self._read_body()
            env = os.environ.copy()
            env.update(
                {
                    "GIT_PROJECT_ROOT": str(git_root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "REQUEST_METHOD": self.command,
                    "PATH_INFO": path,
                    "QUERY_STRING": parsed.query,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(req_body)),
                    "REMOTE_USER": "bench",
                    "REMOTE_ADDR": "127.0.0.1",
                    "SERVER_PROTOCOL": "HTTP/1.1",
                }
            )
            for hk, hv in self.headers.items():
                hname = hk.upper().replace("-", "_")
                if hname not in ("CONTENT_TYPE", "CONTENT_LENGTH"):
                    env[f"HTTP_{hname}"] = hv

            proc = subprocess.run(
                [git_http_backend],
                input=req_body,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                check=False,
            )
            raw = proc.stdout
            sep = b"\r\n\r\n" if b"\r\n\r\n" in raw[:2048] else b"\n\n"
            hdr_blob, body = raw.split(sep, 1)
            status_code = 200
            out_headers: list[tuple[str, str]] = []
            for line in hdr_blob.decode("latin1").splitlines():
                if not line.strip():
                    continue
                k, v = line.split(":", 1)
                k_clean, v_clean = k.strip(), v.strip()
                if k_clean.lower() == "status":
                    status_code = int(v_clean.split()[0])
                else:
                    out_headers.append((k_clean, v_clean))

            stats.record_git(len(body))
            self.send_response(status_code)
            for k, v in out_headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:
            self._handle_all()

        def do_POST(self) -> None:
            self._handle_all()

        def do_PUT(self) -> None:
            self._handle_all()

        def do_HEAD(self) -> None:
            self._handle_all()

    return GitAndLfsHandler


def start_server(git_root: Path, lfs_root: Path, port: int = 18080) -> tuple[ThreadingHTTPServer, TrafficStats]:
    candidates = [
        "/usr/libexec/git-core/git-http-backend",
        "/usr/lib/git-core/git-http-backend",
    ]
    backend = next((p for p in candidates if os.path.exists(p)), "")
    if not backend:
        raise RuntimeError("git-http-backend binary not found")
    stats = TrafficStats()
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(git_root, lfs_root, backend, stats))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, stats
