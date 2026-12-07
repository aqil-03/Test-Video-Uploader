#!/usr/bin/env python3
"""
Local RTX-style TikTok optimizer server.

    python server.py            -> http://127.0.0.1:8000
    python server.py 9000       -> http://127.0.0.1:9000

Everything runs on this machine.  Nothing is uploaded anywhere.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import optimizer

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
PORT_FILE = os.path.join(HERE, ".server-port")
PID_FILE = os.path.join(HERE, ".server-pid")
VERSION = "1.0.0"
START = time.time()

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


def safe_name(name: str) -> str:
    name = os.path.basename(name or "video.mp4")
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip() or "video.mp4"
    return name[:120]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RTXLocal/" + VERSION

    # ------------------------------------------------------------------ util
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, status=200):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------- GET
    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/api/health":
            info = optimizer.engine_info()
            return self.send_json({
                "ok": True,
                "name": "RTX Local",
                "version": VERSION,
                "unlimited": True,
                "max_resolution": "4K",
                "max_fps": 120,
                "engine": {"online": True, "mode": "local", "uptime": int(time.time() - START)},
                "ffmpeg": info["ffmpeg"],
                "nvenc": info["nvenc"],
                "platform": sys.platform,
            })

        if path == "/howto":
            return self.serve_file(os.path.join(STATIC, "howto.html"))

        if path in ("/", "/index.html", "/patcher"):
            return self.serve_file(os.path.join(STATIC, "index.html"))

        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            return self.serve_file(os.path.join(STATIC, rel))

        if path in ("/favicon.ico", "/favicon.svg"):
            return self.serve_file(os.path.join(STATIC, "favicon.svg"))

        return self.send_text("Not found", 404)

    def serve_file(self, full: str):
        root = os.path.realpath(STATIC)
        real = os.path.realpath(full)
        if not real.startswith(root + os.sep) and real != root:
            return self.send_text("Forbidden", 403)
        if not os.path.isfile(real):
            return self.send_text("Not found", 404)
        ext = os.path.splitext(real)[1].lower()
        data = open(real, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/optimize":
            return self.send_text("Not found", 404)
        origin = self.headers.get("Origin")
        if origin and not re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", origin):
            # Refuse before reading the body; close so the unread upload bytes
            # are never parsed as a new request line.
            self.close_connection = True
            return self.send_json({"ok": False, "error": "Cross-origin requests are not allowed."}, 403)
        self.handle_optimize(parse_qs(parsed.query))

    def handle_optimize(self, q):
        length = self.headers.get("Content-Length")
        if not length:
            return self.send_json({"ok": False, "error": "Content-Length required"}, 411)
        length = int(length)

        name = safe_name(q.get("name", ["video.mp4"])[0])
        ghost = max(0, min(10, int(q.get("ghost", ["0"])[0] or 0)))
        audio = q.get("audio", ["1"])[0] == "1"
        unknown = q.get("duration", ["1"])[0] == "1"
        profile = q.get("profile", ["auto"])[0]
        if profile not in ("auto", "clean", "signals"):
            profile = "auto"
        convert = q.get("convert", ["0"])[0] == "1"
        crf = max(0, min(51, int(q.get("crf", ["17"])[0] or 17)))
        preset = q.get("preset", ["medium"])[0]
        if preset not in ("ultrafast", "veryfast", "fast", "medium", "slow"):
            preset = "medium"
        gpu = q.get("gpu", ["0"])[0] == "1"

        if length <= 0:
            return self.send_json({"ok": False, "error": "Empty upload"}, 400)

        work = tempfile.mkdtemp(prefix="rtxlocal-")
        src = os.path.join(work, "input" + os.path.splitext(name)[1].lower())
        dst = os.path.join(work, "optimized.mp4")
        try:
            self.read_body_to_file(length, src)

            body_report = {}
            patch_src = src
            converted = os.path.join(work, "converted.mp4")

            if convert:
                t = time.time()
                try:
                    optimizer.convert_to_h264(src, converted, crf=crf, preset=preset, gpu=gpu)
                except Exception as e:
                    return self.send_json({"ok": False, "error": str(e),
                                           "hint": "Install ffmpeg and put it on PATH, or disable HEVC->H.264 conversion."}, 422)
                body_report["converted"] = True
                body_report["convert_ms"] = int((time.time() - t) * 1000)
                patch_src = converted

            report = optimizer.optimize_file(
                patch_src, dst,
                ghost=ghost,
                audio_alias=audio,
                unknown_duration=unknown,
                profile=profile,
            )
            report.update(body_report)
            report["source_name"] = name
            report["download_name"] = "optimized-" + os.path.splitext(name)[0][:80] + ".mp4"
            report["server"] = "local"

            size = os.path.getsize(dst)
            header = base64.urlsafe_b64encode(
                json.dumps(report, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % report["download_name"])
            self.send_header("X-Report", header)
            self.send_header("X-Engine", "rtx-local")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(dst, "rb") as f:
                shutil.copyfileobj(f, self.wfile, length=1024 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            msg = str(e) or e.__class__.__name__
            try:
                self.send_json({"ok": False, "error": msg}, 422)
            except Exception:
                pass
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def read_body_to_file(self, length: int, path: str):
        left = length
        with open(path, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1024 * 1024, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            raise IOError("Upload ended early")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def main():
    requested = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    info = optimizer.engine_info()
    httpd = None
    chosen = None
    for port in [requested, 8000, 8080, 8787, 5173, 3000, 8081]:
        try:
            # 0.0.0.0 so the server is reachable from the network
            # (AWS EC2 public IP / reverse proxy such as nginx or Caddy
            # sitting in front of Cloudflare). For pure-local use, 127.0.0.1 is fine.
            httpd = Server(("0.0.0.0", port), Handler)
            chosen = port
            break
        except OSError:
            continue
    if httpd is None:
        print("Could not bind a local port. Close whatever is using 8000-8081 and retry.")
        return 1
    print("=" * 62)
    print("  RTX Local - TikTok Optimizer")
    print("  http://127.0.0.1:%d" % chosen)
    print("  Unlimited  |  4K 120 FPS  |  local only")
    print("  ffmpeg: %s" % (info["ffmpeg"] or "not found (HEVC->H.264 disabled)"))
    print("=" * 62)
    try:
        with open(PORT_FILE, "w") as pf:
            pf.write(str(chosen))
        with open(PID_FILE, "w") as pf:
            pf.write(str(os.getpid()))
    except OSError:
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        for f in (PORT_FILE, PID_FILE):
            try:
                if os.path.isfile(f):
                    os.remove(f)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
