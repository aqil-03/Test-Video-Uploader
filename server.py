#!/usr/bin/env python3
"""
Local Oppain Optimizer server.

    python server.py            -> http://127.0.0.1:8000
    python server.py 9000       -> http://127.0.0.1:9000

Everything runs on this machine.  Nothing is uploaded anywhere.

Endpoints
---------
    GET  /api/health                      engine / ffmpeg status
    POST /api/optimize?<opts>             single-request patch (small files)
    POST /api/optimize/up/<id>            resumable part upload (big files)
    GET  /api/optimize/up/<id>            part ledger {received,size,partSize,parts}
    POST /api/optimize/up/<id>/finish?<opts>  patch an assembled upload
    GET  /api/optimize/job/<id>           re-fetch a finished result (15 min)
    GET  /api/optimize/latest-job?nm=&sz= re-fetch by original name+size

The resumable path exists because a single whole-file request is what breaks
over Cloudflare/nginx (body cap + ~100 s edge timeout).  A dropped part costs
5 MB, not the entire video, and a dropped download can be collected again
without re-uploading or re-patching.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import optimizer

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
PORT_FILE = os.path.join(HERE, ".server-port")
PID_FILE = os.path.join(HERE, ".server-pid")
VERSION = "1.0.0"
START = time.time()

# Finished results and in-flight uploads live under the OS temp dir, never in
# the repo.  Job results are kept for 15 minutes (a re-download is free); a
# half-finished upload is kept for an hour so a phone can come back to it.
JOB_DIR = os.path.join(tempfile.gettempdir(), "oppain-optimizer-jobs")
UPLOAD_DIR = os.path.join(JOB_DIR, "uploads")
JOB_TTL = 15 * 60
UPLOAD_TTL = 60 * 60
MAX_PART = 64 * 1024 * 1024          # a single part is 5 MB; refuse absurd bodies
_store_lock = threading.Lock()
_last_sweep = 0.0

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


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def options_from_query(q) -> dict:
    """Parse the same options for both the single-shot and resumable paths."""
    name = safe_name(q.get("name", ["video.mp4"])[0])
    ghost = max(0, min(10, _as_int(q.get("ghost", ["0"])[0], 0)))
    audio = q.get("audio", ["1"])[0] == "1"
    unknown = q.get("duration", ["1"])[0] == "1"
    profile = q.get("profile", ["auto"])[0]
    if profile not in ("auto", "clean", "signals"):
        profile = "auto"
    convert = q.get("convert", ["0"])[0] == "1"
    crf = max(0, min(51, _as_int(q.get("crf", ["17"])[0], 17)))
    preset = q.get("preset", ["medium"])[0]
    if preset not in ("ultrafast", "veryfast", "fast", "medium", "slow"):
        preset = "medium"
    gpu = q.get("gpu", ["0"])[0] == "1"
    return {
        "name": name,
        "ghost": ghost,
        "audio": audio,
        "unknown": unknown,
        "profile": profile,
        "convert": convert,
        "crf": crf,
        "preset": preset,
        "gpu": gpu,
    }


# --------------------------------------------------------------------------
# Job / upload store
# --------------------------------------------------------------------------

def _ensure_dirs():
    os.makedirs(UPLOAD_DIR, exist_ok=True)


def _new_id() -> str:
    return uuid.uuid4().hex


def _job_paths(job_id: str):
    return (os.path.join(JOB_DIR, job_id + ".mp4"),
            os.path.join(JOB_DIR, job_id + ".json"))


def _upload_dir(upload_id: str) -> str:
    return os.path.join(UPLOAD_DIR, upload_id)


def _upload_meta_path(upload_id: str) -> str:
    return os.path.join(_upload_dir(upload_id), "meta.json")


def _upload_data_path(meta: dict) -> str:
    ext = os.path.splitext(meta.get("name", "video.mp4"))[1].lower()
    return os.path.join(_upload_dir(meta.get("id", "")), "input" + ext)


def _load_meta(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_meta(path: str, meta: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    os.replace(tmp, path)


def _received(meta: dict, total: int = None, part_size: int = None) -> int:
    """Highest contiguous byte end covered by the part ledger."""
    total = meta.get("size", 0) if total is None else total
    part_size = meta.get("partSize", 0) if part_size is None else part_size
    parts = set(meta.get("parts", []))
    got = 0
    i = 0
    while part_size > 0 and i in parts and got < total:
        got += min(part_size, total - i * part_size)
        i += 1
    return got


def _sweep(force: bool = False):
    """Drop expired job files and abandoned uploads.  Cheap, throttled."""
    global _last_sweep
    now = time.time()
    if not force and now - _last_sweep < 60:
        return
    _last_sweep = now
    try:
        if os.path.isdir(JOB_DIR):
            for name in os.listdir(JOB_DIR):
                p = os.path.join(JOB_DIR, name)
                try:
                    if os.path.isfile(p) and now - os.path.getmtime(p) > JOB_TTL:
                        os.remove(p)
                except OSError:
                    pass
        if os.path.isdir(UPLOAD_DIR):
            for name in os.listdir(UPLOAD_DIR):
                d = os.path.join(UPLOAD_DIR, name)
                try:
                    if os.path.isdir(d) and now - os.path.getmtime(d) > UPLOAD_TTL:
                        shutil.rmtree(d, ignore_errors=True)
                except OSError:
                    pass
    except OSError:
        pass


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Oppain/" + VERSION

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

    def origin_ok(self) -> bool:
        """Allow loopback and any origin whose host matches the request Host.

        The Host comparison makes the deployed domain work behind nginx /
        Cloudflare (scheme and proxy port are ignored) while still refusing a
        genuinely foreign origin.
        """
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            o = urlparse(origin)
        except Exception:
            return False
        ohost = (o.hostname or "").lower()
        if ohost in ("127.0.0.1", "localhost", "::1"):
            return True
        req_host = (self.headers.get("Host") or "").lower().split(":")[0]
        return bool(ohost and ohost == req_host)

    def read_exact(self, length: int):
        chunks = []
        left = length
        while left > 0:
            chunk = self.rfile.read(min(1024 * 1024, left))
            if not chunk:
                return None
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    # ------------------------------------------------------------------- GET
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        _sweep()

        if path == "/api/health":
            info = optimizer.engine_info()
            return self.send_json({
                "ok": True,
                "name": "Oppain Optimizer",
                "version": VERSION,
                "unlimited": True,
                "max_resolution": "4K",
                "max_fps": 120,
                "engine": {"online": True, "mode": "local", "uptime": int(time.time() - START)},
                "ffmpeg": info["ffmpeg"],
                "nvenc": info["nvenc"],
                "platform": sys.platform,
                "resumable": True,
                "job_ttl": JOB_TTL,
            })

        m = re.match(r"^/api/optimize/job/([0-9a-f]{8,64})$", path)
        if m:
            return self.serve_job(m.group(1))

        if path == "/api/optimize/latest-job":
            return self.serve_latest(parse_qs(parsed.query))

        m = re.match(r"^/api/optimize/up/([0-9a-f]{8,64})$", path)
        if m:
            return self.serve_upload_status(m.group(1))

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

    def serve_job(self, job_id: str):
        jmp4, jjson = _job_paths(job_id)
        if not os.path.isfile(jmp4):
            return self.send_json({"ok": False, "error": "Job not found or expired"}, 404)
        report = {}
        try:
            with open(jjson, "r", encoding="utf-8") as f:
                report = json.load(f)
        except (OSError, ValueError):
            report = {}
        report.setdefault("download_name", "optimized.mp4")
        try:
            return self.stream_result(jmp4, report, job_id)
        except (BrokenPipeError, ConnectionResetError):
            return False

    def serve_latest(self, q):
        nm = (q.get("nm", [""])[0] or "").strip()
        sz = _as_int(q.get("sz", ["0"])[0], 0)
        best = None
        _ensure_dirs()
        try:
            for fn in os.listdir(JOB_DIR):
                if not fn.endswith(".json"):
                    continue
                p = os.path.join(JOB_DIR, fn)
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        rep = json.load(f)
                except (OSError, ValueError):
                    continue
                if nm and rep.get("source_name") != nm:
                    continue
                if sz and rep.get("input_bytes") != sz:
                    continue
                mt = os.path.getmtime(p)
                if best is None or mt > best[0]:
                    best = (mt, fn[:-5], rep)
        except OSError:
            best = None
        if not best:
            return self.send_json({"ok": False, "error": "No matching finished job"}, 404)
        job_id = best[1]
        jmp4, _ = _job_paths(job_id)
        if not os.path.isfile(jmp4):
            return self.send_json({"ok": False, "error": "Job expired"}, 404)
        best[2].setdefault("download_name", "optimized.mp4")
        try:
            return self.stream_result(jmp4, best[2], job_id)
        except (BrokenPipeError, ConnectionResetError):
            return False

    def serve_upload_status(self, upload_id: str):
        with _store_lock:
            meta = _load_meta(_upload_meta_path(upload_id))
            if meta is None:
                return self.send_json({"ok": False, "error": "Unknown upload"}, 404)
            return self.send_json({
                "ok": True,
                "received": _received(meta),
                "size": meta.get("size", 0),
                "partSize": meta.get("partSize", 0),
                "parts": meta.get("parts", []),
            })

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/"):
            return self.send_text("Not found", 404)
        if not self.origin_ok():
            # Refuse before reading the body; close so unread upload bytes are
            # never parsed as a new request line.
            self.close_connection = True
            return self.send_json({"ok": False, "error": "Cross-origin requests are not allowed."}, 403)
        _sweep()

        if path == "/api/optimize":
            return self.handle_single(parse_qs(parsed.query))

        m = re.match(r"^/api/optimize/up/([0-9a-f]{8,64})/finish$", path)
        if m:
            return self.handle_finish(m.group(1), parse_qs(parsed.query))

        m = re.match(r"^/api/optimize/up/([0-9a-f]{8,64})$", path)
        if m:
            return self.handle_part(m.group(1))

        return self.send_text("Not found", 404)

    def _bad(self, message, status=400):
        self.close_connection = True
        return self.send_json({"ok": False, "error": message}, status)

    def handle_part(self, upload_id: str):
        length = _as_int(self.headers.get("Content-Length"), 0)
        if length <= 0:
            return self._bad("Content-Length required", 411)
        if length > MAX_PART:
            return self._bad("Part too large", 413)
        offset = _as_int(self.headers.get("X-Upload-Offset"), -1)
        total = _as_int(self.headers.get("X-Upload-Size"), 0)
        part_size = _as_int(self.headers.get("X-Upload-Part-Size"), length)
        if offset < 0 or total <= 0 or part_size <= 0 or offset + length > total:
            return self._bad("Bad upload range")
        name = safe_name(self.headers.get("X-Filename") or "video.mp4")

        data = self.read_exact(length)
        if data is None:
            return self._bad("Upload ended early")

        with _store_lock:
            d = _upload_dir(upload_id)
            mpath = _upload_meta_path(upload_id)
            meta = _load_meta(mpath)
            if meta is None:
                os.makedirs(d, exist_ok=True)
                meta = {"id": upload_id, "name": name, "size": total,
                        "partSize": part_size, "parts": [], "created": time.time()}
            else:
                if meta.get("size") != total:
                    return self._bad("Upload size changed", 409)
                if meta.get("partSize") != part_size:
                    return self._bad("Part size changed", 409)
                name = meta.get("name") or name

            src = _upload_data_path(meta)
            os.makedirs(d, exist_ok=True)
            if not os.path.exists(src):
                with open(src, "wb") as f:
                    f.truncate(total)
            else:
                with open(src, "r+b") as f:
                    f.seek(0, os.SEEK_END)
                    if f.tell() < total:
                        f.truncate(total)
            with open(src, "r+b") as f:
                f.seek(offset)
                f.write(data)

            idx = offset // part_size
            parts = set(meta.get("parts", []))
            parts.add(idx)
            meta["parts"] = sorted(parts)
            meta["received"] = _received(meta, total, part_size)
            _save_meta(mpath, meta)
            return self.send_json({
                "ok": True,
                "received": meta["received"],
                "size": total,
                "part": idx,
                "parts": meta["parts"],
            })

    def handle_finish(self, upload_id: str, q):
        # Consume the small JSON body so keep-alive stays sane.
        length = _as_int(self.headers.get("Content-Length"), 0)
        if length > 0:
            self.read_exact(min(length, 1024 * 1024))

        with _store_lock:
            meta = _load_meta(_upload_meta_path(upload_id))
            if meta is None:
                return self.send_json({"ok": False, "error": "Unknown upload"}, 404)
            total = meta.get("size", 0)
            part_size = meta.get("partSize", 0) or 1
            total_parts = max(1, (total + part_size - 1) // part_size)
            have = set(meta.get("parts", []))
            if not set(range(total_parts)).issubset(have):
                return self.send_json({
                    "ok": False,
                    "error": "Upload incomplete",
                    "received": _received(meta),
                    "size": total,
                }, 409)
            src = _upload_data_path(meta)
            name = meta.get("name") or "video.mp4"

        if not os.path.isfile(src) or os.path.getsize(src) < total:
            return self.send_json({"ok": False, "error": "Upload data missing"}, 409)

        opts = options_from_query(q)
        ok = self.run_pipeline(src, name, opts, upload_id)
        if ok:
            shutil.rmtree(_upload_dir(upload_id), ignore_errors=True)
        return ok

    def handle_single(self, q):
        length = _as_int(self.headers.get("Content-Length"), 0)
        if length <= 0:
            return self._bad("Content-Length required", 411)
        opts = options_from_query(q)
        work = tempfile.mkdtemp(prefix="oppain-single-")
        try:
            src = os.path.join(work, "input" + os.path.splitext(opts["name"])[1].lower())
            try:
                self.read_body_to_file(length, src)
            except (BrokenPipeError, ConnectionResetError):
                return False
            except OSError as e:
                return self._bad(str(e) or "Upload ended early", 400)
            self.run_pipeline(src, opts["name"], opts, _new_id())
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

    # --------------------------------------------------------------- pipeline
    def run_pipeline(self, src: str, name: str, opts: dict, job_id: str) -> bool:
        work = tempfile.mkdtemp(prefix="oppain-job-")
        dst = os.path.join(work, "optimized.mp4")
        cached = False
        try:
            body_report = {}
            patch_src = src
            converted = os.path.join(work, "converted.mp4")

            if opts["convert"]:
                t = time.time()
                try:
                    optimizer.convert_to_h264(src, converted, crf=opts["crf"],
                                              preset=opts["preset"], gpu=opts["gpu"])
                except Exception as e:
                    return self.send_json({
                        "ok": False, "error": str(e),
                        "hint": "Install ffmpeg and put it on PATH, or disable HEVC->H.264 conversion.",
                    }, 422)
                body_report["converted"] = True
                body_report["convert_ms"] = int((time.time() - t) * 1000)
                patch_src = converted

            report = optimizer.optimize_file(
                patch_src, dst,
                ghost=opts["ghost"],
                audio_alias=opts["audio"],
                unknown_duration=opts["unknown"],
                profile=opts["profile"],
            )
            report.update(body_report)
            report["source_name"] = name
            report["download_name"] = "optimized-" + os.path.splitext(name)[0][:80] + ".mp4"
            report["server"] = "local"
            report["job_id"] = job_id

            _ensure_dirs()
            jmp4, jjson = _job_paths(job_id)
            shutil.copyfile(dst, jmp4)
            tmp = jjson + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(report, f)
            os.replace(tmp, jjson)
            cached = True

            try:
                return self.stream_result(jmp4, report, job_id)
            except (BrokenPipeError, ConnectionResetError):
                # The job is cached; a retry collects it with /job/<id>.
                return True
        except Exception as e:
            traceback.print_exc()
            msg = str(e) or e.__class__.__name__
            try:
                self.send_json({"ok": False, "error": msg}, 422)
            except Exception:
                pass
            return False
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def stream_result(self, path: str, report: dict, job_id: str):
        size = os.path.getsize(path)
        header = base64.urlsafe_b64encode(
            json.dumps(report, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        name = (report.get("download_name") or "optimized.mp4").replace('"', "")
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        self.send_header("X-Report", header)
        self.send_header("X-Job-Id", job_id)
        self.send_header("X-Engine", "oppain-local")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, length=1024 * 1024)
        return True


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
    print("  Oppain Optimizer - TikTok")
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
