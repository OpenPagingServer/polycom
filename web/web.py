import html
import ipaddress


PUSH_TABLE = "endpoints-output-polycom-push"
SETTINGS_TABLE = "endpoints-modulesettings-polycom"
MESSAGE_INFO_OPTIONS = {
    "messageinfo-enabled": "Message Info Enabled",
    "messageinfo-showsender": "Show Sender on Info Page",
    "messageinfo-productname": "Show Product Name on Info Page",
}
PTT_TABLE = "endpoints-output-polycom-ptt"
MULTICAST_TABLES = {"ptt": PTT_TABLE, "paging": "endpoints-output-polycom-paging"}
GROUP_LABELS = {"ptt": "PTT Channel", "paging": "Paging Group"}
DEFAULT_PTT_CODEC = "G.722"
PTT_CODECS = ("G.711Mu", "G.726QI", "G.722")
NULL_LIKE_VALUES = ("", "none", "null", "undefined")


def h(value):
    return html.escape("" if value is None else str(value), quote=True)


def normalize_push_address(value):
    address = str(value or "").strip()
    if address.startswith("[") and address.endswith("]"):
        address = address[1:-1].strip()
    if not address:
        raise ValueError("Hostname or IP address is required.")
    if len(address) > 253:
        raise ValueError("Hostname or IP address must be 253 characters or fewer.")
    if any(char.isspace() or char in "/?#@" for char in address):
        raise ValueError("Enter a hostname or IP address without a scheme, port, or path.")
    try:
        return str(ipaddress.ip_address(address))
    except ValueError:
        try:
            ascii_address = address.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValueError("Enter a valid hostname or IP address.") from exc
        labels = ascii_address.rstrip(".").split(".")
        if not labels or any(not label or len(label) > 63 for label in labels):
            raise ValueError("Enter a valid hostname or IP address.")
        if any(label.startswith("-") or label.endswith("-") for label in labels):
            raise ValueError("Enter a valid hostname or IP address.")
        if any(not all(char.isalnum() or char == "-" for char in label) for label in labels):
            raise ValueError("Enter a valid hostname or IP address.")
        return ascii_address


def normalize_ptt_codec(value):
    codec = str(value or DEFAULT_PTT_CODEC).strip()
    if codec not in PTT_CODECS:
        raise ValueError("Codec must be G.711Mu, G.726QI, or G.722.")
    return codec


def codec_select(selected):
    current = normalize_ptt_codec(selected)
    options = "".join(
        f"<option value='{h(codec)}'{' selected' if codec == current else ''}>{h(codec)}</option>"
        for codec in PTT_CODECS
    )
    return f"<select class='control' name='codec' required>{options}</select>"


def forms():
    return {
        "push": {
            "label": "Polycom Push",
            "description": "Send visual messages a Polycom Push Messages.",
        },
        "ptt": {
            "label": "Polycom PTT",
            "description": "Polycom multicast push-to-talk channel.",
            "advanced": True,
        },
        "paging": {
            "label": "Polycom Group Paging",
            "description": "Send audio using the Polycom multicast paging protocol",
        },
    }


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


def ensure_ptt_identity(cur):
    cur.execute(f"SHOW COLUMNS FROM `{PTT_TABLE}`")
    definitions = {row.get("Field"): row for row in cur.fetchall()}
    id_column = column_definition(definitions, "id")
    if id_column is None:
        cur.execute(
            f"ALTER TABLE `{PTT_TABLE}` ADD COLUMN `id` "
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
        f"FROM `{PTT_TABLE}`"
    )
    next_id = database_integer((cur.fetchone() or {}).get("max_id"), 0)

    while True:
        next_id += 1
        updated = cur.execute(
            f"UPDATE `{PTT_TABLE}` SET `id`=%s "
            "WHERE `id` IS NULL OR `id` < 1 LIMIT 1",
            (next_id,),
        )
        if not updated:
            next_id -= 1
            break

    cur.execute(
        f"SELECT `id`, COUNT(*) AS row_count FROM `{PTT_TABLE}` "
        "GROUP BY `id` HAVING COUNT(*) > 1"
    )
    for duplicate in cur.fetchall():
        duplicate_id = duplicate.get("id")
        duplicate_count = database_integer(duplicate.get("row_count"), 1)
        for _ in range(max(0, duplicate_count - 1)):
            next_id += 1
            cur.execute(
                f"UPDATE `{PTT_TABLE}` SET `id`=%s WHERE `id`=%s LIMIT 1",
                (next_id, duplicate_id),
            )

    cur.execute(f"SHOW INDEX FROM `{PTT_TABLE}`")
    has_unique_id = any(
        str(row.get("Column_name", "")).lower() == "id"
        and database_integer(row.get("Non_unique"), 1) == 0
        for row in cur.fetchall()
    )
    if not has_unique_id:
        cur.execute(
            f"ALTER TABLE `{PTT_TABLE}` ADD UNIQUE INDEX `polycom_ptt_endpoint_id_uq` (`id`)"
        )
    if (
        not id_type.startswith("int")
        or str(id_column.get("Null", "")).upper() != "NO"
        or "auto_increment" not in str(id_column.get("Extra", "")).lower()
    ):
        cur.execute(
            f"ALTER TABLE `{PTT_TABLE}` MODIFY COLUMN `id` INT NOT NULL AUTO_INCREMENT"
        )


def ensure_schema(conn_factory):
    conn = conn_factory()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{PUSH_TABLE}` ("
                "`ipv4` VARCHAR(255) CHARACTER SET ascii COLLATE ascii_general_ci NOT NULL, "
                "`status` VARCHAR(32) NOT NULL DEFAULT 'Unchecked', "
                "`username` VARCHAR(255) NOT NULL DEFAULT '', "
                "`password` VARCHAR(255) NOT NULL DEFAULT '', "
                "PRIMARY KEY (`ipv4`), KEY `status_idx` (`status`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            for table in MULTICAST_TABLES.values():
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS `{table}` ("
                    "`id` INT NOT NULL AUTO_INCREMENT, "
                    "`name` VARCHAR(100) NOT NULL DEFAULT '', "
                    "`ip` VARCHAR(45) NOT NULL DEFAULT '', "
                    "`port` INT NOT NULL DEFAULT 0, "
                    "`group` INT NOT NULL DEFAULT 1, "
                    "`codec` ENUM('G.711Mu','G.726QI','G.722') NOT NULL DEFAULT 'G.722', "
                    "PRIMARY KEY (`id`)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
                )
            ensure_ptt_identity(cur)
            cur.execute(f"SHOW COLUMNS FROM `{PUSH_TABLE}` LIKE 'ipv4'")
            push_address_column = cur.fetchone()
            push_address_type = str((push_address_column or {}).get("Type", "")).lower()
            if push_address_type != "varchar(255)":
                cur.execute(
                    f"ALTER TABLE `{PUSH_TABLE}` MODIFY COLUMN `ipv4` "
                    "VARCHAR(255) CHARACTER SET ascii COLLATE ascii_general_ci NOT NULL"
                )
            cur.execute(f"SHOW COLUMNS FROM `{PTT_TABLE}` LIKE 'codec'")
            codec_column = cur.fetchone()
            if not codec_column:
                cur.execute(
                    f"ALTER TABLE `{PTT_TABLE}` ADD COLUMN `codec` "
                    "ENUM('G.711Mu','G.726QI','G.722') NOT NULL DEFAULT 'G.722' AFTER `group`"
                )
                codec_column = {"Type": "", "Default": ""}
            cur.execute(
                f"UPDATE `{PTT_TABLE}` SET `codec`=%s "
                "WHERE `codec` IS NULL OR `codec` NOT IN (%s,%s,%s)",
                (DEFAULT_PTT_CODEC, *PTT_CODECS),
            )
            default_changed = (
                str(codec_column.get("Default", "")) != DEFAULT_PTT_CODEC
            )
            if default_changed:
                # One-time upgrade: once the column default is G.722, later
                # explicit selections of G.711Mu or G.726QI remain untouched.
                cur.execute(
                    f"UPDATE `{PTT_TABLE}` SET `codec`=%s",
                    (DEFAULT_PTT_CODEC,),
                )
            if (
                str(codec_column.get("Type", "")).lower()
                != "enum('g.711mu','g.726qi','g.722')"
                or default_changed
            ):
                cur.execute(
                    f"ALTER TABLE `{PTT_TABLE}` MODIFY COLUMN `codec` "
                    "ENUM('G.711Mu','G.726QI','G.722') NOT NULL DEFAULT 'G.722'"
                )
        conn.commit()
    finally:
        conn.close()


def query_one(conn_factory, sql, params=()):
    conn = conn_factory()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()
    finally:
        conn.close()


def execute(conn_factory, sql, params=()):
    conn = conn_factory()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def module_body(content):
    return (
        "<style>:root{--accent:#b54708;--accent-text:#fff;accent-color:var(--accent)}"
        "body{font-family:Tahoma,sans-serif;margin:0;padding:18px;color:#202124;background:#fff}.grid{display:grid;gap:12px}.row{display:grid;gap:6px}"
        "label{font-weight:500}.check{display:flex;align-items:center;gap:8px;font-weight:400}"
        ".control{padding:10px;border:1px solid #ddd;border-radius:4px;font:inherit}.button,button{background:var(--accent);color:var(--accent-text);border:0;border-radius:4px;padding:10px 14px;font:inherit;cursor:pointer}"
        ":focus-visible{outline:2px solid var(--accent);outline-offset:2px}"
        ".success{background:#e8f5e9;border:1px solid #a5d6a7;color:#1b5e20;padding:10px;border-radius:6px;margin-bottom:12px}"
        ".error{background:#ffebee;border:1px solid #ef9a9a;color:#b71c1c;padding:10px;border-radius:6px;margin-bottom:12px}"
        ".warn{background:#fff8e1;border:1px solid #ffe082;color:#5d4037;padding:12px;border-radius:6px;margin-bottom:12px}.meta{color:#5f6368;margin:0 0 14px}"
        "@media(prefers-color-scheme:dark){:root{--accent:#ff9a4d;--accent-text:#000}body{background:#1e1e1e;color:#e0e0e0}.control{background:#171717;border-color:#333;color:#eee}.meta{color:#aaa}.warn{background:#352b10;border-color:#66511a;color:#ffe2a8}}</style>"
        + content
    )


def alert(message, error):
    out = ""
    if message:
        out += f'<div class="success">{h(message)}</div>'
    if error:
        out += f'<div class="error">{h(error)}</div>'
    return out


def render_settings(request, conn_factory, page, user):
    values = dict.fromkeys(MESSAGE_INFO_OPTIONS, "1")
    message = error = ""
    conn = conn_factory()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SETTINGS_TABLE}` ("
                "`parameter` VARCHAR(64) NOT NULL PRIMARY KEY, `value` VARCHAR(255) NOT NULL DEFAULT ''"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            cur.execute(f"SELECT parameter, value FROM `{SETTINGS_TABLE}`")
            for row in cur.fetchall():
                if row["parameter"] in values:
                    values[row["parameter"]] = row["value"]
            if request.method == "POST":
                enabled = request.form.get("messageinfo-enabled") == "1"
                submitted = {
                    key: "1" if enabled and request.form.get(key) == "1" else "0"
                    for key in MESSAGE_INFO_OPTIONS
                }
                cur.executemany(
                    f"INSERT INTO `{SETTINGS_TABLE}` (parameter, value) VALUES (%s, %s) "
                    "ON DUPLICATE KEY UPDATE value=VALUES(value)",
                    tuple(submitted.items()),
                )
                conn.commit()
                values = submitted
                message = "Polycom module settings saved."
    except Exception as exc:
        error = str(exc)
    finally:
        conn.close()

    options = [
        f"<label class='check'><input type='checkbox' name='{key}' value='1'"
        f"{' checked' if values[key] == '1' else ''}> {label}</label>"
        for key, label in MESSAGE_INFO_OPTIONS.items()
    ]
    body = (
        "<style>.message-info-options[hidden]{display:none}</style>"
        f"{alert(message, error)}<form method='post' class='grid'>"
        f"{options[0]}<div class='grid message-info-options'>{''.join(options[1:])}</div>"
        "<button class='button' type='submit' style='justify-self:start'>Save Settings</button></form>"
        "<script>"
        "const toggle = document.querySelector('[name=messageinfo-enabled]');"
        "const options = document.querySelector('.message-info-options');"
        "function updateOptions() { options.hidden = !toggle.checked; }"
        "toggle.addEventListener('change', updateOptions); updateOptions();"
        "</script>"
    )
    return page("Polycom Settings", module_body(body), "endpoints", user)


def parse_required_integer(value, label):
    raw = "" if value is None else str(value).strip()
    if raw.lower() in NULL_LIKE_VALUES:
        raise ValueError(f"{label} is required.")
    try:
        return int(raw, 10)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a whole number.") from exc


def validate_port(value):
    port = parse_required_integer(value, "Port")
    if port < 1 or port > 65535:
        raise ValueError("Port must be between 1 and 65535.")
    return port


def validate_group(value):
    group = parse_required_integer(value, "Group")
    if group < 1 or group > 25:
        raise ValueError("Group must be between 1 and 25.")
    return group


def validate_multicast_address(value, kind):
    if kind == "paging":
        if not ipaddress.IPv4Address(value).is_multicast:
            raise ValueError("Enter an IPv4 multicast address.")
    return value


def render_form(form_type, request, conn_factory, page, user):
    ensure_schema(conn_factory)
    if form_type not in forms():
        return page("Endpoint Form", module_body("<h1>Endpoint form not found</h1>"), "endpoints", user, status=404)
    message = ""
    error = ""
    values = {}
    if form_type == "push":
        values = {"ipv4": "", "username": "", "password": "", "unchecked": ""}
    else:
        table = MULTICAST_TABLES[form_type]
        label = forms()[form_type]["label"]
        group_label = GROUP_LABELS[form_type]
        defaults = {"name": "", "ip": "", "port": "", "group": "1", "codec": DEFAULT_PTT_CODEC}
        if form_type == "paging":
            defaults.update(ip="224.0.1.116", port="5001")
        values = defaults.copy()

    if request.method == "POST":
        try:
            for key in values:
                values[key] = str(request.form.get(key, values[key]) or "").strip()
            if form_type == "push":
                values["unchecked"] = "1" if request.form.get("unchecked") else ""
                values["ipv4"] = normalize_push_address(values["ipv4"])
                if query_one(conn_factory, f"SELECT ipv4 FROM `{PUSH_TABLE}` WHERE ipv4=%s", (values["ipv4"],)):
                    raise ValueError("That Polycom push endpoint already exists.")
                status = "Unchecked" if values["unchecked"] else "New"
                execute(
                    conn_factory,
                    f"INSERT INTO `{PUSH_TABLE}` (ipv4, status, username, password) VALUES (%s,%s,%s,%s)",
                    (values["ipv4"], status, values["username"], values["password"]),
                )
                message = "Polycom push endpoint added."
                values = {"ipv4": "", "username": "", "password": "", "unchecked": ""}
            else:
                if not all(values.get(k) for k in ("name", "ip", "port", "group", "codec")):
                    raise ValueError("Name, IP, port, group, and codec are required.")
                port = validate_port(values["port"])
                group = validate_group(values["group"])
                codec = normalize_ptt_codec(values["codec"])
                execute(
                    conn_factory,
                    f"INSERT INTO `{table}` (name, ip, port, `group`, codec) VALUES (%s,%s,%s,%s,%s)",
                    (values["name"], validate_multicast_address(values["ip"], form_type), port, group, codec),
                )
                message = f"{label} endpoint added."
                values = defaults.copy()
        except Exception as exc:
            error = str(exc)

    if form_type == "push":
        body = (
            f"{alert(message, error)}<form method='post' class='grid'>"
            f"<div class='row'><label>Hostname or IP address</label><input class='control' name='ipv4' value='{h(values['ipv4'])}' required></div>"
            f"<div class='row'><label>Username</label><input class='control' name='username' value='{h(values['username'])}'></div>"
            f"<div class='row'><label>Password</label><input class='control' type='password' name='password' value='{h(values['password'])}'></div>"
            f"<label class='check'><input type='checkbox' name='unchecked' value='1' {'checked' if values.get('unchecked') else ''}> Do not check status</label>"
            "<button class='button' type='submit'>Add Polycom Push Endpoint</button></form>"
        )
    else:
        body = (
            f"{alert(message, error)}<form method='post' class='grid'>"
            f"<div class='row'><label>Name</label><input class='control' name='name' value='{h(values['name'])}' required></div>"
            f"<div class='row'><label>Multicast IP</label><input class='control' name='ip' value='{h(values['ip'])}' placeholder='224.0.1.116' required></div>"
            f"<div class='row'><label>Port</label><input class='control' type='number' name='port' min='1' max='65535' value='{h(values['port'])}' required></div>"
            f"<div class='row'><label>{group_label}</label><input class='control' type='number' name='group' min='1' max='25' value='{h(values['group'])}' required></div>"
            f"<div class='row'><label>Codec</label>{codec_select(values['codec'])}</div>"
            f"<button class='button' type='submit'>Add {label} Endpoint</button></form>"
        )
    return page(forms()[form_type]["label"], module_body(body), "endpoints", user)


def render_action(action, endpoint_id, request, conn_factory, page, user):
    ensure_schema(conn_factory)
    message = ""
    error = ""
    row = None
    label = endpoint_id
    kind, _, identifier = str(endpoint_id).partition("-")
    try:
        if kind in MULTICAST_TABLES:
            table = MULTICAST_TABLES[kind]
            endpoint_label = forms()[kind]["label"]
            group_label = GROUP_LABELS[kind]
            if kind == "ptt" and identifier.strip().lower() in NULL_LIKE_VALUES:
                return page(
                    "Endpoints Upgraded",
                    module_body(
                        "<script>setTimeout(function(){window.top.location.href='/admin/manage-endpoints'},5500)</script>"
                    ),
                    "endpoints",
                    user,
                )
            row_id = parse_required_integer(identifier, "Endpoint ID")
            row = query_one(conn_factory, f"SELECT id AS endpoint_id, name, ip, port, `group`, codec FROM `{table}` WHERE id=%s", (row_id,))
            if not row:
                raise ValueError("Endpoint not found.")
            label = f"{row.get('name') or endpoint_label} ({row.get('ip')}:{row.get('port')})"
            if request.method == "POST":
                if action == "delete":
                    execute(conn_factory, f"DELETE FROM `{table}` WHERE id=%s", (row_id,))
                    return page("Endpoint Deleted", module_body(f"<script>window.top.location.href='/admin/manage-endpoints'</script><div class='success'>{endpoint_label} endpoint deleted.</div>"), "endpoints", user)
                values = {key: str(request.form.get(key, "") or "").strip() for key in ("name", "ip", "port", "group", "codec")}
                port = validate_port(values["port"])
                group = validate_group(values["group"])
                codec = normalize_ptt_codec(values["codec"])
                execute(conn_factory, f"UPDATE `{table}` SET name=%s, ip=%s, port=%s, `group`=%s, codec=%s WHERE id=%s", (values["name"], validate_multicast_address(values["ip"], kind), port, group, codec, row_id))
                return page("Endpoint Saved", module_body(f"<script>window.top.location.href='/admin/manage-endpoints'</script><div class='success'>{endpoint_label} endpoint updated.</div>"), "endpoints", user)
        elif kind == "push":
            ipv4 = str(endpoint_id)[5:]
            lookup = str(request.form.get("_lookup_ipv4", ipv4) or "").strip()
            row = query_one(conn_factory, f"SELECT ipv4, status, username, password FROM `{PUSH_TABLE}` WHERE ipv4=%s", (lookup,))
            if not row:
                raise ValueError("Endpoint not found.")
            label = f"{row.get('username') or 'Polycom Push'} ({row.get('ipv4')})"
            if request.method == "POST":
                if action == "delete":
                    execute(conn_factory, f"DELETE FROM `{PUSH_TABLE}` WHERE ipv4=%s", (row["ipv4"],))
                    return page("Endpoint Deleted", module_body("<script>window.top.location.href='/admin/manage-endpoints'</script><div class='success'>Polycom push endpoint deleted.</div>"), "endpoints", user)
                new_ipv4 = str(request.form.get("ipv4", "") or "").strip()
                username = str(request.form.get("username", "") or "").strip()
                password = str(request.form.get("password", "") or "").strip()
                new_ipv4 = normalize_push_address(new_ipv4)
                duplicate = query_one(conn_factory, f"SELECT ipv4 FROM `{PUSH_TABLE}` WHERE ipv4=%s AND ipv4<>%s", (new_ipv4, row["ipv4"]))
                if duplicate:
                    raise ValueError("That Polycom push endpoint already exists.")
                execute(conn_factory, f"UPDATE `{PUSH_TABLE}` SET ipv4=%s, username=%s, password=%s WHERE ipv4=%s", (new_ipv4, username, password, row["ipv4"]))
                return page("Endpoint Saved", module_body("<script>window.top.location.href='/admin/manage-endpoints'</script><div class='success'>Polycom push endpoint updated.</div>"), "endpoints", user)
        else:
            raise ValueError("Unknown Polycom endpoint type.")
    except Exception as exc:
        error = str(exc)

    if action == "delete":
        body = f"{alert(message, error)}"
        if row:
            body += f"<div class='warn'>Delete {h(label)}?</div><form method='post'><button class='button' type='submit'>Delete Endpoint</button></form>"
        return page("Delete Polycom Endpoint", module_body(body), "endpoints", user)

    if not row:
        return page("Edit Polycom Endpoint", module_body(alert(message, error)), "endpoints", user)
    if kind in MULTICAST_TABLES:
        body = (
            f"{alert(message, error)}<form method='post' class='grid'>"
            f"<div class='row'><label>Name</label><input class='control' name='name' value='{h(row.get('name'))}' required></div>"
            f"<div class='row'><label>Multicast IP</label><input class='control' name='ip' value='{h(row.get('ip'))}' required></div>"
            f"<div class='row'><label>Port</label><input class='control' type='number' name='port' min='1' max='65535' value='{h(row.get('port'))}' required></div>"
            f"<div class='row'><label>{group_label}</label><input class='control' type='number' name='group' min='1' max='25' value='{h(row.get('group'))}' required></div>"
            f"<div class='row'><label>Codec</label>{codec_select(row.get('codec') or DEFAULT_PTT_CODEC)}</div>"
            f"<button class='button' type='submit'>Save {endpoint_label} Endpoint</button></form>"
        )
    else:
        body = (
            f"{alert(message, error)}<p class='meta'>Current status: {h(row.get('status'))}</p><form method='post' class='grid'>"
            f"<input type='hidden' name='_lookup_ipv4' value='{h(row.get('ipv4'))}'>"
            f"<div class='row'><label>Hostname or IP address</label><input class='control' name='ipv4' value='{h(row.get('ipv4'))}' required></div>"
            f"<div class='row'><label>Username</label><input class='control' name='username' value='{h(row.get('username'))}'></div>"
            f"<div class='row'><label>Password</label><input class='control' type='password' name='password' value='{h(row.get('password'))}'></div>"
            "<button class='button' type='submit'>Save Polycom Push Endpoint</button></form>"
        )
    return page("Edit Polycom Endpoint", module_body(body), "endpoints", user)
