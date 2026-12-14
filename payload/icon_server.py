import mimetypes

import os
import secrets
import socket
import struct
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    from broadcasts import read_message_image
except ImportError:
    read_message_image = None

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent.parent
MODULE_LOG_DIR = Path(os.getenv("OPS_ENDPOINT_MODULE_LOG_DIR", "/var/log/openpagingserver/endpointmodules"))
LOG_FILE = MODULE_LOG_DIR / "polycom" / "icon_server.log"
DEBUG = os.getenv("DEBUG", "").strip().lower() == "true"
ALLOWED_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

PHONE_IMAGE_WIDTH = 768
PHONE_IMAGE_HEIGHT = 432
MESSAGE_IMAGE_TTL_SECONDS = 600
MESSAGE_IMAGE_CACHE_SIZE = 128
MESSAGE_IMAGE_CACHE_BYTES = 16 * 1024 * 1024
message_images = OrderedDict()
message_images_lock = threading.Lock()

server = None
thread = None
active_port = None
NULL_LIKE_VALUES = ("", "none", "null", "undefined")


def debug_log(message):
    if not DEBUG:
        return
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {message}\n")
    except Exception:
        pass


def asset_dirs():
    paths = []
    configured = os.getenv("ASSET_PATH", "").strip()
    if configured:
        paths.append(Path(configured))
    paths.append(Path("/var/lib/openpagingserver/assets"))
    paths.append(ROOT_DIR / "web" / "assets")
    unique = []
    seen = set()
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def resolve_icon(name):
    safe_name = Path(name).name
    if not safe_name:
        return None
    stem = Path(safe_name).stem
    for directory in asset_dirs():
        if not directory.exists():
            continue
        exact = directory / safe_name
        if exact.is_file() and exact.suffix.lower() in ALLOWED_SUFFIXES:
            return exact
        matches = []
        for candidate in directory.iterdir():
            if not candidate.is_file():
                continue
            if candidate.suffix.lower() not in ALLOWED_SUFFIXES:
                continue
            if candidate.stem == stem:
                matches.append(candidate)
        if matches:
            matches.sort()
            return matches[0]
    return None


class PhoneMessageImage:
    def __init__(self, data):
        self.data = data
        self.expires = time.monotonic() + MESSAGE_IMAGE_TTL_SECONDS


def register_message_image(reference):
    if not reference or read_message_image is None or server is None:
        return None
    source = read_message_image(reference, resolve_icon)
    if source is None:
        return None
    data, mime = source
    decoder = {"image/png": "png", "image/jpeg": "mjpeg", "image/bmp": "bmp"}.get(mime)
    if decoder is None:
        return None
    bmp = render_phone_bmp(data, PHONE_IMAGE_WIDTH, PHONE_IMAGE_HEIGHT, decoder)
    if len(bmp) < 26 or bmp[:2] != b"BM":
        return None
    width, height = struct.unpack_from("<ii", bmp, 18)
    token = secrets.token_urlsafe(24)
    with message_images_lock:
        cached_bytes = sum(len(image.data) for image in message_images.values())
        while message_images:
            oldest = next(iter(message_images.values()))
            if (
                oldest.expires > time.monotonic()
                and len(message_images) < MESSAGE_IMAGE_CACHE_SIZE
                and cached_bytes + len(bmp) <= MESSAGE_IMAGE_CACHE_BYTES
            ):
                break
            message_images.popitem(last=False)
            cached_bytes -= len(oldest.data)
        message_images[token] = PhoneMessageImage(bmp)
    return token, width, abs(height)


def render_phone_bmp(data, width, height, decoder=None):
    scale = (
        f"scale=w='min(iw,{width})':h='min(ih,{height})'"
        ":force_original_aspect_ratio=decrease,setsar=1"
    )
    input_options = ["-c:v", decoder] if decoder else []
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", *input_options, "-i", "pipe:0",
             "-vf", scale, "-frames:v", "1", "-c:v", "bmp", "-pix_fmt", "bgr24",
             "-f", "image2pipe", "pipe:1"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        debug_log(f"message_image_resize_failed error={exc.__class__.__name__}")
        return b""
    return result.stdout


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/image.bmp":
            token = parse_qs(parsed.query).get("token", [""])[0]
            with message_images_lock:
                image = message_images.get(token)
            if image is None or image.expires <= time.monotonic():
                self.send_error(404)
                return
            self.send_image(image.data, "image/bmp")
            return
        if parsed.path != "/icon":
            debug_log(f"request path={parsed.path} status=404")
            self.send_error(404)
            return
        name = parse_qs(parsed.query).get("name", [""])[0]
        icon_path = resolve_icon(name)
        if icon_path is None:
            debug_log(f"request icon={name!r} status=404")
            self.send_error(404)
            return
        try:
            data = icon_path.read_bytes()
        except OSError as exc:
            debug_log(f"request icon={name!r} path={icon_path} status=500 error={exc}")
            self.send_error(500)
            return
        content_type, _ = mimetypes.guess_type(str(icon_path))
        self.send_image(data, content_type or "application/octet-stream")

    def send_image(self, data, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        return


class DualStackThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def configured_port(value, default=16976):
    raw = "" if value is None else str(value).strip()
    if raw.lower() in NULL_LIKE_VALUES:
        return default
    try:
        port = int(raw, 10)
    except (TypeError, ValueError) as exc:
        raise ValueError("POLYCOM_ICON_PORT must be a whole number.") from exc
    if port < 1 or port > 65535:
        raise ValueError("POLYCOM_ICON_PORT must be between 1 and 65535.")
    return port


def start():
    global server, thread, active_port
    if server is not None:
        return active_port
    preferred = configured_port(os.getenv("POLYCOM_ICON_PORT"))
    last_error = None
    for port in range(preferred, preferred + 20):
        try:
            try:
                candidate = DualStackThreadingHTTPServer(("::", port), Handler)
            except (OSError, AttributeError):
                candidate = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            server = candidate
            active_port = port
            os.environ["POLYCOM_ICON_PORT_ACTIVE"] = str(port)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            debug_log(f"icon_server started port={port}")
            return active_port
        except OSError as exc:
            debug_log(f"icon_server bind failed port={port} error={exc}")
            last_error = exc
    raise last_error


def stop():
    global server, thread, active_port
    if server is None:
        return
    server.shutdown()
    server.server_close()
    debug_log(f"icon_server stopped port={active_port}")
    server = None
    active_port = None
    with message_images_lock:
        message_images.clear()
    os.environ.pop("POLYCOM_ICON_PORT_ACTIVE", None)
    if thread is not None:
        thread.join(timeout=1)
        thread = None
