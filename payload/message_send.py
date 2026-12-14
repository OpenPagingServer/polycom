
import os
import importlib.util
import ipaddress
import queue
import random
import socket
import struct
import sys
import threading
import time
import traceback
import urllib3
import xml.sax.saxutils as saxutils
from contextlib import ExitStack
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import pymysql
import requests
from dotenv import load_dotenv
from requests.auth import HTTPDigestAuth
from active_broadcast_store import fetch_active_broadcast
from broadcasts import is_audio_type, is_text_type, legacy_type
from endpoints import MODULE_LOG_DIR, connect_endpoint_ipc

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = Path(__file__).resolve().parent


def _load_audio_codec():
    module_path = BASE_DIR / "audio_codec.py"
    spec = importlib.util.spec_from_file_location(f"{__name__}_audio_codec", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _load_phone_markdown():
    # The endpoint loader imports this module by file path, outside a package.
    name = f"{__name__}_phone_markdown"
    spec = importlib.util.spec_from_file_location(
        name, BASE_DIR / "phone_markdown.py", submodule_search_locations=[str(BASE_DIR)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError) as exc:
        sys.modules.pop(name, None)
        error_log(f"Markdown renderer unavailable; sending plain text: {exc}")
        return None
    return module


audio_codec = _load_audio_codec()
EndpointPcmToCodecs = audio_codec.EndpointPcmToCodecs
normalize_codec = audio_codec.normalize_codec
ENV_PATH = BASE_DIR.parent.parent / ".env"
load_dotenv(ENV_PATH)

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")
DEBUG = os.getenv("DEBUG", "").strip().lower() == "true"
LOG_FILE = MODULE_LOG_DIR / "polycom" / "module.log"

PAGING_FRAME_MS = 20
PHONE_DISPLAY_WIDTH = 480
PHONE_DISPLAY_HEIGHT = 272
ALERT_PACKETS = 31
END_PACKETS = 12
ALERT_INTERVAL = 0.03
END_DELAY = 0.05
PAGING_AUDIO_START_DELAY = 0.05
PAGING_END_DELAY = 0.2
STREAM_IDLE_TIMEOUT = 3.0
CALLER_ID_MAX = 13
CODEC_G711U = 0x00
CODEC_G722 = 0x09
CODEC_G726QI = 0xFD
DEFAULT_PTT_CODEC = audio_codec.DEFAULT_CODEC
# Poly EA 70568 maps PTT channels to 1â€“25 and paging groups to 26â€“50.
MULTICAST_MODES = {
    "ptt": ("endpoints-output-polycom-ptt", 0),
    "paging": ("endpoints-output-polycom-paging", 25),
}
CODEC_TYPES = {
    audio_codec.CODEC_G711MU: CODEC_G711U,
    audio_codec.CODEC_G722: CODEC_G722,
    audio_codec.CODEC_G726QI: CODEC_G726QI,
}
PUSH_AFTER_AUDIO_DELAY = float(os.getenv("POLYCOM_PUSH_AFTER_AUDIO_DELAY", "0.6"))
PRE_AUDIO_GRACE_SECONDS = 6.0

register_message_image = None

active_streams = {}
streams_lock = threading.Lock()
column_cache = {}
column_cache_lock = threading.Lock()


def configure_udp_socket(sock):
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
    except OSError:
        pass


udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
configure_udp_socket(udp_sock)


def debug_log(message):
    if not DEBUG:
        return
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as handle:
        handle.write(f"[{timestamp}] {message}\n")


def error_log(message):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] ERROR {message}\n"
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        print(line, end="")


def db():
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
    )


def table_columns(table_name):
    with column_cache_lock:
        cached = column_cache.get(table_name)
    if cached is not None:
        return cached
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                (DB_NAME, table_name),
            )
            columns = {row["COLUMN_NAME"] for row in cur.fetchall()}
    finally:
        conn.close()
    with column_cache_lock:
        column_cache[table_name] = columns
    return columns


def send_ready_signal(module_name, stream_id):
    try:
        with connect_endpoint_ipc(timeout=1) as sock:
            sock.sendall(f"READY {module_name} {stream_id}\n".encode("utf-8"))
            sock.recv(16)
        debug_log(f"READY sent module={module_name} stream={stream_id}")
    except Exception as exc:
        debug_log(f"READY failed module={module_name} stream={stream_id} error={exc}")


def normalize_caller_id(value):
    raw = "" if value is None else str(value)
    ascii_bytes = raw.encode("ascii", errors="ignore")[:CALLER_ID_MAX]
    if len(ascii_bytes) < CALLER_ID_MAX:
        ascii_bytes += b"\x00"
    return ascii_bytes.ljust(CALLER_ID_MAX, b"\x00")


def build_common_header(op_code, channel, host_id, caller_id):
    return struct.pack("!BBIB13s", op_code, channel, host_id, CALLER_ID_MAX, caller_id)


def build_alert_packet(channel, host_id, caller_id):
    return build_common_header(0x0F, channel, host_id, caller_id)


def build_end_packet(channel, host_id, caller_id):
    return build_common_header(0xFF, channel, host_id, caller_id)


def build_transmit_packet(
    channel,
    host_id,
    caller_id,
    sample_count,
    current_frame,
    previous_frame=None,
    codec_type=CODEC_G711U,
):
    payload = bytearray()
    payload.extend(build_common_header(0x10, channel, host_id, caller_id))
    payload.extend(struct.pack("!BBI", codec_type, 0x00, sample_count))
    if previous_frame is not None:
        payload.extend(previous_frame)
    payload.extend(current_frame)
    return bytes(payload)


def derive_host_id(seed_value):
    if seed_value:
        cleaned = "".join(ch for ch in str(seed_value) if ch.isalnum())
        if len(cleaned) >= 8:
            try:
                return int(cleaned[-8:], 16)
            except ValueError:
                pass
    return random.randint(1, 0xFFFFFFFF)


def fetch_message(message_id):
    row = fetch_active_broadcast(message_id)
    if row:
        row["name"] = row.get("name") or "Broadcast"
        row["type"] = legacy_type(row.get("type"))
        return row
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM messages WHERE messageid=%s", (message_id,))
            row = cur.fetchone()
            if row:
                row["type"] = legacy_type(row.get("type"))
            return row
    finally:
        conn.close()


def load_push_message_info(message, metadata):
    try:
        conn = db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT parameter, value FROM `endpoints-modulesettings-polycom`")
                settings = {row["parameter"]: row["value"] for row in cur.fetchall()}
                if settings.get("messageinfo-enabled", "1") != "1":
                    return {}

                keys = ["issued", "expires"]
                if settings.get("messageinfo-showsender", "1") == "1":
                    keys.insert(0, "sender")
                info = {
                    key: str(message.get(key) or "").strip() or (metadata or {}).get(key)
                    for key in keys
                }
                if settings.get("messageinfo-productname", "1") == "1":
                    cur.execute("SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1", ("product_name",))
                    product_name = str((cur.fetchone() or {}).get("value") or "").strip()
                    info["product_name"] = product_name or "Open Paging Server"
                return info
        finally:
            conn.close()
    except pymysql.MySQLError as exc:
        error_log(f"Could not load Polycom message info settings: {exc}")
        return {}


def parse_targets(targets):
    target_info = {
        "ptt_ids": [],
        "paging_ids": [],
        "push_ips": [],
        "all": False,
    }
    for target in targets:
        token = str(target).strip()
        if not token:
            continue
        lowered = token.lower()
        if lowered == "all":
            target_info["all"] = True
            continue
        kind, _, value = token.partition("-")
        value = value.strip()
        key = {"ptt": "ptt_ids", "paging": "paging_ids", "push": "push_ips"}.get(kind.lower())
        if key and value and value not in target_info[key]:
            target_info[key].append(value)
    return target_info


def fetch_multicast_targets(target_info):
    targets = []
    conn = db()
    try:
        with conn.cursor() as cur:
            for mode, (table, offset) in MULTICAST_MODES.items():
                ids = target_info.get(f"{mode}_ids", [])
                query = (
                    "SELECT id AS endpoint_id, ip, port, `group`, name, codec "
                    f"FROM `{table}` WHERE ip <> ''"
                )
                if target_info["all"]:
                    cur.execute(query)
                elif ids:
                    placeholders = ",".join(["%s"] * len(ids))
                    cur.execute(f"{query} AND id IN ({placeholders})", tuple(ids))
                else:
                    continue
                for row in cur.fetchall():
                    try:
                        port = int(row["port"])
                        group = int(row["group"])
                        codec = normalize_codec(row.get("codec") or DEFAULT_PTT_CODEC)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= group <= 25 and 1 <= port <= 65535:
                        targets.append({
                            "id": f"{mode}-{row['endpoint_id']}",
                            "ip": str(row["ip"]),
                            "port": port,
                            "channel": group + offset,
                            "frame_ms": PAGING_FRAME_MS if mode == "paging" else audio_codec.PTT_FRAME_MS,
                            "name": row.get("name") or "",
                            "codec": codec,
                        })
    finally:
        conn.close()
    return targets


def fetch_push_targets(target_info):
    conn = db()
    try:
        with conn.cursor() as cur:
            if target_info["all"]:
                cur.execute(
                    "SELECT ipv4, status, username, password "
                    "FROM `endpoints-output-polycom-push` "
                    "WHERE ipv4 IS NOT NULL AND ipv4 <> ''"
                )
                rows = cur.fetchall()
            elif target_info["push_ips"]:
                placeholders = ",".join(["%s"] * len(target_info["push_ips"]))
                cur.execute(
                    f"SELECT ipv4, status, username, password "
                    f"FROM `endpoints-output-polycom-push` "
                    f"WHERE ipv4 IN ({placeholders})",
                    tuple(target_info["push_ips"]),
                )
                rows = cur.fetchall()
            else:
                rows = []
    finally:
        conn.close()
    return rows


def parse_hex_color(value, default="FFFFFF"):
    raw = ("" if value is None else str(value)).strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        raw = default
    try:
        int(raw, 16)
    except ValueError:
        raw = default
    return raw.upper()


def pick_text_color(hex_color):
    r = int(hex_color[0:2], 16)
    g = int(hex_color[2:4], 16)
    b = int(hex_color[4:6], 16)
    luminance = (0.299 * r) + (0.587 * g) + (0.114 * b)
    return "#111111" if luminance > 186 else "#FFFFFF"


def build_direct_push_xml(page_title, short_message, long_message, bg_color, priority="Critical", *, message_info=None):
    return _build_push_xml(page_title, short_message, long_message, bg_color, priority, message_info=message_info)


def _build_push_xml(
    page_title, short_message, long_message, bg_color, priority, icon_html="", image_html="", *, message_info=None,
):
    markdown = _load_phone_markdown()
    escape_text = markdown.escape_phone_text if markdown else saxutils.escape
    safe_title = escape_text("" if page_title is None else str(page_title))
    safe_short = escape_text("" if short_message is None else str(short_message))
    safe_priority = escape_text("" if priority is None else str(priority)).replace('"', "&#34;")
    if markdown:
        long_html = markdown.render_phone_markdown(long_message)
    else:
        long_text = "" if long_message is None else str(long_message)
        long_html = saxutils.escape(long_text).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
    hex_color = parse_hex_color(bg_color)
    text_color = pick_text_color(hex_color)
    info_parts = []
    for key, label in (("sender", "Sent by: "), ("issued", "Sent at: "), ("expires", "Expires at: "), ("product_name", "")):
        value = str((message_info or {}).get(key) or "").strip()
        if value:
            info_parts.append(f"{label}{escape_text(value)}")
    footer_html = ""
    if info_parts:
        footer_html = f'<p><small>{" &#8226; ".join(info_parts)}</small></p>'
    return (
        "<PolycomIPPhone>"
        f'<Data priority="{safe_priority}">'
        f"<title>{safe_title}</title>"
        f'<body bgcolor="#{hex_color}" text="{text_color}">'
        f"{icon_html}<h1>{safe_short}</h1>{long_html}{image_html}{footer_html}"
        "</body>"
        "</Data>"
        "</PolycomIPPhone>"
    )


def url_host(address):
    value = str(address or "").strip()
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        return value
    if parsed.version == 6:
        return f"[{str(parsed).replace('%', '%25')}]"
    return str(parsed)


def local_ip_for_target(target_address):
    try:
        candidates = socket.getaddrinfo(
            target_address,
            9,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_DGRAM,
        )
    except OSError:
        candidates = []
    for family, sock_type, protocol, _, sockaddr in candidates:
        sock = socket.socket(family, sock_type, protocol)
        try:
            sock.connect(sockaddr)
            return sock.getsockname()[0]
        except OSError:
            pass
        finally:
            sock.close()
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def build_icon_url(device_ip, icon_name):
    if not icon_name:
        return None
    return media_url(device_ip, f"/icon?name={quote(str(icon_name), errors='replace')}")


def media_url(device_ip, path):
    local_ip = local_ip_for_target(device_ip)
    port = os.getenv("POLYCOM_ICON_PORT_ACTIVE") or os.getenv("POLYCOM_ICON_PORT") or "16976"
    return f"http://{url_host(local_ip)}:{port}{path}"


def build_push_xml_for_device(
    device, page_title, short_message, long_message, bg_color, icon_name,
    priority="Critical", *, image_token=None, image_size=None, message_info=None,
):
    icon_url = build_icon_url(device.get("ipv4"), icon_name)
    icon_html = ""
    if icon_url:
        safe_icon_url = saxutils.escape(icon_url, {'"': "&#34;"})
        icon_html = f'<img src="{safe_icon_url}" width="40" height="40" align="left"/>'
    image_html = ""
    if image_token:
        image_url = media_url(device.get("ipv4"), f"/image.bmp?token={quote(image_token, safe='', errors='replace')}")
        safe_image_url = saxutils.escape(image_url, {'"': "&#34;"})
        dimensions = ""
        if image_size:
            width, height = image_size
            scale = min(1, PHONE_DISPLAY_WIDTH / width, PHONE_DISPLAY_HEIGHT / height)
            dimensions = f' width="{max(1, round(width * scale))}" height="{max(1, round(height * scale))}"'
        image_html = f'<br/><img src="{safe_image_url}"{dimensions}/>'
    return _build_push_xml(
        page_title, short_message, long_message, bg_color, priority, icon_html, image_html, message_info=message_info,
    )


def push_to_device(device, xml_data, verify=False):
    ip = device.get("ipv4")
    username = device.get("username")
    password = device.get("password")
    if not ip or not username or not password:
        return False
    try:
        payload = xml_data.encode("utf-8")
        response = requests.post(
            f"https://{url_host(ip)}/push",
            data=payload,
            headers={"Content-Type": "application/xml"},
            auth=HTTPDigestAuth(username, password),
            timeout=5,
            verify=verify,
        )
        preview = (response.text or "")[:200].replace("\r", " ").replace("\n", " ")
        debug_log(f"PUSH {ip} content_type=application/xml bytes={len(payload)} status={response.status_code} body={preview}")
        if response.status_code != 200:
            error_log(f"PUSH {ip} rejected with HTTP {response.status_code}")
        return response.status_code == 200
    except requests.exceptions.RequestException as exc:
        error_log(f"PUSH {ip} failed error={type(exc).__name__}")
        return False


def push_text_parallel(jobs):
    threads = []
    for device, xml_data in jobs:
        thread = threading.Thread(target=push_to_device, args=(device, xml_data), daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()


def delayed_push_text(jobs, delay_seconds):
    if not jobs:
        return
    def worker():
        debug_log(f"delayed_push_text sleeping delay={delay_seconds} devices={[device.get('ipv4') for device, _ in jobs]}")
        time.sleep(delay_seconds)
        push_text_parallel(jobs)
    threading.Thread(target=worker, daemon=True).start()


def send_udp_packet(packet, ip, port, sock):
    try:
        sock.sendto(packet, (ip, port))
        return True
    except OSError as exc:
        debug_log(f"send_udp_packet failed ip={ip} port={port} error={exc}")
        return False


def _stream_sender(stream_id, sockets):
    with streams_lock:
        stream = active_streams.get(stream_id)
        if stream is None:
            return
        destinations = list(stream["destinations"])
        host_id = stream["host_id"]
        caller_id = stream["caller_id"]
        frame_ms = stream["frame_ms"]
    frame_interval = frame_ms / 1000.0
    frame_samples = audio_codec.RTP_CLOCK_RATE * frame_ms // 1000
    is_paging = frame_ms == PAGING_FRAME_MS
    paging_sockets = {}
    send_failures = {}

    def send_packet(packet, destination):
        ip, port = destination["ip"], destination["port"]
        sock = udp_sock
        if is_paging:
            if port not in paging_sockets:
                # Poly EA 70568 shows paging traffic using the configured port
                # at both ends. Share the port with multicast listeners.
                candidate = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                try:
                    configure_udp_socket(candidate)
                    candidate.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    candidate.bind(("", port))
                except OSError as exc:
                    candidate.close()
                    error_log(f"Group Paging could not bind UDP source port {port}: {exc}; using an ephemeral port")
                    candidate = udp_sock
                paging_sockets[port] = candidate
            sock = paging_sockets[port]
        sent = send_udp_packet(packet, ip, port, sock)
        if not sent:
            key = (ip, port)
            send_failures[key] = send_failures.get(key, 0) + 1
        return sent

    debug_log(
        f"stream_sender start stream={stream_id} "
        f"destinations={[(dest['id'], dest['ip'], dest['port'], dest['channel'], dest['codec']) for dest in destinations]}"
    )
    for _ in range(ALERT_PACKETS):
        with streams_lock:
            stream = active_streams.get(stream_id)
            if stream is None:
                return
            destinations = list(stream["destinations"])
        for destination in destinations:
            send_packet(
                build_alert_packet(destination["channel"], host_id, caller_id),
                destination,
            )
        time.sleep(ALERT_INTERVAL)
    if is_paging:
        time.sleep(PAGING_AUDIO_START_DELAY)
    previous_frames = {}
    sample_count = 0
    audio_packets = 0
    next_packet_time = time.perf_counter()
    while True:
        with streams_lock:
            stream = active_streams.get(stream_id)
            if stream is None:
                return
            queue_ref = stream["queue"]
            last_seen = stream["last_seen"]
            destinations = list(stream["destinations"])
            received_audio = stream.get("received_audio", False)
            pre_audio_until = stream.get("pre_audio_until", 0)
        try:
            frame_set = queue_ref.get(timeout=frame_interval)
        except queue.Empty:
            with streams_lock:
                stream = active_streams.get(stream_id)
                if stream is None:
                    return
                last_seen = stream["last_seen"]
                received_audio = stream.get("received_audio", False)
                pre_audio_until = stream.get("pre_audio_until", 0)
                if not received_audio and time.time() < pre_audio_until:
                    silence_frames = stream["audio_converter"].feed_silence()
                    for extra_frame_set in silence_frames[1:]:
                        stream["queue"].put(extra_frame_set)
                else:
                    silence_frames = []
            if not received_audio and time.time() < pre_audio_until:
                if not silence_frames:
                    continue
                frame_set = silence_frames[0]
            else:
                if time.time() - last_seen > STREAM_IDLE_TIMEOUT:
                    break
                continue
        if frame_set is None:
            break
        now = time.perf_counter()
        delay = next_packet_time - now
        if delay > 0:
            time.sleep(delay)
        elif -delay > frame_interval * 4:
            # Never dump a queued backlog at line speed. Reset the pacing
            # clock after a scheduling stall and continue in real time.
            next_packet_time = now
        sent = False
        for destination in destinations:
            codec = destination["codec"]
            frame = frame_set.get(codec)
            if frame is None:
                debug_log(
                    f"stream_sender missing codec frame stream={stream_id} "
                    f"destination={destination['id']} codec={codec}"
                )
                continue
            previous = previous_frames.get(destination["id"])
            timestamp = sample_count
            if is_paging:
                # Match the VVX Group Paging demo for the codecs it encodes.
                if previous is None and codec in (audio_codec.CODEC_G711MU, audio_codec.CODEC_G722):
                    previous = b"\x55" * len(frame)
                if codec == audio_codec.CODEC_G722:
                    timestamp = (sample_count * 2) & 0xFFFFFFFF
            packet = build_transmit_packet(
                destination["channel"],
                host_id,
                caller_id,
                timestamp,
                frame,
                previous,
                CODEC_TYPES[codec],
            )
            if send_packet(packet, destination):
                audio_packets += 1
            previous_frames[destination["id"]] = frame
            sent = True
        if sent:
            sample_count = (sample_count + frame_samples) % 4294967296
            next_packet_time += frame_interval
    time.sleep(PAGING_END_DELAY if is_paging else END_DELAY)
    for _ in range(END_PACKETS):
        for destination in destinations:
            send_packet(
                build_end_packet(destination["channel"], host_id, caller_id),
                destination,
            )
        time.sleep(ALERT_INTERVAL)
    with streams_lock:
        active_streams.pop(stream_id, None)
    if send_failures:
        error_log(f"Multicast UDP send failures stream={stream_id} targets={send_failures}")
    debug_log(f"stream_sender end stream={stream_id} audio_packets={audio_packets} input_audio={received_audio}")


def stream_sender(stream_id):
    try:
        with ExitStack() as sockets:
            _stream_sender(stream_id, sockets)
    except Exception as exc:
        error_log(
            f"stream_sender crashed stream={stream_id} "
            f"error={exc.__class__.__name__}: {exc}\n{traceback.format_exc()}"
        )
        with streams_lock:
            active_streams.pop(stream_id, None)


def ensure_stream(stream_id, message_name, multicast_targets, metadata=None):
    formats = {"pcm_s16le_48k_stereo": "pcm", "pcmu_8k_mono": "ulaw"}
    input_mode = formats.get((metadata or {}).get("internal_streaming_codec"))
    streams = {}
    for target in multicast_targets:
        streams.setdefault(target["frame_ms"], []).append(target)
    for frame_ms, targets in streams.items():
        _ensure_timed_stream((stream_id, frame_ms), message_name, targets, input_mode)


def _ensure_timed_stream(stream_id, message_name, multicast_targets, input_mode):
    _, frame_ms = stream_id
    with streams_lock:
        stream = active_streams.get(stream_id)
        if stream is not None:
            stream["last_seen"] = time.time()
            destinations = {target["id"]: target for target in stream["destinations"]}
            destinations.update({target["id"]: target for target in multicast_targets})
            stream["destinations"] = list(destinations.values())
            codecs = tuple(dict.fromkeys(target["codec"] for target in stream["destinations"]))
            if (
                not stream.get("received_audio")
                and stream["queue"].empty()
                and set(codecs) != set(stream["audio_converter"].codecs)
            ):
                stream["audio_converter"] = EndpointPcmToCodecs(
                    codecs, frame_ms=frame_ms, input_mode=stream["audio_converter"].input_mode
                )
            debug_log(f"ensure_stream existing stream={stream_id}")
            return stream
        seed_value = multicast_targets[0]["id"] if multicast_targets else message_name
        caller_id = normalize_caller_id(message_name or "OpenPaging")
        host_id = derive_host_id(seed_value)
        codecs = tuple(dict.fromkeys(target["codec"] for target in multicast_targets))
        stream = {
            "queue": queue.Queue(),
            "frame_ms": frame_ms,
            "audio_converter": EndpointPcmToCodecs(codecs, frame_ms=frame_ms, input_mode=input_mode),
            "last_seen": time.time(),
            "host_id": host_id,
            "caller_id": caller_id,
            "destinations": list(multicast_targets),
            "received_audio": False,
            "pre_audio_until": time.time() + PRE_AUDIO_GRACE_SECONDS,
        }
        active_streams[stream_id] = stream
    debug_log(
        f"ensure_stream created stream={stream_id} caller={message_name} "
        f"multicast_targets={[(dest['id'], dest['ip'], dest['port'], dest['channel'], dest['codec']) for dest in multicast_targets]}"
    )
    threading.Thread(target=stream_sender, args=(stream_id,), daemon=True).start()
    return stream


def handle_dispatch(action, stream_id, message_id, targets, metadata=None):
    normalized_targets = []
    for target in targets:
        token = str(target).strip()
        if token and token not in normalized_targets:
            normalized_targets.append(token)
    if not normalized_targets:
        if action == "prepare_audio":
            send_ready_signal("polycom", stream_id)
        return
    debug_log(f"handle_dispatch action={action} stream={stream_id} msg={message_id} targets={normalized_targets}")
    message = fetch_message(message_id)
    if not message:
        if action == "prepare_audio":
            send_ready_signal("polycom", stream_id)
        debug_log(f"message_not_found msg={message_id}")
        return
    target_info = parse_targets(normalized_targets)
    multicast_targets = fetch_multicast_targets(target_info)
    push_targets = [
        device
        for device in fetch_push_targets(target_info)
        if device.get("ipv4") and device.get("status") in ("Unchecked", "Online")
    ]
    msg_type = message.get("type", "text+audio")
    name = message.get("name", "")
    longmessage = message.get("longmessage", "")
    debug_log(
        f"multicast_targets={[(dest['id'], dest['ip'], dest['port'], dest['channel'], dest['codec']) for dest in multicast_targets]} "
        f"push_targets={[(device.get('ipv4'), device.get('status')) for device in push_targets]} "
        f"msg_type={msg_type}"
    )
    shortmessage = message.get("shortmessage", "") or ""
    color = message.get("color", "") or ""
    icon = message.get("icon", "") or ""
    image = message.get("image") or (metadata or {}).get("image")
    has_audio = is_audio_type(msg_type)
    if action == "prepare_audio":
        if has_audio and multicast_targets:
            ensure_stream(stream_id, name, multicast_targets, metadata)
        # Attachment conversion must not hold up the incoming audio stream.
        send_ready_signal("polycom", stream_id)
    if not is_text_type(msg_type):
        return
    attachment = (
        register_message_image(str(image).strip())
        if image and register_message_image and push_targets
        else None
    )
    image_token, width, height = attachment or (None, None, None)
    image_size = (width, height) if attachment else None
    message_info = load_push_message_info(message, metadata) if push_targets else None
    push_jobs = [
        (device, build_push_xml_for_device(
            device, name, shortmessage, longmessage, color, icon, image_token=image_token, image_size=image_size,
            message_info=message_info,
        ))
        for device in push_targets
    ]
    if push_jobs:
        if action == "prepare_audio" and has_audio:
            delayed_push_text(push_jobs, PUSH_AFTER_AUDIO_DELAY)
        else:
            push_text_parallel(push_jobs)


def handle_api(command_string):
    parts = str(command_string).strip().split()
    if len(parts) < 4:
        return
    handle_dispatch(parts[0], parts[2], parts[3], [parts[1]])


def receive_audio(chunk, stream_id):
    with streams_lock:
        for frame_ms in (PAGING_FRAME_MS, audio_codec.PTT_FRAME_MS):
            stream = active_streams.get((stream_id, frame_ms))
            if stream is None:
                continue
            stream["last_seen"] = time.time()
            stream["received_audio"] = True
            for frame in stream["audio_converter"].feed(chunk):
                stream["queue"].put(frame)


def end_stream(stream_id):
    with streams_lock:
        for frame_ms in (PAGING_FRAME_MS, audio_codec.PTT_FRAME_MS):
            stream = active_streams.get((stream_id, frame_ms))
            if stream is None:
                continue
            stream["last_seen"] = 0
            for frame in stream["audio_converter"].flush():
                stream["queue"].put(frame)
            stream["queue"].put(None)
