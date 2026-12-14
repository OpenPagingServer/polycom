
import os
import sys
import time
import threading
import subprocess
import importlib.util
import requests
import pymysql
from dotenv import load_dotenv
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def load_message_send():
    module_name = "polycom_message_send_runtime"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    module_path = BASE_DIR / "message_send.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


message_send = load_message_send()


def load_page_handler():
    module_path = BASE_DIR / "page_handler.py"
    spec = importlib.util.spec_from_file_location("polycom_page_handler", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


page_handler = load_page_handler()


def load_icon_server():
    module_path = BASE_DIR / "icon_server.py"
    spec = importlib.util.spec_from_file_location("polycom_icon_server", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


icon_server = load_icon_server()
message_send.register_message_image = icon_server.register_message_image

ENV_PATH = BASE_DIR.parent.parent / ".env"
load_dotenv(ENV_PATH)

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")

core = None
running = False
thread = None
INTERVAL = 60
schema_ready = False
schema_lock = threading.Lock()

def init(core_obj):
    global core, running, thread
    core = core_obj
    running = True
    ensure_database_schema()
    try:
        icon_port = icon_server.start()
        log(f"polycom icon server started port={icon_port}")
        if hasattr(message_send, "debug_log"):
            message_send.debug_log(f"icon_server started port={icon_port}")
    except Exception as exc:
        log(f"polycom icon server error: {exc}")
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()

def log(msg):
    if core and hasattr(core, "log"):
        core.log(msg)
    else:
        print(msg)

def db():
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
    )


def split_sql_statements(sql):
    statements = []
    current = []
    quote = None
    escape = False
    for char in sql:
        current.append(char)
        if quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"', "`"):
            quote = char
            continue
        if char == ";":
            statement = "".join(current).strip()
            if statement:
                statements.append(statement[:-1].strip())
            current = []
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


def table_column_defs(cur, table):
    cur.execute(f"SHOW COLUMNS FROM `{table}`")
    return {row["Field"]: row for row in cur.fetchall()}


def enum_values_from_type(column_type):
    import re
    return re.findall(r"'((?:[^'\\\\]|\\\\.)*)'", str(column_type or ""))


def ensure_enum_column(
    cur,
    table,
    column,
    values,
    default,
    migrate_existing_on_default_change=False,
):
    definitions = table_column_defs(cur, table)
    column_def = definitions.get(column)
    if column_def is None:
        enum_sql = ",".join(f"'{value}'" for value in values)
        cur.execute(
            f"ALTER TABLE `{table}` ADD COLUMN `{column}` ENUM({enum_sql}) NOT NULL DEFAULT %s",
            (default,),
        )
        return

    placeholders = ",".join(["%s"] * len(values))
    cur.execute(
        f"UPDATE `{table}` SET `{column}`=%s "
        f"WHERE `{column}` IS NULL OR `{column}` NOT IN ({placeholders})",
        tuple([default, *values]),
    )
    current_values = enum_values_from_type(column_def.get("Type", ""))
    default_changed = str(column_def.get("Default")) != str(default)
    if migrate_existing_on_default_change and default_changed:
        # Change legacy rows once, before installing the new database default.
        # Future explicit non-default selections are preserved because this no
        # longer runs after the column default matches.
        cur.execute(
            f"UPDATE `{table}` SET `{column}`=%s",
            (default,),
        )
    if current_values == list(values) and not default_changed:
        return
    enum_sql = ",".join(f"'{value}'" for value in values)
    cur.execute(
        f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` ENUM({enum_sql}) NOT NULL DEFAULT %s",
        (default,),
    )


def column_definition(definitions, name):
    wanted = str(name).lower()
    for key, value in definitions.items():
        if str(key).lower() == wanted:
            return value
    return None


def database_integer(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def ensure_ptt_identity_column(cur):
    table = "endpoints-output-polycom-ptt"
    definitions = table_column_defs(cur, table)
    id_column = column_definition(definitions, "id")
    if id_column is None:
        cur.execute(
            f"ALTER TABLE `{table}` ADD COLUMN `id` "
            "INT NOT NULL AUTO_INCREMENT UNIQUE FIRST"
        )
        return
    id_type = str(id_column.get("Type", "")).lower()
    if (
        id_type.startswith("int")
        and str(id_column.get("Null", "")).upper() == "NO"
        and str(id_column.get("Key", "")).upper() in {"PRI", "UNI"}
        and "auto_increment" in str(id_column.get("Extra", "")).lower()
    ):
        return

    cur.execute(
        f"SELECT COALESCE(MAX(CASE WHEN `id` > 0 THEN `id` ELSE 0 END),0) AS max_id "
        f"FROM `{table}`"
    )
    next_id = database_integer((cur.fetchone() or {}).get("max_id"), 0)

    while True:
        next_id += 1
        updated = cur.execute(
            f"UPDATE `{table}` SET `id`=%s "
            "WHERE `id` IS NULL OR `id` < 1 LIMIT 1",
            (next_id,),
        )
        if not updated:
            next_id -= 1
            break

    cur.execute(
        f"SELECT `id`, COUNT(*) AS row_count FROM `{table}` "
        "GROUP BY `id` HAVING COUNT(*) > 1"
    )
    for duplicate in cur.fetchall():
        duplicate_id = duplicate.get("id")
        duplicate_count = database_integer(duplicate.get("row_count"), 1)
        for _ in range(max(0, duplicate_count - 1)):
            next_id += 1
            cur.execute(
                f"UPDATE `{table}` SET `id`=%s WHERE `id`=%s LIMIT 1",
                (next_id, duplicate_id),
            )

    cur.execute(f"SHOW INDEX FROM `{table}`")
    has_unique_id = any(
        str(row.get("Column_name", "")).lower() == "id"
        and database_integer(row.get("Non_unique"), 1) == 0
        for row in cur.fetchall()
    )
    if not has_unique_id:
        cur.execute(
            f"ALTER TABLE `{table}` ADD UNIQUE INDEX `polycom_ptt_endpoint_id_uq` (`id`)"
        )
    if (
        not id_type.startswith("int")
        or str(id_column.get("Null", "")).upper() != "NO"
        or "auto_increment" not in str(id_column.get("Extra", "")).lower()
    ):
        cur.execute(
            f"ALTER TABLE `{table}` MODIFY COLUMN `id` INT NOT NULL AUTO_INCREMENT"
        )


def ensure_polycom_endpoint_schema(cur):
    ensure_ptt_identity_column(cur)
    definitions = table_column_defs(cur, "endpoints-output-polycom-push")
    push_address = definitions.get("ipv4")
    if push_address and str(push_address.get("Type", "")).lower() != "varchar(255)":
        cur.execute(
            "ALTER TABLE `endpoints-output-polycom-push` MODIFY COLUMN `ipv4` "
            "VARCHAR(255) CHARACTER SET ascii COLLATE ascii_general_ci NOT NULL"
        )
    ensure_enum_column(
        cur,
        "endpoints-output-polycom-push",
        "status",
        ("New", "Unchecked", "Offline", "Online"),
        "Unchecked",
    )
    ensure_enum_column(
        cur,
        "endpoints-output-polycom-ptt",
        "codec",
        ("G.711Mu", "G.726QI", "G.722"),
        "G.722",
        migrate_existing_on_default_change=True,
    )


def ensure_database_schema():
    global schema_ready
    if schema_ready:
        return
    with schema_lock:
        if schema_ready:
            return
        schema_path = BASE_DIR / "install.sql"
        if not schema_path.exists():
            log(f"polycom schema file missing: {schema_path}")
            return
        statements = split_sql_statements(schema_path.read_text(encoding="utf-8"))
        if not statements:
            return
        conn = db()
        try:
            with conn.cursor() as cur:
                for statement in statements:
                    cur.execute(statement)
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                ensure_polycom_endpoint_schema(cur)
            conn.commit()
            schema_ready = True
            log(f"polycom database schema checked statements={len(statements)}")
        finally:
            conn.close()


def fetch_endpoints():
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ipv4, status FROM `endpoints-output-polycom-push`")
            return cur.fetchall()
    finally:
        conn.close()

def update_status(ipv4, status):
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE `endpoints-output-polycom-push` SET status=%s WHERE ipv4=%s",
                (status, ipv4),
            )
        conn.commit()
    finally:
        conn.close()


def get_endpoint_status():
    ensure_database_schema()
    endpoints = []
    conn = db()
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cur:
            for mode, (table, _) in message_send.MULTICAST_MODES.items():
                label = "Group Paging" if mode == "paging" else "PTT Group"
                try:
                    cur.execute(
                        "SELECT id AS endpoint_id, name, ip, port, `group`, codec "
                        f"FROM `{table}` "
                        "ORDER BY name ASC, id ASC"
                    )
                    for row in cur.fetchall():
                        endpoint_id = row.get("endpoint_id")
                        endpoints.append(
                            {
                                "id": f"{mode}-{endpoint_id}",
                                "name": row.get("name") or f"{label} {endpoint_id}",
                                "address": row.get("ip") or "",
                                "model": "Polycom",
                                "status": "Configured",
                                "type": label,
                                "codec": row.get("codec") or "G.722",
                                "direction": "Output",
                                "bell_capable": True,
                                "capabilities": ["bells"],
                            }
                        )
                except pymysql.MySQLError as exc:
                    log(f"polycom {mode} endpoint status error: {exc}")

            try:
                cur.execute(
                    "SELECT ipv4, status, username "
                    "FROM `endpoints-output-polycom-push` "
                    "ORDER BY ipv4 ASC"
                )
                for row in cur.fetchall():
                    endpoints.append(
                        {
                            "id": f"push-{row.get('ipv4')}",
                            "name": row.get("username") or row.get("ipv4") or "Polycom Push",
                            "address": row.get("ipv4") or "",
                            "model": "Polycom",
                            "status": row.get("status") or "Unknown",
                            "type": "Polycom Push Endpoint",
                            "direction": "Output",
                            "bell_capable": True,
                            "capabilities": ["bells"],
                        }
                    )
            except pymysql.MySQLError as exc:
                log(f"polycom push endpoint status error: {exc}")
    finally:
        conn.close()
    return {
        "module": "polycom",
        "display_name": "Polycom",
        "endpoints": endpoints,
    }


def ping_phone(ip):
    if not ip:
        return "Offline"

    if os.name == "nt":
        cmd = ["ping", "-n", "1", "-w", "1000", ip]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return "Online" if result.returncode == 0 else "Offline"
    except Exception:
        return "Offline"

def loop():
    while running:
        try:
            endpoints = fetch_endpoints()
            for ip, status in endpoints:
                if status == "Unchecked":
                    continue

                result = ping_phone(ip)
                if result != status:
                    update_status(ip, result)
                    log(f"{ip} -> {result}")
        except Exception as e:
            log(f"polycom error: {e}")

        time.sleep(INTERVAL)

def shutdown():
    global running
    running = False
    try:
        icon_server.stop()
    except Exception:
        pass

def api_endpoint(command_string):
    message_send.handle_api(command_string)

def handle_dispatch(action, stream_id, msg_id, targets, metadata=None):
    if action == "prepare_livepage":
        page_handler.handle_dispatch(action, stream_id, msg_id, targets, metadata)
        return
    message_send.handle_dispatch(action, stream_id, msg_id, targets, metadata)

def receive_audio(chunk, stream_id):
    message_send.receive_audio(chunk, stream_id)

def end_stream(stream_id):
    message_send.end_stream(stream_id)
