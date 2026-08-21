
import os
import importlib.util
import ipaddress
import queue
import random
import socket
import struct
import threading
import time
import traceback
import urllib3
import xml.sax.saxutils as saxutils
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import pymysql
import requests
from dotenv import load_dotenv
from requests.auth import HTTPDigestAuth
from active_broadcast_store import fetch_active_broadcast
from broadcasts import legacy_type
from endpoints import MODULE_LOG_DIR, connect_endpoint_ipc

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = Path(__file__).resolve().parent


def _load_audio_codec():
    module_path = BASE_DIR / "audio_codec.py"
    spec = importlib.util.spec_from_file_location(f"{__name__}_audio_codec", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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

FRAME_SIZE = audio_codec.RTP_SAMPLES_PER_FRAME
FRAME_INTERVAL = audio_codec.PTT_FRAME_MS / 1000.0
ALERT_PACKETS = 31
END_PACKETS = 12
ALERT_INTERVAL = 0.03
END_DELAY = 0.05
STREAM_IDLE_TIMEOUT = 3.0
CALLER_ID_MAX = 13
CODEC_G711U = 0x00
CODEC_G722 = 0x09
CODEC_G726QI = 0xFD
DEFAULT_PTT_CODEC = audio_codec.DEFAULT_CODEC
CODEC_TYPES = {
    audio_codec.CODEC_G711MU: CODEC_G711U,
    audio_codec.CODEC_G722: CODEC_G722,
    audio_codec.CODEC_G726QI: CODEC_G726QI,
}
PUSH_AFTER_AUDIO_DELAY = float(os.getenv("POLYCOM_PUSH_AFTER_AUDIO_DELAY", "0.6"))
PRE_AUDIO_GRACE_SECONDS = 6.0

active_streams = {}
streams_lock = threading.Lock()
column_cache = {}
column_cache_lock = threading.Lock()
udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
udp_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
try:
    udp_sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
except OSError:
    pass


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
            cur.execute("SELECT name, shortmessage, longmessage, type, color, icon FROM messages WHERE messageid=%s", (message_id,))
            row = cur.fetchone()
            if row:
                row["type"] = legacy_type(row.get("type"))
            return row
    finally:
        conn.close()


def parse_targets(targets):
    target_info = {
        "ptt_ids": [],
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
        if lowered.startswith("ptt-"):
            value = token[4:].strip()
            if value and value not in target_info["ptt_ids"]:
                target_info["ptt_ids"].append(value)
            continue
        if lowered.startswith("push-"):
            value = token[5:].strip()
            if value and value not in target_info["push_ips"]:
                target_info["push_ips"].append(value)
    return target_info


def fetch_ptt_targets(target_info):
    conn = db()
    try:
        with conn.cursor() as cur:
            if target_info["all"]:
                cur.execute(
                    "SELECT id AS endpoint_id, ip, port, `group`, name, codec "
                    "FROM `endpoints-output-polycom-ptt` "
                    "WHERE ip IS NOT NULL AND ip <> '' AND port IS NOT NULL AND `group` IS NOT NULL"
                )
                rows = cur.fetchall()
            elif target_info["ptt_ids"]:
                placeholders = ",".join(["%s"] * len(target_info["ptt_ids"]))
                cur.execute(
                    f"SELECT id AS endpoint_id, ip, port, `group`, name, codec "
                    f"FROM `endpoints-output-polycom-ptt` "
                    f"WHERE id IN ({placeholders})",
                    tuple(target_info["ptt_ids"]),
                )
                rows = cur.fetchall()
            else:
                rows = []
    finally:
        conn.close()
    targets = []
    for row in rows:
        ip = row.get("ip")
        port = row.get("port")
        channel = row.get("group")
        if ip is None or port is None or channel is None:
            continue
        try:
            targets.append(
                {
                    "id": str(row.get("endpoint_id")),
                    "ip": str(ip),
                    "port": int(port),
                    "channel": int(channel),
                    "name": row.get("name") or "",
                    "codec": normalize_codec(row.get("codec") or DEFAULT_PTT_CODEC),
                }
            )
        except (TypeError, ValueError):
            continue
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


def build_direct_push_xml(page_title, short_message, long_message, bg_color, priority="Critical"):
    safe_title = saxutils.escape("" if page_title is None else str(page_title))
    safe_short = saxutils.escape("" if short_message is None else str(short_message))
    safe_long = saxutils.escape("" if long_message is None else str(long_message)).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
    safe_priority = saxutils.escape("" if priority is None else str(priority))
    hex_color = parse_hex_color(bg_color)
    text_color = pick_text_color(hex_color)
    return (
        "<PolycomIPPhone>"
        f"<Data priority=\"{safe_priority}\">"
        f"<title>{safe_title}</title>"
        f"<body bgcolor=\"#{hex_color}\" text=\"{text_color}\">"
        f"<h1>{safe_short}</h1>{safe_long}"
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
    local_ip = local_ip_for_target(device_ip)
    port = os.getenv("POLYCOM_ICON_PORT_ACTIVE") or os.getenv("POLYCOM_ICON_PORT") or "16976"
    return f"http://{url_host(local_ip)}:{port}/icon?name={quote(str(icon_name))}"


def build_push_xml_for_device(device, page_title, short_message, long_message, bg_color, icon_name, priority="Critical"):
    safe_title = saxutils.escape("" if page_title is None else str(page_title))
    safe_short = saxutils.escape("" if short_message is None else str(short_message))
    safe_long = saxutils.escape("" if long_message is None else str(long_message)).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
    safe_priority = saxutils.escape("" if priority is None else str(priority))
    hex_color = parse_hex_color(bg_color)
    text_color = pick_text_color(hex_color)
    icon_url = build_icon_url(device.get("ipv4"), icon_name)
    icon_html = ""
    if icon_url:
        safe_icon_url = saxutils.escape(icon_url, {'"': "&quot;"})
        icon_html = f"<img src=\"{safe_icon_url}\" width=\"40\" height=\"40\" align=\"left\"/>"
    return (
        "<PolycomIPPhone>"
        f"<Data priority=\"{safe_priority}\">"
        f"<title>{safe_title}</title>"
        f"<body bgcolor=\"#{hex_color}\" text=\"{text_color}\">"
        f"{icon_html}<h1>{safe_short}</h1>{safe_long}"
        "</body>"
        "</Data>"
        "</PolycomIPPhone>"
    )


def push_to_device(device, xml_data, verify=False):
    ip = device.get("ipv4")
    username = device.get("username")
    password = device.get("password")
    if not ip or not username or not password:
        return False
    try:
        response = requests.post(
            f"https://{url_host(ip)}/push",
            data=xml_data.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
            auth=HTTPDigestAuth(username, password),
            timeout=5,
            verify=verify,
        )
        preview = (response.text or "")[:200].replace("\r", " ").replace("\n", " ")
        debug_log(f"PUSH {ip} status={response.status_code} body={preview}")
        return response.status_code == 200
    except requests.exceptions.RequestException as exc:
        debug_log(f"PUSH {ip} failed error={exc}")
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


def send_udp_packet(packet, ip, port):
    try:
        udp_sock.sendto(packet, (ip, port))
    except OSError as exc:
        debug_log(f"send_udp_packet failed ip={ip} port={port} error={exc}")


def _stream_sender(stream_id):
    with streams_lock:
        stream = active_streams.get(stream_id)
        if stream is None:
            return
        destinations = list(stream["destinations"])
        host_id = stream["host_id"]
        caller_id = stream["caller_id"]
        audio_queue = stream["queue"]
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
            send_udp_packet(
                build_alert_packet(destination["channel"], host_id, caller_id),
                destination["ip"],
                destination["port"],
            )
        time.sleep(ALERT_INTERVAL)
    previous_frames = {}
    sample_count = 0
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
            frame_set = queue_ref.get(timeout=FRAME_INTERVAL)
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
        elif -delay > FRAME_INTERVAL * 4:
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
            packet = build_transmit_packet(
                destination["channel"],
                host_id,
                caller_id,
                sample_count,
                frame,
                previous_frames.get(codec),
                CODEC_TYPES[codec],
            )
            send_udp_packet(packet, destination["ip"], destination["port"])
            previous_frames[codec] = frame
            sent = True
        if sent:
            sample_count = (sample_count + FRAME_SIZE) % 4294967296
            next_packet_time += FRAME_INTERVAL
    time.sleep(END_DELAY)
    for _ in range(END_PACKETS):
        for destination in destinations:
            send_udp_packet(
                build_end_packet(destination["channel"], host_id, caller_id),
                destination["ip"],
                destination["port"],
            )
        time.sleep(ALERT_INTERVAL)
    with streams_lock:
        active_streams.pop(stream_id, None)
    debug_log(f"stream_sender end stream={stream_id} sample_count={sample_count}")


def stream_sender(stream_id):
    try:
        _stream_sender(stream_id)
    except Exception as exc:
        error_log(
            f"stream_sender crashed stream={stream_id} "
            f"error={exc.__class__.__name__}: {exc}\n{traceback.format_exc()}"
        )
        with streams_lock:
            active_streams.pop(stream_id, None)


def ensure_stream(stream_id, message_name, ptt_targets):
    with streams_lock:
        stream = active_streams.get(stream_id)
        if stream is not None:
            stream["last_seen"] = time.time()
            destinations = {target["id"]: target for target in stream["destinations"]}
            destinations.update({target["id"]: target for target in ptt_targets})
            stream["destinations"] = list(destinations.values())
            codecs = tuple(dict.fromkeys(target["codec"] for target in stream["destinations"]))
            if (
                not stream.get("received_audio")
                and stream["queue"].empty()
                and set(codecs) != set(stream["audio_converter"].codecs)
            ):
                stream["audio_converter"] = EndpointPcmToCodecs(codecs)
            debug_log(f"ensure_stream existing stream={stream_id}")
            return stream
        seed_value = ptt_targets[0]["id"] if ptt_targets else message_name
        caller_id = normalize_caller_id(message_name or "OpenPaging")
        host_id = derive_host_id(seed_value)
        codecs = tuple(dict.fromkeys(target["codec"] for target in ptt_targets))
        stream = {
            "queue": queue.Queue(),
            "audio_converter": EndpointPcmToCodecs(codecs),
            "last_seen": time.time(),
            "host_id": host_id,
            "caller_id": caller_id,
            "destinations": list(ptt_targets),
            "received_audio": False,
            "pre_audio_until": time.time() + PRE_AUDIO_GRACE_SECONDS,
        }
        active_streams[stream_id] = stream
    debug_log(
        f"ensure_stream created stream={stream_id} caller={message_name} "
        f"ptt_targets={[(dest['id'], dest['ip'], dest['port'], dest['channel'], dest['codec']) for dest in ptt_targets]}"
    )
    threading.Thread(target=stream_sender, args=(stream_id,), daemon=True).start()
    return stream


def handle_dispatch(action, stream_id, message_id, targets):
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
    ptt_targets = fetch_ptt_targets(target_info)
    push_targets = [
        device
        for device in fetch_push_targets(target_info)
        if device.get("ipv4") and device.get("status") in ("Unchecked", "Online")
    ]
    msg_type = message.get("type", "text+audio")
    name = message.get("name", "")
    longmessage = message.get("longmessage", "")
    debug_log(
        f"ptt_targets={[(dest['id'], dest['ip'], dest['port'], dest['channel'], dest['codec']) for dest in ptt_targets]} "
        f"push_targets={[(device.get('ipv4'), device.get('status')) for device in push_targets]} "
        f"msg_type={msg_type}"
    )
    shortmessage = message.get("shortmessage", "") or ""
    color = message.get("color", "") or ""
    icon = message.get("icon", "") or ""
    push_jobs = []
    for device in push_targets:
        push_jobs.append((device, build_push_xml_for_device(device, name, shortmessage, longmessage, color, icon)))
    if msg_type == "text" and push_jobs:
        push_text_parallel(push_jobs)
    elif msg_type == "text+audio" and action != "prepare_audio" and push_jobs:
        push_text_parallel(push_jobs)
    if msg_type not in ("audio", "text+audio"):
        if action == "prepare_audio":
            send_ready_signal("polycom", stream_id)
        return
    if action == "prepare_audio":
        if ptt_targets:
            ensure_stream(stream_id, name, ptt_targets)
        if msg_type == "text+audio" and push_jobs:
            delayed_push_text(push_jobs, PUSH_AFTER_AUDIO_DELAY)
        send_ready_signal("polycom", stream_id)


def handle_api(command_string):
    parts = str(command_string).strip().split()
    if len(parts) < 4:
        return
    handle_dispatch(parts[0], parts[2], parts[3], [parts[1]])


def receive_audio(chunk, stream_id):
    with streams_lock:
        stream = active_streams.get(stream_id)
        if stream is None:
            debug_log(f"receive_audio missing_stream stream={stream_id} bytes={len(chunk)}")
            return
        stream["last_seen"] = time.time()
        stream["received_audio"] = True
        queue_ref = stream["queue"]
        frames = stream["audio_converter"].feed(chunk)
    for frame in frames:
        queue_ref.put(frame)
    debug_log(f"receive_audio stream={stream_id} bytes={len(chunk)}")


def end_stream(stream_id):
    with streams_lock:
        stream = active_streams.get(stream_id)
        if stream is None:
            debug_log(f"end_stream missing stream={stream_id}")
            return
        stream["last_seen"] = 0
        queue_ref = stream["queue"]
        frames = stream["audio_converter"].flush()
    for frame in frames:
        queue_ref.put(frame)
    queue_ref.put(None)
    debug_log(f"end_stream stream={stream_id}")
