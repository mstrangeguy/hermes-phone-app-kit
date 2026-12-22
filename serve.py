#!/usr/bin/env python3
"""Phone chat origin for Hermes.

GET and HEAD for the page and its files (the STATIC table) are served from
this directory. Every other request is streamed to the Hermes API on
127.0.0.1:8642, including the Authorization header and the response body.
Every request must carry an allowed Tailscale login. Listens on 127.0.0.1 only.
"""

import datetime
import fcntl
import hmac
import json
import os
import re
import signal
import socket
import socketserver
import stat
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
# `python -I serve.py ...` (install, update check) leaves the script's own
# folder off sys.path; faceid.py lives beside this file.
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import faceid  # noqa: E402
import webpush  # noqa: E402
# Per-install settings (port, Hermes home, alerts). Local and gitignored;
# install.sh writes it. Every key is optional; see config.example.json.
CONFIG_PATH = os.path.join(ROOT, "config.json")


def load_settings(path=None):
    try:
        with open(path or CONFIG_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


SETTINGS = load_settings()
LISTEN = ("127.0.0.1", int(os.environ.get("PHONE_CHAT_PORT") or SETTINGS.get("port") or 8643))
UPSTREAM = ("127.0.0.1", int(os.environ.get("PHONE_CHAT_UPSTREAM_PORT") or SETTINGS.get("upstream_port") or 8642))
HERMES_HOME = os.path.expanduser(SETTINGS.get("hermes_home") or "~/.hermes")


def app_look(settings):
    """Name and accent color for this install, so two installs on one phone
    (home and work) can be told apart. Bad values fall back to the defaults."""
    name = settings.get("app_name")
    name = re.sub(r"[\x00-\x1f\x7f<>&\"']", "", name).strip()[:30] if isinstance(name, str) else ""
    color = settings.get("accent_color")
    color = color.strip().lower() if isinstance(color, str) else ""
    if not re.fullmatch(r"#[0-9a-f]{6}|#[0-9a-f]{3}", color):
        color = ""
    return name or "Hermes", color


APP_NAME, ACCENT = app_look(SETTINGS)
# One Tailscale login per line. Tailscale Serve sets Tailscale-User-Login on
# every tailnet request and strips any copy the client sent, so the header can
# be trusted here only because this proxy listens on 127.0.0.1. A missing or
# empty file refuses everything: this is a lock, and a lock fails closed.
ALLOW_PATH = os.path.join(ROOT, "allowed-logins.txt")
PID_PATH = os.path.join(ROOT, "serve.pid")
LOG_PATH = os.path.join(ROOT, "serve.log")
HEADER_LIMIT = 64 * 1024
BODY_CHUNK = 64 * 1024
# Idle gap longer than the API server's 10s SSE keepalive.
STREAM_TIMEOUT = 180
CONNECT_TIMEOUT = 5

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
}


def log(message):
    # Local date and time on every line, so a problem can be matched to when it happened.
    sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    sys.stderr.flush()


def send_all(sock, data):
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        count = sock.send(view[sent:])
        if count <= 0:
            raise ConnectionError("socket closed while sending")
        sent += count


def response_bytes(status, reason, body, content_type, extra=()):
    payload = body if isinstance(body, bytes) else body.encode("utf-8")
    head = (
        "HTTP/1.1 %d %s\r\n"
        "Content-Type: %s\r\n"
        "Content-Length: %d\r\n"
        "Cache-Control: no-cache\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        "%s"
        "Connection: close\r\n"
        "\r\n"
    ) % (status, reason, content_type, len(payload), "".join(h + "\r\n" for h in extra))
    return head.encode("ascii") + payload


def send_response(sock, status, reason, body, content_type="text/plain; charset=utf-8", extra=()):
    send_all(sock, response_bytes(status, reason, body, content_type, extra))


def read_headers(sock):
    """Return (header_bytes, leftover) or (None, None) on a closed socket."""
    buf = bytearray()
    sock.settimeout(20)
    while b"\r\n\r\n" not in buf:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            raise ValueError("header timeout")
        if not chunk:
            return None, None
        buf += chunk
        if len(buf) > HEADER_LIMIT:
            raise ValueError("headers too large")
    head, _, rest = bytes(buf).partition(b"\r\n\r\n")
    return head, rest


def split_request(head):
    lines = head.split(b"\r\n")
    if not lines or not lines[0]:
        raise ValueError("empty request")
    parts = lines[0].decode("iso-8859-1").split(" ")
    if len(parts) != 3:
        raise ValueError("bad request line")
    method, target, _version = parts
    return method.upper(), target, lines[1:]


def origin_target(target):
    if target.startswith("http://") or target.startswith("https://"):
        mark = target.find("//")
        slash = target.find("/", mark + 2)
        return target[slash:] if slash >= 0 else "/"
    if not target.startswith("/"):
        raise ValueError("unsupported request target")
    return target


def header_map(lines):
    """Parse header lines. Returns (fields, connection_names, content_length, chunked)."""
    fields = []
    connection_names = set()
    content_length = None
    chunked = False
    for line in lines:
        if not line:
            continue
        if b":" not in line:
            raise ValueError("bad header")
        name, value = line.split(b":", 1)
        lname = name.decode("iso-8859-1").strip().lower()
        if not lname:
            raise ValueError("bad header")
        if lname == "connection":
            for part in value.decode("iso-8859-1").split(","):
                item = part.strip().lower()
                if item:
                    connection_names.add(item)
            continue
        if lname == "content-length":
            try:
                content_length = int(value.strip() or b"0")
            except ValueError:
                raise ValueError("bad content-length")
            if content_length < 0:
                raise ValueError("bad content-length")
        if lname == "transfer-encoding" and b"chunked" in value.lower():
            chunked = True
        fields.append((lname, name, value))
    return fields, connection_names, content_length, chunked


def mounted_target(target):
    """Strip a /phone mount. Tailscale usually does this itself; do it here too."""
    raw = origin_target(target)
    path, sep, query = raw.partition("?")
    if path == "/phone" or path.startswith("/phone/"):
        path = path[len("/phone"):] or "/"
    return path + (("?" + query) if sep else "")


def page_request(method, target):
    path = mounted_target(target).split("?", 1)[0]
    return method in ("GET", "HEAD") and path in STATIC


# The page and its files, by exact path. Nothing else on disk is reachable.
STATIC = {
    "/": ("page/index.html", "text/html; charset=utf-8"),
    "/app.js": ("page/app.js", "text/javascript; charset=utf-8"),
    "/lists.js": ("page/lists.js", "text/javascript; charset=utf-8"),
    "/chatparts.js": ("page/chatparts.js", "text/javascript; charset=utf-8"),
    "/desk.js": ("page/desk.js", "text/javascript; charset=utf-8"),
    "/app.css": ("page/app.css", "text/css; charset=utf-8"),
    "/vendor/marked.umd.js": ("page/vendor/marked.umd.js", "text/javascript; charset=utf-8"),
    "/vendor/purify.min.js": ("page/vendor/purify.min.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("page/manifest.webmanifest", "application/manifest+json"),
    "/icon-180.png": ("page/icon-180.png", "image/png"),
    # The worker: the offline page on every browser, push on browsers without
    # Declarative Web Push. offline.html is what it shows when the Mac is unreachable.
    "/sw.js": ("page/sw.js", "text/javascript; charset=utf-8"),
    "/offline.html": ("page/offline.html", "text/html; charset=utf-8"),
    "/theme.css": (None, "text/css; charset=utf-8"),
}


def theme_css(color):
    """The accent from config.json as a stylesheet (inline styles are blocked)."""
    if not color:
        return b"/* default accent */\n"
    hexes = color[1:] if len(color) == 7 else "".join(c * 2 for c in color[1:])
    r, g, b = (int(hexes[i:i + 2], 16) / 255 for i in (0, 2, 4))
    light = 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.45
    return (":root { --primary: %s; --primary-fg: %s; }\n"
            # The app name in the list header, so two installs differ at the top.
            ".wordmark-btn { color: var(--primary); }\n"
            % (color, "#161616" if light else "#ffffff")).encode("ascii")


def page_body(path, raw, name, color):
    """Put this install's name into the page and manifest; iOS takes the Home
    Screen label from them when the icon is added."""
    if path == "/theme.css":
        return theme_css(color)
    if name == "Hermes":
        return raw
    if path == "/":
        text = raw.decode("utf-8")
        text = text.replace('content="Hermes"', 'content="%s"' % name)
        text = text.replace(">Hermes<", ">%s<" % name)
        return text.encode("utf-8")
    if path == "/manifest.webmanifest":
        data = json.loads(raw.decode("utf-8"))
        data["name"] = data["short_name"] = name
        return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    return raw

# No inline script or style is allowed, so injected markup cannot run code.
# CSSOM writes from app.js (element.style) are not affected by style-src.
CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data: blob:; "
    "manifest-src 'self'; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def serve_page(client, method, target):
    path = mounted_target(target).split("?", 1)[0]
    name, content_type = STATIC[path]
    raw = b""
    if name:
        with open(os.path.join(ROOT, name), "rb") as handle:
            raw = handle.read()
    body = page_body(path, raw, APP_NAME, ACCENT)
    payload = b"" if method == "HEAD" else body
    head = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: %s\r\n"
        "Content-Length: %d\r\n"
        "Cache-Control: no-cache\r\n"
        "Content-Security-Policy: %s\r\n"
        "Referrer-Policy: no-referrer\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        "Connection: close\r\n"
        "\r\n"
    ) % (content_type, len(body), CSP)
    send_all(client, head.encode("ascii"))
    if payload:
        send_all(client, payload)


def pump(src, dst, remaining):
    while remaining:
        chunk = src.recv(min(BODY_CHUNK, remaining))
        if not chunk:
            raise ConnectionError("truncated request body")
        send_all(dst, chunk)
        remaining -= len(chunk)


def pump_chunked(client, upstream, initial):
    """Forward a chunked request body, framing included, until the terminal chunk."""
    buf = bytearray(initial)

    def fill(need):
        while len(buf) < need:
            chunk = client.recv(BODY_CHUNK)
            if not chunk:
                raise ConnectionError("truncated chunked body")
            buf.extend(chunk)

    while True:
        while b"\r\n" not in buf:
            fill(len(buf) + 1)
        line, _, rest = bytes(buf).partition(b"\r\n")
        size_token = line.split(b";", 1)[0].strip()
        try:
            size = int(size_token, 16)
        except ValueError:
            raise ValueError("bad chunk size")
        buf = bytearray(rest)
        need = size + 2
        fill(need)
        chunk = bytes(buf[:need])
        if not chunk.endswith(b"\r\n"):
            raise ValueError("bad chunk framing")
        send_all(upstream, line + b"\r\n" + chunk)
        del buf[:need]
        if size == 0:
            # Trailers end at a blank line. An empty trailer block is one CRLF.
            while True:
                if buf.startswith(b"\r\n"):
                    send_all(upstream, b"\r\n")
                    return
                if b"\r\n\r\n" in buf:
                    end = buf.find(b"\r\n\r\n") + 4
                    send_all(upstream, bytes(buf[:end]))
                    return
                fill(len(buf) + 1)


def proxy(client, head, leftover, upstream_addr, api_key=None):
    """Forward one request to Hermes. With *api_key* (Face ID mode) any
    Authorization or Cookie the phone sent is dropped and the key is added here."""
    method, target, lines = split_request(head)
    target = mounted_target(target)
    fields, connection_names, content_length, chunked = header_map(lines)
    # Origin is the browser's page address. Hermes rejects any Origin that is
    # not on its CORS list, including this same-origin phone page. Drop it.
    skip = HOP_BY_HOP | connection_names | {
        "host", "transfer-encoding", "content-length", "origin"}
    if api_key is not None:
        skip = skip | {"authorization", "cookie"}
    out = [("%s %s HTTP/1.1" % (method, target)).encode("ascii")]
    for lname, name, value in fields:
        if lname in skip:
            continue
        out.append(name + b":" + value)
    if api_key is not None:
        out.append(b"Authorization: Bearer " + api_key.encode("ascii"))
    out.append(b"Host: %s:%d" % (upstream_addr[0].encode("ascii"), upstream_addr[1]))
    out.append(b"Connection: close")
    if chunked:
        out.append(b"Transfer-Encoding: chunked")
    elif content_length is not None:
        out.append(b"Content-Length: %d" % content_length)

    upstream = socket.create_connection(upstream_addr, timeout=CONNECT_TIMEOUT)
    forwarded = False
    try:
        upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        upstream.settimeout(STREAM_TIMEOUT)
        send_all(upstream, b"\r\n".join(out) + b"\r\n\r\n")
        if chunked:
            pump_chunked(client, upstream, leftover)
        elif content_length:
            if leftover:
                take = leftover[:content_length]
                send_all(upstream, take)
                content_length -= len(take)
            if content_length:
                client.settimeout(STREAM_TIMEOUT)
                pump(client, upstream, content_length)
        client.settimeout(None)
        while True:
            try:
                chunk = upstream.recv(BODY_CHUNK)
            except socket.timeout:
                raise ConnectionError("upstream stalled")
            if not chunk:
                break
            forwarded = True
            send_all(client, chunk)
    except Exception:
        if not forwarded:
            raise
        log("client went away during response")
    finally:
        try:
            upstream.close()
        except Exception:
            pass


def allowed_logins():
    """Read per request so an edit takes effect without a restart."""
    try:
        with open(ALLOW_PATH, encoding="utf-8") as handle:
            return {
                line.strip().lower()
                for line in handle
                if line.strip() and not line.lstrip().startswith("#")
            }
    except OSError:
        return set()


def request_login(lines):
    """Return the Tailscale login, or "" if absent or sent more than once."""
    found = []
    for line in lines:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"tailscale-user-login":
            found.append(value.strip().decode("iso-8859-1").lower())
    return found[0] if len(found) == 1 else ""


# --- Busy check -------------------------------------------------------------
# A reply started anywhere (desktop, CLI, this page) holds a turn lease in
# Hermes's state.db until it ends. The Hermes API does not expose it, so the
# page asks here, read-only, to know when to refresh a session it did not start.

BUSY_PATH = "/phone-api/busy"
SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
STATE_DB = os.path.join(HERMES_HOME, "state.db")


def lease_root(conn, session_id):
    """Walk compression parents to the lease key, as Hermes does."""
    current = conn.execute(
        "SELECT id, parent_session_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
    seen = {session_id}
    root = session_id
    while current and current[1] and current[1] not in seen:
        parent = conn.execute(
            "SELECT id, parent_session_id, end_reason FROM sessions WHERE id = ?", (current[1],)).fetchone()
        if not parent or parent[2] != "compression":
            break
        seen.add(parent[0])
        root = parent[0]
        current = parent
    return root


def holder_alive(holder):
    match = re.match(r"pid=(\d+):", holder or "")
    if not match:
        return True
    try:
        os.kill(int(match.group(1)), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# --- Profiles -----------------------------------------------------------------
# Hermes serves every profile on the default listener under /p/<profile>/, and
# each profile checks its own API_SERVER_KEY. A profile is offered to the page
# when its .env has a usable key. Requests for it go out with that key, added
# here: in Face ID mode always, in API-key mode once the page's key (the
# default profile's) has been checked. The keys never reach the phone.

PROFILES_PATH = "/phone-api/profiles"
META_PATH = "/phone-api/meta"
PROFILE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PROFILE_PATH = re.compile(r"^/p/([^/]+)(/.*)?$")
MIN_KEY = 16


def profile_home(name):
    if name in (None, "", "default"):
        return HERMES_HOME
    if not PROFILE_NAME.match(name):
        return None
    return os.path.join(HERMES_HOME, "profiles", name)


def profile_key(name):
    if name in (None, "", "default"):
        return server_key()
    home = profile_home(name)
    if not home:
        return ""
    key = read_env(os.path.join(home, ".env"), ("API_SERVER_KEY",)).get("API_SERVER_KEY", "")
    return key if len(key) >= MIN_KEY and all(32 < ord(ch) < 127 for ch in key) else ""


def served_profiles():
    """"default" first, then each profile with its own usable API key, by name."""
    out = ["default"]
    try:
        names = sorted(os.listdir(os.path.join(HERMES_HOME, "profiles")))
    except OSError:
        names = []
    for name in names:
        if name != "default" and PROFILE_NAME.match(name) and profile_key(name):
            out.append(name)
    return out


def split_profile(local):
    """'/p/<name>/rest' -> (name, '/rest'); any other path -> ('default', path).
    An unknown or keyless profile -> (None, path)."""
    match = PROFILE_PATH.match(local)
    if not match:
        return "default", local
    name = match.group(1)
    if name == "default" or name not in served_profiles():
        return None, local
    return name, match.group(2) or "/"


def profile_file(name, filename, default_path):
    """A per-profile file. The default profile keeps the module paths (tests point them elsewhere)."""
    home = profile_home(name)
    if name in (None, "", "default") or not home:
        return default_path
    return os.path.join(home, filename)


def ro_connect(path):
    """Read-only. A WAL database whose -shm this user cannot map falls back to immutable."""
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=2)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return conn
    except sqlite3.Error:
        return sqlite3.connect("file:%s?immutable=1" % urllib.parse.quote(path), uri=True, timeout=2)


def norm_path(path):
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path).strip()))).rstrip("/\\")


def project_folders(projects_db):
    """[(folder, name)] for live projects, longest folder first, as Hermes resolves them."""
    if not os.path.exists(projects_db):
        return []
    conn = ro_connect(projects_db)
    try:
        rows = conn.execute(
            "SELECT pf.path, p.name FROM project_folders pf JOIN projects p ON p.id = pf.project_id "
            "WHERE p.archived = 0").fetchall()
    finally:
        conn.close()
    out = [(norm_path(folder), name) for folder, name in rows if folder and name]
    out.sort(key=lambda item: len(item[0]), reverse=True)
    return out


def project_for(folders, cwd, repo_root):
    for path in (cwd, repo_root):
        if not path or not str(path).strip():
            continue
        target = norm_path(path)
        for folder, name in folders:
            if target == folder or target.startswith(folder + os.sep):
                return name
    return ""


ARCHIVED_LIMIT = 100


def session_meta(profile, ids, archived=False):
    """Project names for *ids*, and (with *archived*) the profile's archived
    sessions in the shape /api/sessions uses. Hermes's list API has neither."""
    folders = project_folders(profile_file(profile, "projects.db", os.path.join(HERMES_HOME, "projects.db")))
    conn = ro_connect(profile_file(profile, "state.db", STATE_DB))
    meta, rows = {}, []
    try:
        ids = [i for i in ids if SESSION_ID.match(i)][:200]
        if ids:
            marks = ",".join("?" * len(ids))
            for sid, cwd, root in conn.execute(
                    "SELECT id, cwd, git_repo_root FROM sessions WHERE id IN (%s)" % marks, ids):
                meta[sid] = {"project": project_for(folders, cwd, root)}
        if archived:
            # Roots only: a compression continuation is shown through its root.
            for row in conn.execute(
                    "SELECT s.id, s.title, s.source, s.started_at, "
                    "COALESCE(s.last_activity_at, s.ended_at, s.started_at), s.message_count, "
                    "s.input_tokens, s.output_tokens, s.estimated_cost_usd, s.actual_cost_usd, s.cwd, "
                    "s.git_repo_root, (SELECT substr(m.content, 1, 120) FROM messages m "
                    "WHERE m.session_id = s.id AND m.role = 'user' ORDER BY m.id LIMIT 1) "
                    "FROM sessions s LEFT JOIN sessions p ON p.id = s.parent_session_id "
                    "WHERE s.archived = 1 AND COALESCE(s.hidden, 0) = 0 "
                    "AND (s.parent_session_id IS NULL OR COALESCE(p.end_reason, '') != 'compression') "
                    "ORDER BY 5 DESC LIMIT ?", (ARCHIVED_LIMIT,)):
                project = project_for(folders, row[10], row[11])
                rows.append({
                    "id": row[0], "title": row[1], "source": row[2], "started_at": row[3],
                    "last_active": row[4], "message_count": row[5], "input_tokens": row[6] or 0,
                    "output_tokens": row[7] or 0, "estimated_cost_usd": row[8], "actual_cost_usd": row[9],
                    "preview": row[12] if isinstance(row[12], str) else "", "archived": True,
                    "pinned": False})
                meta[row[0]] = {"project": project}
    finally:
        conn.close()
    return {"meta": meta, "archived": rows if archived else None}


def session_busy(session_id, db_path=None):
    uri = "file:%s?mode=ro" % urllib.parse.quote(db_path or STATE_DB)
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        root = lease_root(conn, session_id)
        row = conn.execute(
            "SELECT holder, acquired_at, expires_at FROM session_turn_leases "
            "WHERE conversation_id = ? AND expires_at > ?", (root, time.time())).fetchone()
    finally:
        conn.close()
    if not row or not holder_alive(row[0]):
        return {"busy": False}
    platform = re.search(r"platform=([a-z_]+)", row[0] or "")
    # Only the platform leaves this process; the holder string has a pid and turn ids.
    return {"busy": True, "since": row[1], "platform": platform.group(1) if platform else ""}


ACTIVE_PATH = "/phone-api/active"
RUNS_DB = os.path.join(HERMES_HOME, "runs_idempotency.db")


def lineage_ids(conn, root):
    """The lease's root plus every compression continuation of it, so a list
    row holding any tip of the conversation gets the same status."""
    ids, frontier = [root], [root]
    while frontier and len(ids) < 64:
        nxt = []
        for sid in frontier:
            ended = conn.execute("SELECT end_reason FROM sessions WHERE id = ?", (sid,)).fetchone()
            if not ended or ended[0] != "compression":
                continue
            for (child,) in conn.execute("SELECT id FROM sessions WHERE parent_session_id = ?", (sid,)):
                if child not in ids:
                    ids.append(child)
                    nxt.append(child)
        frontier = nxt
    return ids


def waiting_sessions(runs_db):
    """Session ids of phone runs waiting for an approval or an answer. Only runs
    started by this page are in these stores; desktop approvals are not visible
    here. *runs_db* is one path or several (one Hermes listener serving several
    profiles keeps every profile's runs in the default store)."""
    out = set()
    for path in ([runs_db] if isinstance(runs_db, str) else list(dict.fromkeys(runs_db))):
        if not os.path.exists(path):
            continue
        for status in merge_live(read_runs(path)).values():
            waiting = status.get("status") == "waiting_for_approval" or status.get("question")
            if waiting and status.get("session_id"):
                out.add(str(status["session_id"]))
    return out


# Hermes v0.23+ keeps a phone run's open prompts (approval, clarify question)
# in memory: the run store still says "running" while the run waits. GET
# /v1/runs/<id> lists them as pending_controls, so a run the store calls
# running is asked, cached for a moment. A profile that does not own the run
# answers 404; the one that does is remembered for that run's later alerts.
RUNNING = ("queued", "running")
LIVE_TTL = 2.5
LIVE_MISS_TTL = 30
_live = {}  # run_id -> (monotonic time, owning profile or None, pending_controls)
_live_lock = threading.Lock()
_no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_run(profile, run_id):
    """The run's status from Hermes, or None when this profile does not have it.
    OSError when Hermes cannot be reached."""
    key = profile_key(profile)
    if not key:
        return None
    path = "/v1/runs/" + urllib.parse.quote(run_id, safe="")
    if profile not in (None, "", "default"):
        path = "/p/" + urllib.parse.quote(profile, safe="") + path
    request = urllib.request.Request("http://%s:%d%s" % (UPSTREAM[0], UPSTREAM[1], path),
                                     headers={"Authorization": "Bearer " + key})
    try:
        with _no_proxy.open(request, timeout=1.5) as response:
            data = json.loads(response.read(1 << 20).decode("utf-8"))
    except urllib.error.HTTPError:
        return None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def live_controls(run_id, hint=None):
    """(owning profile, pending_controls) of a running phone run; (None, []) when
    no profile has it or Hermes is not answering."""
    now = time.monotonic()
    with _live_lock:
        hit = _live.get(run_id)
    if hit and now - hit[0] < (LIVE_TTL if hit[1] else LIVE_MISS_TTL):
        return hit[1], hit[2]
    first = (hit[1] if hit and hit[1] else None) or hint
    names = served_profiles()
    order = ([first] if first in names else []) + [name for name in names if name != first]
    found, controls = None, []
    for name in order:
        try:
            data = fetch_run(name, run_id)
        except OSError:
            return (hit[1], hit[2]) if hit else (None, [])
        if data is None:
            continue
        found = name
        pending = data.get("pending_controls")
        controls = [c for c in pending if isinstance(c, dict)] if isinstance(pending, list) else []
        break
    with _live_lock:
        _live[run_id] = (now, found, controls)
        for old in [rid for rid, value in _live.items() if now - value[0] > 3600]:
            del _live[old]
    return found, controls


def merge_live(runs):
    """Fold v0.23+ pending prompts into the stored statuses (in place): an open
    approval makes a running run "waiting_for_approval" with approval.request_id,
    an open question adds "question". A run's owning profile, once known, is its
    "_profile". Older Hermes writes the approval itself and is left alone."""
    for run_id, status in runs.items():
        state = str(status.get("status") or "")
        if state not in RUNNING or status.get("approval"):
            with _live_lock:
                hit = _live.get(run_id)
            if hit and hit[1]:
                status["_profile"] = hit[1]
            continue
        profile, controls = live_controls(run_id, status.get("_profile"))
        if profile is None:
            continue
        status["_profile"] = profile
        approval = next((c for c in controls if c.get("kind") == "approval"), None)
        question = next((c for c in controls if c.get("kind") == "clarify"), None)
        if approval:
            status["status"] = "waiting_for_approval"
            status["approval"] = {"request_id": str(approval.get("prompt_id") or "")}
        elif question:
            status["question"] = {"request_id": str(question.get("prompt_id") or "")}
    return runs


def active_sessions(db_path=None, runs_db=None, approvals=None):
    """Every session with a live turn: {id: {state, since, platform}}.
    state is "approval" for a run waiting on the owner (a phone run, or a desktop
    approval the phone-approvals plugin reported), else "working".
    Each item of *approvals* gains "sessions": every id of its lineage."""
    uri = "file:%s?mode=ro" % urllib.parse.quote(db_path or STATE_DB)
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        leases = conn.execute(
            "SELECT conversation_id, holder, acquired_at FROM session_turn_leases WHERE expires_at > ?",
            (time.time(),)).fetchall()
        lineages = [(lineage_ids(conn, root), holder, since) for root, holder, since in leases
                    if holder_alive(holder)]
    finally:
        conn.close()
    try:
        waiting = waiting_sessions(runs_db or RUNS_DB)
    except sqlite3.Error:
        waiting = set()
    for item in approvals or ():
        key = item["session_key"]
        item["sessions"] = next((ids for ids, _h, _s in lineages if key in ids), [key])
        waiting.add(key)
    active = {}
    for ids, holder, since in lineages:
        platform = re.search(r"platform=([a-z_]+)", holder or "")
        # A run's status names the session it was started in; any tip of the lineage counts.
        state = "approval" if waiting.intersection(ids) else "working"
        entry = {"state": state, "since": since, "platform": platform.group(1) if platform else ""}
        for sid in ids:
            active[sid] = entry
    return active


# --- Desktop approvals ---------------------------------------------------------
# The phone-approvals Hermes plugin (plugin/phone-approvals) runs inside the
# desktop app's backend. It writes one marker per open approval prompt to
# pending/ and applies an answer this proxy writes to decisions/. Only "once"
# and "deny" are accepted from the phone; the plugin enforces that too.

APPROVALS_DIR = os.path.join(HERMES_HOME, "phone-approvals")
DECIDE_PATH = "/phone-api/approvals/decide"
PHONE_CHOICES = ("once", "deny")
REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
BODY_LIMIT = 4096


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError):
        return True
    return True


def desktop_approvals(base=None):
    """Open approval prompts reported by the plugin, oldest first. A marker from
    a process that has exited is skipped (the plugin sweeps it later)."""
    pending = os.path.join(base or APPROVALS_DIR, "pending")
    try:
        names = os.listdir(pending)
    except OSError:
        return []
    out = []
    for name in names:
        rid = name[:-5] if name.endswith(".json") else ""
        if not REQUEST_ID.match(rid):
            continue
        try:
            with open(os.path.join(pending, name), encoding="utf-8") as handle:
                marker = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(marker, dict) or marker.get("request_id") != rid:
            continue
        if marker.get("phone_run"):
            continue  # a phone-started run: its card and answer come from the run stream (F-0095)
        if not SESSION_ID.match(str(marker.get("session_key") or "")) or not pid_alive(marker.get("pid")):
            continue
        out.append({
            "request_id": rid,
            "session_key": marker["session_key"],
            "created": marker.get("created"),
            "source": str(marker.get("source") or ""),
            "command": str(marker.get("command") or ""),
            "description": str(marker.get("description") or ""),
            "smart_denied": bool(marker.get("smart_denied")),
            "choices": list(PHONE_CHOICES),
        })
    out.sort(key=lambda item: item.get("created") or 0)
    return out


def record_decision(request_id, choice, base=None):
    """Write the phone's answer for the plugin. Returns an HTTP status:
    202 written, 400 bad input, 404 not pending (answered, timed out, unknown)."""
    if not REQUEST_ID.match(str(request_id or "")) or choice not in PHONE_CHOICES:
        return 400
    root = base or APPROVALS_DIR
    if not any(item["request_id"] == request_id for item in desktop_approvals(root)):
        return 404
    decisions = os.path.join(root, "decisions")
    path = os.path.join(decisions, request_id + ".json")
    tmp = "%s.tmp%d" % (path, os.getpid())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"choice": choice, "at": time.time()}, handle)
        os.replace(tmp, path)
    except OSError:
        return 404
    return 202


def approval_base(request_id):
    """The approvals folder (of whichever profile) where *request_id* is pending."""
    for name in served_profiles():
        base = profile_file(name, "phone-approvals", APPROVALS_DIR)
        if any(item["request_id"] == request_id for item in desktop_approvals(base)):
            return base
    return APPROVALS_DIR


def read_body(client, lines, leftover):
    """A small request body (JSON). Raises ValueError when absent or too big."""
    _fields, _names, length, chunked = header_map(lines)
    if chunked or length is None or length > BODY_LIMIT:
        raise ValueError("body length")
    body = bytearray(leftover or b"")
    client.settimeout(10)
    while len(body) < length:
        chunk = client.recv(length - len(body))
        if not chunk:
            raise ValueError("short body")
        body += chunk
    return bytes(body[:length])


def json_error(client, status, reason, code, message):
    send_response(client, status, reason, json.dumps({"error": {"code": code, "message": message}}),
                  "application/json")


def serve_decide(client, lines, leftover):
    if key_refused(client, lines):
        return
    try:
        data = json.loads(read_body(client, lines, leftover).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send JSON with request_id and choice")
        return
    if not isinstance(data, dict):
        data = {}
    choice = data.get("choice")
    if choice == "once" and faceid.enrolled():
        try:
            faceid.verify_assertion(data.get("assertion"), "approve",
                                    faceid.binding_for_approval("desktop", "", data.get("request_id")))
        except faceid.AuthError as exc:
            log("desktop approval refused: %s" % exc)
            json_error(client, 403, "Forbidden", "faceid_required", "Face ID check failed. Try again.")
            return
    status = record_decision(data.get("request_id"), choice, approval_base(data.get("request_id")))
    if status == 202:
        log("approval answered from the phone: %s" % choice)
        send_response(client, 202, "Accepted", '{"ok":true}', "application/json")
    elif status == 404:
        json_error(client, 409, "Conflict", "approval_not_pending", "That approval is no longer waiting")
    else:
        json_error(client, 400, "Bad Request", "bad_request", "Only Allow once or Deny can be sent from the phone")


# --- Desktop questions (clarify) --------------------------------------------------
# The same plugin reports an open clarify card (one to five questions, with or
# without choices) under phone-approvals/clarify/, and applies the answers this
# proxy writes there. An answer is what the person would have typed or picked
# on the desktop, so it needs an unlocked app, not a fresh Face ID check.

CLARIFY_PATH = "/phone-api/clarify/answer"
CLARIFY_QID = re.compile(r"^q[0-9]{1,2}$")
CLARIFY_TEXT_MAX = 2000
CLARIFY_BODY_LIMIT = 32 * 1024
RECOMMENDED = " (Recommended)"


def desktop_questions(base=None):
    """Open clarify cards reported by the plugin, oldest first. Each item has
    kind "clarify" and its questions; a choice keeps the desktop's label."""
    pending = os.path.join(base or APPROVALS_DIR, "clarify", "pending")
    try:
        names = os.listdir(pending)
    except OSError:
        return []
    out = []
    for name in names:
        rid = name[:-5] if name.endswith(".json") else ""
        if not REQUEST_ID.match(rid):
            continue
        try:
            with open(os.path.join(pending, name), encoding="utf-8") as handle:
                marker = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(marker, dict) or marker.get("request_id") != rid or marker.get("kind") != "clarify":
            continue
        if not SESSION_ID.match(str(marker.get("session_key") or "")) or not pid_alive(marker.get("pid")):
            continue
        answered = set(marker.get("answered") or [])
        questions = []
        for q in marker.get("questions") or []:
            if not isinstance(q, dict) or not CLARIFY_QID.match(str(q.get("qid") or "")):
                continue
            choices = [str(c) for c in (q.get("choices") or []) if str(c).strip()][:12]
            questions.append({
                "qid": q["qid"],
                "question": str(q.get("question") or "")[:CLARIFY_TEXT_MAX],
                "choices": [c[:-len(RECOMMENDED)] if c.endswith(RECOMMENDED) else c for c in choices],
                "recommended": next((i for i, c in enumerate(choices) if c.endswith(RECOMMENDED)), None),
                "multi_select": bool(q.get("multi_select")),
                "answered": q["qid"] in answered,
            })
        if not questions:
            continue
        out.append({"request_id": rid, "kind": "clarify", "session_key": marker["session_key"],
                    "created": marker.get("created"), "questions": questions})
    out.sort(key=lambda item: item.get("created") or 0)
    return out


def clean_answers(raw, questions):
    """{qid: text | [texts] | None} for the open questions, or None if malformed."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for q in questions:
        if q.get("answered"):
            continue  # answered on the desktop; the plugin keeps that answer
        value = raw.get(q["qid"])
        if value is None:
            out[q["qid"]] = None
        elif isinstance(value, str):
            out[q["qid"]] = value.strip()[:CLARIFY_TEXT_MAX] or None
        elif isinstance(value, list) and q["multi_select"] and all(isinstance(v, str) for v in value):
            out[q["qid"]] = [v.strip()[:CLARIFY_TEXT_MAX] for v in value if v.strip()][:20] or None
        else:
            return None
    if all(v is None for v in out.values()):
        return None
    return out


def record_answers(request_id, raw, base=None):
    """Write the phone's answers for the plugin. 202 written, 400 bad input,
    404 not pending."""
    if not REQUEST_ID.match(str(request_id or "")):
        return 400
    root = base or APPROVALS_DIR
    item = next((q for q in desktop_questions(root) if q["request_id"] == request_id), None)
    if item is None:
        return 404
    answers = clean_answers(raw, item["questions"])
    if answers is None:
        return 400
    path = os.path.join(root, "clarify", "decisions", request_id + ".json")
    tmp = "%s.tmp%d" % (path, os.getpid())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"answers": answers, "at": time.time()}, handle)
        os.replace(tmp, path)
    except OSError:
        return 404
    return 202


def questions_base(request_id):
    for name in served_profiles():
        base = profile_file(name, "phone-approvals", APPROVALS_DIR)
        if any(item["request_id"] == request_id for item in desktop_questions(base)):
            return base
    return APPROVALS_DIR


def serve_clarify(client, lines, leftover):
    if key_refused(client, lines):
        return
    try:
        _fields, _names, length, _chunked = header_map(lines)
        if length is None or length > CLARIFY_BODY_LIMIT:
            raise ValueError("body length")
        body = bytearray(leftover or b"")
        client.settimeout(10)
        while len(body) < length:
            chunk = client.recv(length - len(body))
            if not chunk:
                raise ValueError("short body")
            body += chunk
        data = json.loads(bytes(body[:length]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send JSON with request_id and answers")
        return
    data = data if isinstance(data, dict) else {}
    status = record_answers(data.get("request_id"), data.get("answers"), questions_base(data.get("request_id")))
    if status == 202:
        log("question answered from the phone")  # never the answer itself
        send_response(client, 202, "Accepted", '{"ok":true}', "application/json")
    elif status == 404:
        json_error(client, 409, "Conflict", "question_not_pending", "That question is no longer waiting")
    else:
        json_error(client, 400, "Bad Request", "bad_request", "Answer at least one question")


def bearer_ok(lines):
    """The same API key the Hermes API checks, compared in constant time."""
    sent = ""
    for line in lines:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"authorization":
            sent = value.strip().decode("iso-8859-1")
    expected = read_env(os.path.join(HERMES_HOME, ".env"), ("API_SERVER_KEY",)).get("API_SERVER_KEY", "")
    if not expected:
        return None
    return hmac.compare_digest(sent.encode("utf-8"), ("Bearer " + expected).encode("utf-8"))


def key_refused(client, lines):
    """Send 503/401 and return True unless the request may proceed: with a
    passkey enrolled that means an unlocked Face ID session (the API key is
    ignored), otherwise the API key."""
    if faceid.enrolled():
        if faceid.session_valid(faceid.cookie_token(lines), grace=faceid_grace_s()):
            return False
        locked(client)
        return True
    auth = bearer_ok(lines)
    if auth is None:
        send_response(client, 503, "Service Unavailable", '{"error":{"message":"No API key configured"}}',
                      "application/json")
        return True
    if not auth:
        send_response(client, 401, "Unauthorized", '{"error":{"message":"Invalid API key"}}', "application/json")
        return True
    return False


READ_WINDOW = 30 * 86400
READ_CAP = 300


def read_states(db_path=None, now=None):
    """Hermes's own read state, the one the desktop's green dots use:
    {id: unread} for each session with a last_read_at watermark (NULL means
    Hermes never tracked it) and activity in the last READ_WINDOW. Unread =
    activity after the watermark, as SessionDB.session_unread; activity is the
    freshest of last_activity_at, the newest message and started_at. The
    watermark is stamped across a compression lineage, so every id of the
    lineage gets the lineage's answer. The Hermes API leaves this field out of
    /api/sessions, so the proxy reads it here."""
    now = time.time() if now is None else now
    conn = ro_connect(db_path or STATE_DB)
    try:
        rows = conn.execute(
            "SELECT s.id, s.last_read_at, MAX(COALESCE(s.last_activity_at, 0), "
            "COALESCE((SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id), 0), "
            "COALESCE(s.started_at, 0)) AS act FROM sessions s "
            "WHERE s.last_read_at IS NOT NULL ORDER BY act DESC LIMIT ?", (READ_CAP,)).fetchall()
        own = {sid: float(act or 0) > float(read or 0) for sid, read, act in rows
               if float(act or 0) >= now - READ_WINDOW}
        out = {}
        for sid in own:
            if sid in out:
                continue
            ids = lineage_ids(conn, lease_root(conn, sid))
            unread = any(own.get(i) for i in ids)
            for i in ids:
                out[i] = unread
    finally:
        conn.close()
    return out


def all_active(with_reads=True):
    """active_sessions, desktop approvals and Hermes read state for every
    served profile. Each entry and approval names its profile. One unreadable
    profile is skipped."""
    active, approvals, reads, failed = {}, [], {}, False
    for name in served_profiles():
        folder = profile_file(name, "phone-approvals", APPROVALS_DIR)
        items = desktop_approvals(folder) + desktop_questions(folder)
        for item in items:
            item["profile"] = name
        try:
            # The default store too: one listener serving several profiles keeps their runs there.
            part = active_sessions(profile_file(name, "state.db", STATE_DB),
                                   [profile_file(name, "runs_idempotency.db", RUNS_DB), RUNS_DB], items)
        except sqlite3.Error as exc:
            log("active check (%s): %s" % (name, type(exc).__name__))
            failed = failed or name == "default"
            part = {}
        for sid, entry in part.items():
            active[sid] = dict(entry, profile=name)
        approvals.extend(items)
        if not with_reads:
            continue
        try:
            # An older Hermes has no last_read_at column: no read state, the page keeps its own.
            for sid, unread in read_states(profile_file(name, "state.db", STATE_DB)).items():
                reads[sid] = {"unread": unread, "profile": name}
        except sqlite3.Error as exc:
            log("read state (%s): %s" % (name, type(exc).__name__))
    approvals.sort(key=lambda item: item.get("created") or 0)
    return (None if failed and not active else active), approvals, reads


def serve_active(client, lines, target=""):
    if key_refused(client, lines):
        return
    # ?unread=N: the page's own unread count, the floor for the app badge.
    unread = (query_of(target).get("unread") or [""])[0] if target else ""
    note_page(int(unread) if unread.isdigit() else None)
    active, approvals, reads = all_active()
    send_response(client, 200, "OK", json.dumps({"active": active, "approvals": approvals, "read": reads}),
                  "application/json")


def query_of(target):
    return urllib.parse.parse_qs(mounted_target(target).partition("?")[2])


def query_profile(client, query):
    """The ?profile= of a local endpoint, checked. Sends 404 and returns None if unknown."""
    name = (query.get("profile") or ["default"])[0] or "default"
    if name not in served_profiles():
        json_error(client, 404, "Not Found", "unknown_profile", "Unknown profile")
        return None
    return name


def serve_profiles(client, lines):
    if key_refused(client, lines):
        return
    status = status_settings()
    body = {"profiles": served_profiles(), "status": status is not None, "desk": desk_settings() is not None,
            # Status is the screen the app opens on, unless "start": false.
            "status_start": status is not None and status.get("start") is not False,
            "clock": clock_setting()}
    send_response(client, 200, "OK", json.dumps(body), "application/json")


def serve_meta(client, target, lines):
    if key_refused(client, lines):
        return
    query = query_of(target)
    profile = query_profile(client, query)
    if profile is None:
        return
    ids = [i for i in ",".join(query.get("ids") or []).split(",") if i]
    try:
        data = session_meta(profile, ids, (query.get("archived") or [""])[0] == "1")
    except sqlite3.Error as exc:
        log("meta (%s): %s" % (profile, type(exc).__name__))
        data = {"meta": {}, "archived": None}
    # Whether a message into a chat started on a Desktop goes through the gateway (Hermes v0.22+).
    data["desktop_send"] = desktop_send_ok()
    body = json.dumps(data)
    send_response(client, 200, "OK", body, "application/json")


def serve_busy(client, target, lines):
    if key_refused(client, lines):
        return
    query = query_of(target)
    session_id = (query.get("session") or [""])[0]
    if not SESSION_ID.match(session_id):
        send_response(client, 400, "Bad Request", '{"error":{"message":"Bad session id"}}', "application/json")
        return
    profile = query_profile(client, query)
    if profile is None:
        return
    try:
        body = json.dumps(session_busy(session_id, profile_file(profile, "state.db", STATE_DB)))
    except sqlite3.Error as exc:
        log("busy check: %s" % type(exc).__name__)
        body = json.dumps({"busy": None})
    send_response(client, 200, "OK", body, "application/json")


# --- Reactions ------------------------------------------------------------------
# Tapbacks, as in the Hermes desktop app: one emoji per author per message,
# stored in the message row's display_metadata under "reactions" (Hermes's own
# store, so the desktop shows phone reactions and the reverse). Hermes's API
# server does not return or set them, so the proxy reads and writes that one
# field. Gated, like the desktop, on display.message_reactions in the
# profile's config.yaml. A user reaction is announced to the agent once, on
# the next message (the desktop's "[The user reacted ...]" note).

REACTIONS_PATH = "/phone-api/reactions"
REACTIONS_UNSEEN_PATH = "/phone-api/reactions/unseen"
# The six iOS Tapbacks, in Apple's order (the desktop's QUICK_REACTIONS).
QUICK_REACTIONS = ("\u2764\ufe0f", "\U0001f44d", "\U0001f44e", "\U0001f602", "\u203c\ufe0f", "\u2753")
ACTIVE_ROWS = " AND (active = 1 OR compacted = 1)"
_reaction_flags = {}


def reactions_enabled(profile):
    """display.message_reactions from the profile's config.yaml (default off, as in Hermes)."""
    home = profile_home(profile)
    path = os.path.join(home, "config.yaml") if home else ""
    try:
        stamp = os.stat(path).st_mtime
    except OSError:
        return False
    cached = _reaction_flags.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    value = False
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        try:
            import yaml
            display = (yaml.safe_load(text) or {}).get("display")
            value = bool(isinstance(display, dict) and display.get("message_reactions", False))
        except ImportError:
            value = yaml_flag(text, "display", "message_reactions")
    except (OSError, ValueError, AttributeError):
        value = False
    _reaction_flags[path] = (stamp, value)
    return value


def yaml_flag(text, section, key):
    """section.key from config.yaml text as a bool, for a Python without PyYAML.

    Reads the top-level section line by line. Blank lines and comment lines do
    not end it (a real config.yaml has many of both); the next line starting
    at column 0 does. Only the section's own child indent counts, so a nested
    key of the same name is ignored. true/yes/on in any case, with an optional
    trailing comment, is True. As in YAML, the last occurrence wins.
    """
    head = re.compile(r"^%s:\s*(?:#.*)?$" % re.escape(section))
    value, inside, indent = False, False, None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            inside = bool(head.match(line))
            if inside:
                value, indent = False, None
            continue
        if not inside:
            continue
        width = len(line) - len(line.lstrip())
        if indent is None:
            indent = width
        if width != indent or not stripped.startswith(key + ":"):
            continue
        setting = re.split(r"\s+#", stripped[len(key) + 1:], maxsplit=1)[0].strip()
        value = setting.lower() in ("true", "yes", "on")
    return value


def display_meta(raw):
    """display_metadata as a dict. Older rows carry a second JSON string layer."""
    meta = raw
    for _ in range(3):
        if isinstance(meta, bytes):
            meta = meta.decode("utf-8", "replace")
        if not isinstance(meta, str):
            break
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    return meta if isinstance(meta, dict) else None


def reaction_list(meta):
    items = (meta or {}).get("reactions")
    return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []


def public_reactions(items):
    """Emoji and author only. "new": a reaction of yours the agent has not been told about yet."""
    out = []
    for r in items:
        if not r.get("emoji"):
            continue
        row = {"emoji": str(r.get("emoji")), "author": str(r.get("author") or "")}
        if row["author"] == "user" and not r.get("seen"):
            row["new"] = True
        out.append(row)
    return out


def session_rows_scope(conn, session_id):
    """The session ids whose rows a resume of *session_id* shows: its compression lineage."""
    return lineage_ids(conn, lease_root(conn, session_id))


def read_reactions(profile, session_id, row_ids):
    """{row_id: [{emoji, author}]} for the rows of this conversation that carry reactions."""
    ids = [int(i) for i in row_ids if str(i).isdigit()][:500]
    if not ids:
        return {}
    conn = ro_connect(profile_file(profile, "state.db", STATE_DB))
    try:
        scope = session_rows_scope(conn, session_id)
        rows = conn.execute(
            "SELECT id, display_metadata FROM messages WHERE id IN (%s) AND session_id IN (%s)%s "
            "AND display_metadata LIKE '%%reactions%%'" % (",".join("?" * len(ids)), ",".join("?" * len(scope)), ACTIVE_ROWS),
            (*ids, *scope)).fetchall()
    finally:
        conn.close()
    out = {}
    for row_id, raw in rows:
        items = public_reactions(reaction_list(display_meta(raw)))
        if items:
            out[str(row_id)] = items
    return out


def rw_connect(path):
    """Writable, waiting politely for Hermes's own writers."""
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def set_reaction(profile, session_id, row_id, emoji):
    """Tapback semantics: one per author; the same emoji again clears it. None if the row is not this chat's."""
    conn = rw_connect(profile_file(profile, "state.db", STATE_DB))
    try:
        conn.execute("BEGIN IMMEDIATE")
        scope = session_rows_scope(conn, session_id)
        row = conn.execute("SELECT display_metadata FROM messages WHERE id = ? AND session_id IN (%s)%s"
                           % (",".join("?" * len(scope)), ACTIVE_ROWS), (row_id, *scope)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        meta = display_meta(row[0]) or {}
        existing = reaction_list(meta)
        mine = next((r for r in existing if r.get("author") == "user"), None)
        reactions = [r for r in existing if r.get("author") != "user"]
        if emoji and (mine is None or mine.get("emoji") != emoji):
            reactions.append({"emoji": emoji, "author": "user", "at": time.time()})
        if reactions:
            meta["reactions"] = reactions
        else:
            meta.pop("reactions", None)
        conn.execute("UPDATE messages SET display_metadata = ? WHERE id = ?",
                     (json.dumps(meta, ensure_ascii=False) if meta else None, row_id))
        conn.execute("COMMIT")
        return public_reactions(reactions)
    except sqlite3.Error:
        with _suppress():
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def message_text(raw):
    """Plain text of a stored message (content may be a JSON list of parts)."""
    if not isinstance(raw, str):
        return ""
    if raw[:1] in "[{":
        try:
            parts = json.loads(raw)
        except ValueError:
            return raw
        if isinstance(parts, list):
            return " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
    return raw


def take_unseen_reactions(profile, session_id):
    """The user's reactions not yet told to the agent, marked told. Hermes's note text."""
    conn = rw_connect(profile_file(profile, "state.db", STATE_DB))
    notes = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        scope = session_rows_scope(conn, session_id)
        rows = conn.execute("SELECT id, role, content, display_metadata FROM messages WHERE session_id IN (%s)%s "
                            "AND display_metadata LIKE '%%reactions%%' ORDER BY id"
                            % (",".join("?" * len(scope)), ACTIVE_ROWS), tuple(scope)).fetchall()
        for row_id, role, content, raw in rows:
            meta = display_meta(raw)
            changed = False
            for reaction in reaction_list(meta):
                if reaction.get("author") != "user" or reaction.get("seen"):
                    continue
                reaction["seen"] = True
                changed = True
                snippet = message_text(content).strip().replace("\n", " ")
                if len(snippet) > 120:
                    snippet = snippet[:120] + "\u2026"
                whose = "their own" if role == "user" else "your"
                emoji = reaction.get("emoji") or ""
                notes.append('[The user reacted %s to %s message: "%s"]' % (emoji, whose, snippet) if snippet
                             else "[The user reacted %s to %s earlier message]" % (emoji, whose))
            if changed:
                conn.execute("UPDATE messages SET display_metadata = ? WHERE id = ?",
                             (json.dumps(meta, ensure_ascii=False), row_id))
        conn.execute("COMMIT")
    except sqlite3.Error:
        with _suppress():
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return "\n".join(notes)


def serve_reactions(client, target, lines, leftover, method, local):
    if key_refused(client, lines):
        return
    query = query_of(target)
    profile = query_profile(client, query)
    if profile is None:
        return
    enabled = reactions_enabled(profile)
    if method == "GET":
        session_id = (query.get("session") or [""])[0]
        if not SESSION_ID.match(session_id):
            json_error(client, 400, "Bad Request", "bad_request", "Bad session id")
            return
        ids = [i for i in ",".join(query.get("ids") or []).split(",") if i]
        try:
            found = read_reactions(profile, session_id, ids) if enabled else {}
        except sqlite3.Error as exc:
            log("reactions read (%s): %s" % (profile, type(exc).__name__))
            found = {}
        send_response(client, 200, "OK", json.dumps({"enabled": enabled, "reactions": found}, ensure_ascii=False),
                      "application/json")
        return
    try:
        data = json.loads(read_body(client, lines, leftover).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send JSON")
        return
    data = data if isinstance(data, dict) else {}
    session_id = str(data.get("session") or "")
    if not SESSION_ID.match(session_id):
        json_error(client, 400, "Bad Request", "bad_request", "Bad session id")
        return
    if not enabled:
        json_error(client, 409, "Conflict", "reactions_off", "Reactions are off in this profile's settings")
        return
    try:
        if local == REACTIONS_UNSEEN_PATH:
            body = {"notes": take_unseen_reactions(profile, session_id)}
        else:
            row_id, emoji = data.get("row_id"), data.get("emoji")
            if not isinstance(row_id, int) or isinstance(row_id, bool) or row_id <= 0 or \
                    (emoji is not None and emoji not in QUICK_REACTIONS):
                json_error(client, 400, "Bad Request", "bad_request", "Send row_id and one of the six reactions, or null")
                return
            reactions = set_reaction(profile, session_id, row_id, emoji)
            if reactions is None:
                json_error(client, 404, "Not Found", "not_in_session", "That message is not in this chat")
                return
            body = {"row_id": row_id, "reactions": reactions}
    except sqlite3.Error as exc:
        log("reactions write (%s): %s" % (profile, type(exc).__name__))
        json_error(client, 503, "Service Unavailable", "busy", "Hermes is busy writing; try again")
        return
    send_response(client, 200, "OK", json.dumps(body, ensure_ascii=False), "application/json")


# --- Search -----------------------------------------------------------------------
# Hermes's /api/sessions title filter is exact-match only, and its full-text
# search lives on the dashboard behind its own login. The proxy searches one
# profile's titles and message text read-only and returns each hit as its live
# compression tip, newest first. Queries are never logged.

SEARCH_PATH = "/phone-api/search"
SEARCH_LIMIT = 30


def like_term(text):
    return "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"


def lineage_tip(conn, session_id):
    ids = lineage_ids(conn, lease_root(conn, session_id))
    for sid in reversed(ids):
        ended = conn.execute("SELECT end_reason FROM sessions WHERE id = ?", (sid,)).fetchone()
        if ended and ended[0] != "compression":
            return sid
    return ids[-1]


def snippet_around(text, needle, width=110):
    flat = re.sub(r"\s+", " ", text or "").strip()
    at = flat.lower().find(needle.lower())
    if at < 0:
        return flat[:width]
    start = max(0, at - width // 3)
    return ("\u2026" if start else "") + flat[start:start + width] + ("\u2026" if start + width < len(flat) else "")


def search_sessions(profile, text):
    term = like_term(text.lower())
    conn = ro_connect(profile_file(profile, "state.db", STATE_DB))
    try:
        hits = {}  # session id -> snippet ("" for a title hit)
        for (sid,) in conn.execute("SELECT id FROM sessions WHERE lower(COALESCE(title, '')) LIKE ? ESCAPE '\\' "
                                   "ORDER BY started_at DESC LIMIT 200", (term,)):
            hits.setdefault(sid, "")
        for sid, content in conn.execute(
                "SELECT session_id, content FROM messages WHERE role IN ('user', 'assistant')%s "
                "AND content LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT 400" % ACTIVE_ROWS, (term,)):
            if sid not in hits:
                hits[sid] = snippet_around(message_text(content), text)
        tips = {}
        for sid, snippet in hits.items():
            tip = lineage_tip(conn, sid)
            if tip not in tips or (snippet and not tips[tip]):
                tips[tip] = snippet
        if not tips:
            return []
        marks = ",".join("?" * len(tips))
        rows = conn.execute(
            "SELECT id, title, source, started_at, COALESCE(last_activity_at, ended_at, started_at), "
            "COALESCE(archived, 0), COALESCE(pinned, 0), COALESCE(hidden, 0) FROM sessions WHERE id IN (%s)" % marks,
            tuple(tips)).fetchall()
    finally:
        conn.close()
    out = []
    for sid, title, source, started, last, archived, pinned, hidden in rows:
        if hidden and (title or "").strip() != "Bot Chat":
            continue
        out.append({"id": sid, "title": title, "source": source, "started_at": started, "last_active": last,
                    "archived": bool(archived), "pinned": bool(pinned), "preview": tips[sid],
                    "match": "message" if tips[sid] else "title"})
    out.sort(key=lambda r: r["last_active"] or 0, reverse=True)
    return out[:SEARCH_LIMIT]


def serve_search(client, target, lines):
    if key_refused(client, lines):
        return
    query = query_of(target)
    profile = query_profile(client, query)
    if profile is None:
        return
    text = (query.get("q") or [""])[0].strip()
    if not 2 <= len(text) <= 100 or re.search(r"[\x00-\x1f]", text):
        json_error(client, 400, "Bad Request", "bad_request", "Search for 2 to 100 characters")
        return
    try:
        results = search_sessions(profile, text)
    except sqlite3.Error as exc:
        log("search (%s): %s" % (profile, type(exc).__name__))
        results = []
    send_response(client, 200, "OK", json.dumps({"results": results}, ensure_ascii=False), "application/json")


# --- Cron jobs (read-only) ----------------------------------------------------
# Hermes's API server has no cron routes (only the dashboard does, behind its
# own login), so the proxy reads each served profile's cron files directly:
# cron/jobs.json, the run log cron/executions.db, and the saved output
# cron/output/<job>/<YYYY-mm-dd_HH-MM-SS>.md. Nothing here writes or triggers.
CRON_PATH = "/phone-api/cron"
CRON_RUNS_PATH = "/phone-api/cron/runs"
CRON_OUTPUT_PATH = "/phone-api/cron/output"
JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
OUTPUT_NAME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})\.md$")
RUN_SESSION = re.compile(r"_(\d{8})_(\d{6})$")
OUTPUT_MAX = 400 * 1024
CRON_RUNS_MAX = 30
JOB_FIELDS = ("id", "name", "enabled", "state", "paused_at", "paused_reason", "next_run_at", "last_run_at",
              "last_status", "deliver", "no_agent", "skills", "script", "failure_streak", "created_at", "workdir")


def cron_dir(profile):
    home = profile_home(profile)
    return os.path.join(home, "cron") if home else None


def clip(value, limit):
    return value[:limit] if isinstance(value, str) else None


def cron_jobs(profile):
    """The profile's jobs, without anything the list does not need."""
    try:
        with open(os.path.join(cron_dir(profile), "jobs.json"), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else data
    out = []
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict) or not JOB_ID.match(str(job.get("id") or "")):
            continue
        row = {k: job.get(k) for k in JOB_FIELDS}
        schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
        row["schedule"] = clip(job.get("schedule_display") or schedule.get("display") or schedule.get("expr"), 120)
        row["schedule_kind"] = clip(schedule.get("kind"), 20)
        row["last_error"] = clip(job.get("last_error"), 600)
        row["last_delivery_error"] = clip(job.get("last_delivery_error"), 600)
        row["prompt"] = clip(job.get("prompt"), 4000)
        repeat = job.get("repeat") if isinstance(job.get("repeat"), dict) else {}
        row["runs_completed"] = repeat.get("completed")
        row["profile"] = profile
        out.append(row)
    return out


def local_stamp(*parts):
    """Local wall-clock parts (as Hermes names its files) -> epoch seconds."""
    try:
        return time.mktime(tuple(int(p) for p in parts) + (0, 0, -1))
    except (ValueError, OverflowError):
        return None


def iso_stamp(text):
    try:
        return datetime.datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def cron_runs(profile, job_id, limit=CRON_RUNS_MAX):
    """Newest first. Each run joins its run-log row, its output file and, for
    agent jobs, its transcript session, matched by time; any part may be missing."""
    base = cron_dir(profile)
    execs = []
    db = os.path.join(base, "executions.db")
    if os.path.exists(db):
        conn = ro_connect(db)
        try:
            for row in conn.execute(
                    "SELECT status, claimed_at, started_at, finished_at, error, delivery_outcome FROM executions "
                    "WHERE job_id = ? ORDER BY claimed_at DESC LIMIT ?", (job_id, limit)):
                execs.append({"status": row[0], "started": iso_stamp(row[2] or row[1]),
                              "finished": iso_stamp(row[3]), "error": clip(row[4], 600), "delivery": row[5]})
        finally:
            conn.close()
    outputs = []
    try:
        names = os.listdir(os.path.join(base, "output", job_id))
    except OSError:
        names = []
    for name in names:
        match = OUTPUT_NAME.match(name)
        if match:
            outputs.append((local_stamp(*match.groups()), name))
    sessions = []
    state_db = profile_file(profile, "state.db", STATE_DB)
    if os.path.exists(state_db):
        conn = ro_connect(state_db)
        try:
            prefix = "cron_%s_" % job_id
            for (sid,) in conn.execute("SELECT id FROM sessions WHERE source = 'cron' AND id >= ? AND id < ? "
                                       "ORDER BY id DESC LIMIT ?", (prefix, prefix + "\uffff", limit)):
                match = RUN_SESSION.search(sid)
                if match:
                    d, t = match.groups()
                    sessions.append((local_stamp(d[:4], d[4:6], d[6:], t[:2], t[2:4], t[4:]), sid))
        finally:
            conn.close()

    def take(pool, lo, hi):
        best = None
        for item in pool:
            if item[0] is not None and lo <= item[0] <= hi and (best is None or item[0] < best[0]):
                best = item
        if best:
            pool.remove(best)
        return best

    runs = []
    for ex in execs:
        start = ex["started"] or 0
        end = ex["finished"] or start
        out = take(outputs, start - 5, end + 120)
        ses = take(sessions, start - 60, end + 60)
        ex.update({"output": out[1] if out else None, "session": ses[1] if ses else None, "at": start})
        runs.append(ex)
    # Output kept from before the run log existed, or a run the log missed.
    for stamp, name in outputs:
        ses = take(sessions, stamp - 3600, stamp + 5)
        runs.append({"status": None, "started": None, "finished": stamp, "error": None, "delivery": None,
                     "output": name, "session": ses[1] if ses else None, "at": stamp})
    for stamp, sid in sessions:
        runs.append({"status": None, "started": stamp, "finished": None, "error": None, "delivery": None,
                     "output": None, "session": sid, "at": stamp})
    runs.sort(key=lambda r: r["at"] or 0, reverse=True)
    return runs[:limit]


# --- Status screen -------------------------------------------------------------
# Optional. config.json "status": {"enabled": true, "file": "<path>"} turns it
# on. The cards come from that local JSON file, which something on this Mac
# (a monitor, a script) writes: {"updated": "<ISO time>", "cards": [{"id",
# "title", "state": ok|warn|bad|info, "summary", "lines": [...], "link":
# "#s=<session>&p=<profile>"}]}. The proxy adds one card of its own: cron jobs
# whose last run failed. Read-only; nothing here changes anything.

STATUS_PATH = "/phone-api/status"
STATUS_FILE_DEFAULT = os.path.join(ROOT, "status-cards.json")
STATUS_STALE = 5 * 60
STATUS_CARDS_MAX = 12
STATUS_STATES = ("ok", "warn", "bad", "info")
STATUS_LINK = re.compile(r"^#(?:s=[A-Za-z0-9_.:-]{1,128}(?:&p=[A-Za-z0-9_-]{1,64})?|cron(?:=[A-Za-z0-9_-]{1,64}(?:&p=[A-Za-z0-9_-]{1,64})?)?|bots)$")


def clock_setting():
    """config.json "clock": "24h" or "12h" for the page's times, else "" (the
    phone's own default). Read on each request."""
    value = load_settings().get("clock")
    return value if value in ("24h", "12h") else ""


def status_settings():
    """The status block when the screen is on, else None. Read on each request."""
    block = load_settings().get("status")
    if not isinstance(block, dict) or block.get("enabled") is not True:
        return None
    return block


def status_text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def clean_status_card(raw):
    if not isinstance(raw, dict):
        return None
    title = status_text(raw.get("title"), 80)
    if not title:
        return None
    lines = raw.get("lines") if isinstance(raw.get("lines"), list) else []
    link = raw.get("link") if isinstance(raw.get("link"), str) and STATUS_LINK.match(raw["link"]) else ""
    return {"id": re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("id") or ""))[:60] or None,
            "title": title,
            "state": raw.get("state") if raw.get("state") in STATUS_STATES else "info",
            "summary": status_text(raw.get("summary"), 160),
            "lines": [t for t in (status_text(x, 200) for x in lines[:8]) if t],
            "link": link}


def status_file_cards(path):
    """(updated ISO string or None, age seconds or None, cards) from the local file."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None, None, []
    if not isinstance(data, dict):
        return None, None, []
    updated = data.get("updated") if isinstance(data.get("updated"), str) else None
    stamp = iso_stamp(updated) if updated else None
    if stamp is None:
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            stamp = None
    age = (time.time() - stamp) if stamp is not None else None
    cards = [c for c in (clean_status_card(r) for r in (data.get("cards") or [])[:STATUS_CARDS_MAX]
                         if isinstance(data.get("cards"), list)) if c]
    return updated, age, cards


def cron_failed_card(profiles):
    """One card: enabled cron jobs whose last run failed, across the served profiles."""
    failed = []
    for profile in profiles:
        for job in cron_jobs(profile):
            if job.get("enabled") is False or job.get("state") in ("completed", "disabled"):
                continue
            last = str(job.get("last_status") or "").lower()
            # The same rule as the Cron screen's red dot (lists.js jobDot).
            if job.get("state") == "error" or job.get("last_error") or "error" in last or "fail" in last:
                failed.append(job)
    if not failed:
        return {"id": "cron", "title": "Cron jobs", "state": "ok", "summary": "No failed jobs",
                "lines": [], "link": "#cron"}
    lines = []
    for job in failed[:8]:
        who = "" if job.get("profile") in (None, "", "default") else " (%s)" % job["profile"]
        lines.append(status_text("%s%s: %s" % (job.get("name") or job.get("id"), who,
                                                job.get("last_status") or job.get("state") or "failed"), 200))
    return {"id": "cron", "title": "Cron jobs", "state": "bad",
            "summary": "%d failed" % len(failed), "lines": lines,
            "link": "#cron" if len(failed) > 1 else "#cron=%s%s" % (
                failed[0]["id"], "" if failed[0].get("profile") in (None, "", "default") else "&p=" + failed[0]["profile"])}


def alert_when(ts):
    """'Tue Nov 17 07:05 PST': the date and zone the owner uses for times."""
    t = time.localtime(float(ts))
    return "%s %d %s" % (time.strftime("%a %b", t), t.tm_mday, time.strftime("%H:%M %Z", t))


ALERT_KIND_TEXT = {"notify": "", "test": "Test push"}


def alerts_card(now=None):
    """The Status screen's Recent alerts card: the last ALERT_CARD_LINES alerts,
    each line opening its chat when the alert had one."""
    entries = read_alert_log(ALERT_CARD_LINES, now)
    if not entries:
        return {"id": "alerts", "title": "Recent alerts", "state": "ok",
                "summary": "None in %d days" % ALERT_LOG_DAYS, "lines": [], "line_links": [], "link": ""}
    lines, links = [], []
    for e in entries:
        parts = [alert_when(e.get("ts") or 0)]
        title = status_text(e.get("title"), 80)
        if title and title != APP_NAME:
            parts.append(title)
        parts.append(status_text(e.get("body"), 120) or ALERT_KIND_TEXT.get(e.get("kind"), "") or "Alert")
        line = " · ".join(parts)
        if not e.get("ok"):
            line += " (not delivered: %s)" % status_text(e.get("detail"), 80)
        lines.append(status_text(line, 260))
        link = e.get("link") if isinstance(e.get("link"), str) and STATUS_LINK.match(e.get("link") or "") else ""
        links.append(link)
    last = entries[0]
    return {"id": "alerts", "title": "Recent alerts", "state": "info" if last.get("ok") else "bad",
            "summary": "Last " + time.strftime("%a %H:%M", time.localtime(float(last.get("ts") or 0))),
            "lines": lines, "line_links": links, "link": ""}


# --- Desk screen ---------------------------------------------------------------
# Optional. config.json "desk": {"enabled": true, "command": ["/path/to/helper", ...]}
# replaces the Status screen with a Desk screen: recaps of what Hermes sent, the
# chats and their state, a to-do list and a ranked list (the owner's own desk app
# supplies all four). The proxy runs the helper with one extra argument:
#   <command...> snapshot          stdout: the screen's JSON
#   <command...> action  < JSON    stdout: {"ok": ...}
# No shell, no network; the helper runs as this user with a time limit. The proxy
# adds the Status screen's own two cards (Recent alerts, Cron jobs) to the snapshot.

DESK_PATH = "/phone-api/desk"
DESK_ACTION_PATH = "/phone-api/desk/action"
DESK_SNAPSHOT_TIMEOUT = 20
DESK_ACTION_TIMEOUT = 120  # an action may ask the model for a summary
DESK_OUT_MAX = 2 * 1024 * 1024
DESK_IN_MAX = 16 * 1024


def desk_settings():
    """The desk block when the screen is on and has a usable command, else None. Read on each request."""
    block = load_settings().get("desk")
    if not isinstance(block, dict) or block.get("enabled") is not True:
        return None
    cmd = block.get("command")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
        return None
    return block


def run_desk(mode, payload=None):
    """(ok, dict) from the desk helper. Never raises."""
    block = desk_settings()
    if block is None:
        return False, {"error": "The Desk screen is turned off on the Mac."}
    cmd = [os.path.expanduser(c) for c in block["command"]] + [mode]
    try:
        proc = subprocess.run(cmd, input=json.dumps(payload or {}).encode("utf-8"), capture_output=True,
                              timeout=DESK_ACTION_TIMEOUT if mode == "action" else DESK_SNAPSHOT_TIMEOUT,
                              cwd=ROOT, check=False)
    except subprocess.TimeoutExpired:
        return False, {"error": "The Desk helper took too long."}
    except OSError as exc:
        return False, {"error": "The Desk helper could not start: %s" % exc.strerror}
    out = proc.stdout[:DESK_OUT_MAX + 1]
    if len(out) > DESK_OUT_MAX:
        return False, {"error": "The Desk helper sent too much."}
    try:
        data = json.loads(out.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False, {"error": "The Desk helper sent no JSON (exit %s)." % proc.returncode}
    if not isinstance(data, dict):
        return False, {"error": "The Desk helper sent no JSON object."}
    return True, data


def serve_desk(client, lines):
    if key_refused(client, lines):
        return
    ok, data = run_desk("snapshot")
    if not ok:
        send_response(client, 502, "Bad Gateway", json.dumps({"error": {"code": "desk_failed", "message": data["error"]}}),
                      "application/json")
        return
    data["phone_cards"] = [alerts_card(), cron_failed_card(served_profiles())]
    send_response(client, 200, "OK", json.dumps(data), "application/json")


def serve_desk_action(client, lines, leftover):
    if key_refused(client, lines):
        return
    try:
        raw = read_body(client, lines, leftover)
        if len(raw) > DESK_IN_MAX:
            raise ValueError("too big")
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send one JSON object")
        return
    if not isinstance(body, dict) or not isinstance(body.get("action"), str):
        json_error(client, 400, "Bad Request", "bad_request", "Send one JSON object with an action")
        return
    # Logged without its content (task text, ids).
    log("desk action: %s" % re.sub(r"[^a-z_]", "", body["action"])[:30])
    ok, data = run_desk("action", body)
    if not ok:
        json_error(client, 502, "Bad Gateway", "desk_failed", data["error"])
        return
    send_response(client, 200, "OK", json.dumps(data), "application/json")


def status_body():
    block = status_settings()
    if block is None:
        return {"enabled": False, "cards": []}
    path = os.path.expanduser(str(block.get("file") or STATUS_FILE_DEFAULT))
    updated, age, cards = status_file_cards(path)
    cards.append(alerts_card())
    cards.append(cron_failed_card(served_profiles()))
    return {"enabled": True, "updated": updated, "stale": age is None or age > STATUS_STALE, "cards": cards}


def serve_status(client, lines):
    if key_refused(client, lines):
        return
    send_response(client, 200, "OK", json.dumps(status_body()), "application/json")


def cron_output(profile, job_id, name):
    """(text, truncated) or None. Only a file named like Hermes's own output."""
    if not JOB_ID.match(job_id or "") or not OUTPUT_NAME.match(name or ""):
        return None
    folder = os.path.realpath(os.path.join(cron_dir(profile), "output", job_id))
    path = os.path.realpath(os.path.join(folder, name))
    if os.path.dirname(path) != folder:
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(OUTPUT_MAX + 1)
    except OSError:
        return None
    return raw[:OUTPUT_MAX].decode("utf-8", "replace"), len(raw) > OUTPUT_MAX


def cron_profiles(client, query):
    name = (query.get("profile") or ["default"])[0] or "default"
    if name == "all":
        return served_profiles()
    profile = query_profile(client, query)
    return None if profile is None else [profile]


def serve_cron(client, target, lines, local):
    if key_refused(client, lines):
        return
    query = query_of(target)
    try:
        if local == CRON_PATH:
            profiles = cron_profiles(client, query)
            if profiles is None:
                return
            jobs = []
            for profile in profiles:
                jobs.extend(cron_jobs(profile))
            body = {"jobs": jobs}
        else:
            profile = query_profile(client, query)
            if profile is None:
                return
            job_id = (query.get("job") or [""])[0]
            if not JOB_ID.match(job_id):
                json_error(client, 400, "Bad Request", "bad_job", "Bad job id")
                return
            if local == CRON_RUNS_PATH:
                body = {"runs": cron_runs(profile, job_id)}
            else:
                found = cron_output(profile, job_id, (query.get("file") or [""])[0])
                if found is None:
                    json_error(client, 404, "Not Found", "no_output", "No such output")
                    return
                body = {"text": found[0], "truncated": found[1]}
    except sqlite3.Error as exc:
        log("cron read: %s" % type(exc).__name__)
        json_error(client, 503, "Service Unavailable", "cron_unreadable", "Could not read the cron files")
        return
    send_response(client, 200, "OK", json.dumps(body), "application/json")


# --- Pictures and files -------------------------------------------------------
# Saved where the desktop app saves its own: a picture under <profile
# home>/images (named phone_<time>_<random>.<type>, type judged by its bytes),
# any other file under <profile home>/attachments with its own name (-2, -3 if
# taken). Never overwrites; files are 600. Their paths go into the message, so
# Hermes can open them and both apps can show them from history.
# /phone-api/media hands one image file on this Mac to the page: only real
# images (judged by their first bytes, not the name), only under the home folder
# or a temp folder, and only through the same login and Face ID gate as every
# other endpoint. Paths and file names are never logged.

UPLOAD_PATH = "/phone-api/upload"
MEDIA_PATH = "/phone-api/media"
UPLOAD_MAX = 15 * 1024 * 1024
ATTACH_MAX = 25 * 1024 * 1024  # the desktop app's limit
MEDIA_MAX = 25 * 1024 * 1024
IMAGE_DIR = "images"
ATTACH_DIR = "attachments"
HEIF_BRANDS = (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1")


def image_kind(head):
    """(content type, extension) judged from a file's first bytes, or None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "webp"
    if head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS:
        return "image/heic", "heic"
    return None


def media_roots():
    roots = [os.path.expanduser("~"), "/tmp", "/private/tmp", "/private/var/folders", tempfile.gettempdir()]
    return [os.path.realpath(r) for r in roots]


def under(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def media_file(raw):
    """(real path, content type) of an image this page may show, or None."""
    if not raw or "\x00" in raw:
        return None
    raw = os.path.expanduser(raw)
    if not os.path.isabs(raw):
        return None
    path = os.path.realpath(raw)
    if not any(under(path, root) for root in media_roots()):
        return None
    if under(path, os.path.realpath(os.path.expanduser("~/.ssh"))):
        return None
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MEDIA_MAX:
            return None
        with open(path, "rb") as handle:
            kind = image_kind(handle.read(32))
    except OSError:
        return None
    return (path, kind[0]) if kind else None


def serve_media(client, target, lines):
    if key_refused(client, lines):
        return
    found = media_file((query_of(target).get("path") or [""])[0])
    data = None
    if found:
        try:
            with open(found[0], "rb") as handle:
                data = handle.read(MEDIA_MAX + 1)
        except OSError:
            data = None
    # Checked again on the bytes actually sent: the file may have changed.
    if not data or len(data) > MEDIA_MAX or image_kind(data[:32]) is None:
        json_error(client, 404, "Not Found", "no_image", "No such image")
        return
    send_response(client, 200, "OK", data, image_kind(data[:32])[0])


def read_exact(client, leftover, length):
    body = bytearray(leftover[:length] if leftover else b"")
    client.settimeout(60)
    while len(body) < length:
        chunk = client.recv(min(BODY_CHUNK, length - len(body)))
        if not chunk:
            raise ValueError("short body")
        body += chunk
    return bytes(body)


def clean_name(raw):
    """A file name safe to create: last path part, no control characters, no leading dots."""
    name = os.path.basename(str(raw or "").replace("\\", "/"))
    name = re.sub(r"[\x00-\x1f\x7f/:]+", "_", name).strip().lstrip(".").strip()
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:110] + dot + ext[:9]) if dot and len(ext) <= 9 else name[:120]
    return name or "attachment"


def write_new(folder, name, data):
    """Create folder/name (or name-2, name-3...) without overwriting anything. Mode 600."""
    if not os.path.isdir(folder):
        os.makedirs(folder, mode=0o700, exist_ok=True)
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, dot, ext = name, "", ""
    for n in range(1, 1000):
        candidate = name if n == 1 else "%s-%d%s%s" % (stem, n, dot, ext)
        path = os.path.join(folder, candidate)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:
            with _suppress():
                os.remove(path)
            raise
        return path, candidate
    raise OSError("no free name")


def save_upload(profile, data, kind):
    """A picture, into <profile home>/images like the desktop app's own images."""
    name = "phone_%s_%s.%s" % (time.strftime("%Y%m%d_%H%M%S"), os.urandom(3).hex(), kind[1])
    return write_new(os.path.join(profile_home(profile), IMAGE_DIR), name, data)


def save_attachment(profile, data, name):
    """Any other file, into <profile home>/attachments under its own name, like the desktop app."""
    return write_new(os.path.join(profile_home(profile), ATTACH_DIR), clean_name(name), data)


def serve_upload(client, target, lines, leftover):
    if key_refused(client, lines):
        return
    query = query_of(target)
    profile = query_profile(client, query)
    if profile is None:
        return
    as_file = (query.get("kind") or ["image"])[0] == "file"
    limit = ATTACH_MAX if as_file else UPLOAD_MAX
    what = "file" if as_file else "photo"
    _fields, _names, length, chunked = header_map(lines)
    if chunked or length is None:
        json_error(client, 411, "Length Required", "length_required", "Send the %s with a length" % what)
        return
    if length > limit:
        json_error(client, 413, "Payload Too Large", "too_large",
                   "That %s is too large (limit %d MB)" % (what, limit // (1024 * 1024)))
        return
    if not length:
        json_error(client, 400, "Bad Request", "empty", "No %s was sent" % what)
        return
    data = read_exact(client, leftover, length)
    kind = image_kind(data[:32])
    if not as_file and kind is None:
        json_error(client, 415, "Unsupported Media Type", "not_image", "That file is not a picture")
        return
    try:
        if as_file:
            path, name = save_attachment(profile, data, (query.get("name") or [""])[0])
        else:
            path, name = save_upload(profile, data, kind)
    except OSError as exc:
        log("upload: %s" % type(exc).__name__)
        json_error(client, 507, "Insufficient Storage", "not_saved", "Could not save the %s" % what)
        return
    if not as_file:
        remember_upload(profile, path)
    log("upload: %s, %d bytes" % (what, len(data)))
    body = {"path": path, "name": name, "size": len(data),
            "type": kind[0] if kind else "application/octet-stream"}
    send_response(client, 201, "Created", json.dumps(body), "application/json")


# --- Desktop chats on Hermes v0.22+ -------------------------------------------
# Hermes v0.22.5 refuses an HTTP turn (/v1/runs and the rest) in any chat whose
# source is not api_server or bot_room, so the phone cannot post into a chat
# started on a Desktop that way. POST /phone-api/desktop-send?profile=<p> hands
# the message to desktop_send.py, which admits it through the gateway's own
# WebSocket, the way the Desktop does. The helper runs as a subprocess on
# Hermes's Python (scripts/py -I) with that profile's HERMES_HOME, so no Hermes
# module loads in this process. It answers once the message is queued; the
# page then follows the reply through /phone-api/busy and the saved history.
# Only pictures this proxy saved through /phone-api/upload may be passed on.
# One log line per send, with no text, paths or session id.
# /phone-api/meta says "desktop_send": true only when Hermes's Python can import
# hermes_cli.gateway_client (v0.22+); on older Hermes nothing changes.
# config.json "desktop_image_refs": true also adds the phone's @image: lines to
# the text (off by default: the model may then see each picture twice).

DESKTOP_SEND_PATH = "/phone-api/desktop-send"
DESKTOP_HELPER = os.path.join(ROOT, "desktop_send.py")
DESKTOP_TIMEOUT = 75        # the helper's own deadline is 60 s
DESKTOP_CHECK_TIMEOUT = 30
DESKTOP_CHECK_TTL = 300     # a Hermes update can add or remove the client
DESKTOP_BODY_MAX = 256 * 1024
DESKTOP_TEXT_MAX = 200000
DESKTOP_PICTURES_MAX = 8
UPLOADED_TTL = 24 * 3600
UPLOADED_MAX = 500
_UPLOADED = {}              # real path -> (profile, time saved)
_UPLOADED_LOCK = threading.Lock()
_DESKTOP_CAP = {"at": None, "ok": False}
_DESKTOP_CAP_LOCK = threading.Lock()


def remember_upload(profile, path):
    now = time.time()
    with _UPLOADED_LOCK:
        for old in [p for p, (_n, t) in _UPLOADED.items() if now - t > UPLOADED_TTL]:
            del _UPLOADED[old]
        while len(_UPLOADED) >= UPLOADED_MAX:
            del _UPLOADED[min(_UPLOADED, key=lambda p: _UPLOADED[p][1])]
        _UPLOADED[os.path.realpath(path)] = (profile, now)


def uploaded_picture(profile, raw):
    """The real path of a picture /phone-api/upload saved for *profile*, or None."""
    if not isinstance(raw, str) or not raw or "\x00" in raw or not os.path.isabs(raw):
        return None
    path = os.path.realpath(raw)
    with _UPLOADED_LOCK:
        entry = _UPLOADED.get(path)
    if not entry or entry[0] != profile or time.time() - entry[1] > UPLOADED_TTL:
        return None
    if not under(path, os.path.realpath(os.path.join(profile_home(profile), IMAGE_DIR))):
        return None
    return path if os.path.isfile(path) else None


def helper_env(profile):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_SESSION_")}
    env["HERMES_HOME"] = os.path.abspath(profile_home(profile))
    env.setdefault("HERMES_AGENT_DIR", os.path.join(HERMES_HOME, "hermes-agent"))
    # This process already runs on Hermes's Python; scripts/py need not look it up again.
    env.setdefault("PHONE_APP_PYTHON", sys.executable)
    return env


def run_helper(profile, args, request, timeout):
    """desktop_send.py's JSON answer, or None (no answer in time, or not JSON).
    Its stderr is dropped: Hermes's own logging must not reach serve.log."""
    command = ["/bin/bash", os.path.join(ROOT, "scripts", "py"), "-I", DESKTOP_HELPER] + list(args)
    try:
        proc = subprocess.run(command, input=json.dumps(request).encode("utf-8"), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout, env=helper_env(profile), cwd=ROOT)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    return answer if isinstance(answer, dict) else None


def desktop_send_ok():
    """Whether this Hermes has the gateway client (v0.22+). Checked in a
    subprocess, kept for DESKTOP_CHECK_TTL."""
    with _DESKTOP_CAP_LOCK:
        now = time.monotonic()
        if _DESKTOP_CAP["at"] is None or now - _DESKTOP_CAP["at"] > DESKTOP_CHECK_TTL:
            answer = run_helper("default", ["--check"], {}, DESKTOP_CHECK_TIMEOUT)
            _DESKTOP_CAP["ok"] = bool(answer and answer.get("ok") is True)
            _DESKTOP_CAP["at"] = now
        return _DESKTOP_CAP["ok"]


def read_desktop_body(client, lines, leftover):
    _fields, _names, length, chunked = header_map(lines)
    if chunked or length is None or length > DESKTOP_BODY_MAX:
        raise ValueError("body length")
    return read_exact(client, leftover, length)


DESKTOP_STATUS = {
    "invalid_params": (400, "Bad Request"),
    "picture_unreadable": (400, "Bad Request"),
    "not_found": (404, "Not Found"),
    "gateway_unavailable": (502, "Bad Gateway"),
    "no_gateway_client": (501, "Not Implemented"),
    "unconfirmed": (504, "Gateway Timeout"),
}


def serve_desktop_send(client, target, lines, leftover):
    if key_refused(client, lines):
        return
    profile = query_profile(client, query_of(target))
    if profile is None:
        return
    try:
        data = json.loads(read_desktop_body(client, lines, leftover).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send JSON with session_id, text and pictures")
        return
    data = data if isinstance(data, dict) else {}
    session_id = data.get("session_id")
    text = data.get("text") if isinstance(data.get("text"), str) else ""
    raw = data.get("pictures") if isinstance(data.get("pictures"), list) else []
    if not isinstance(session_id, str) or not SESSION_ID.match(session_id):
        json_error(client, 400, "Bad Request", "bad_session", "Bad session id")
        return
    if len(text) > DESKTOP_TEXT_MAX or len(raw) > DESKTOP_PICTURES_MAX:
        json_error(client, 413, "Payload Too Large", "too_large", "That message is too large")
        return
    pictures = [uploaded_picture(profile, p) for p in raw]
    if not all(pictures):
        log("desktop send: refused, picture not from upload")
        json_error(client, 400, "Bad Request", "not_uploaded", "A picture was not sent from this page")
        return
    if not text.strip() and not pictures:
        json_error(client, 400, "Bad Request", "empty", "Nothing to send")
        return
    if not desktop_send_ok():
        json_error(client, 501, "Not Implemented", "no_gateway_client",
                   "This Hermes cannot take phone messages into Desktop chats (it needs v0.22 or newer)")
        return
    request = {"session_id": session_id, "text": text, "pictures": pictures,
               "image_refs": load_settings().get("desktop_image_refs") is True}
    answer = run_helper(profile, [], request, DESKTOP_TIMEOUT)
    if answer is None:
        answer = {"ok": False, "reason": "unconfirmed",
                  "message": "Hermes did not confirm the message. It may still arrive, "
                             "so check the chat before sending it again."}
    reason = answer.get("reason") if isinstance(answer.get("reason"), str) else "request_failed"
    reason = reason if re.match(r"^[A-Za-z0-9_]{1,80}$", reason) else "request_failed"
    count = len(pictures)
    log("desktop send: %s, %d picture%s" % ("queued" if answer.get("ok") else "refused " + reason,
                                            count, "" if count == 1 else "s"))
    if answer.get("ok"):
        body = {"ok": True, "admission_id": str(answer.get("admission_id") or ""),
                "status": str(answer.get("status") or ""), "session_id": str(answer.get("session_id") or session_id)}
        send_response(client, 202, "Accepted", json.dumps(body), "application/json")
        return
    status, phrase = DESKTOP_STATUS.get(reason, (409, "Conflict"))
    message = answer.get("message") if isinstance(answer.get("message"), str) else ""
    json_error(client, status, phrase, reason, message[:300] or "Hermes refused the message (%s)." % reason)


# --- Face ID (passkey) ---------------------------------------------------------
# faceid.py holds the checks. Before a passkey is enrolled nothing here changes
# how the page works. After, every API request needs the unlock cookie, the
# key is added on this side, and Allow once needs a Face ID signature bound to
# that one approval. Deny never needs Face ID: refusing is always safe.
#
# config.json "faceid_grace_minutes" (0-15, default 0): the page may leave the
# screen and come back within that many minutes without Face ID. The page
# says /auth/away when it leaves and /auth/back when it returns; the Mac keeps
# the time and refuses the session once the grace is past, so a page iOS
# kills in the background leaves no live unlock behind. 0 = lock on leaving.
FACEID_GRACE_MAX = 15


def faceid_grace_s(settings=None):
    """Seconds from faceid_grace_minutes: an integer 0-15, anything else 0."""
    value = (load_settings() if settings is None else settings).get("faceid_grace_minutes")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return 0
    return min(value, FACEID_GRACE_MAX) * 60


# --- Web Push -------------------------------------------------------------------
# The page subscribes the Home Screen app here; alerts then go out through the
# "webpush" channel (see Alerts). The endpoint a phone sends is checked against
# the known push services before it is stored, because this Mac posts to it.

PUSH_KEY_PATH = "/phone-api/push/key"
PUSH_SUBSCRIBE_PATH = "/phone-api/push/subscribe"
PUSH_UNSUBSCRIBE_PATH = "/phone-api/push/unsubscribe"
PUSH_TEST_PATH = "/phone-api/push/test"
PUSH_PATHS = (PUSH_KEY_PATH, PUSH_SUBSCRIBE_PATH, PUSH_UNSUBSCRIBE_PATH, PUSH_TEST_PATH)


def push_base(config):
    """The page's own https address (alerts.url): where a tapped alert opens."""
    url = str((config or {}).get("url") or "")
    return url if url.startswith("https://") else ""


def push_subject(config):
    """VAPID contact: alerts.subject, else the page's origin. Apple refuses
    made-up contacts, so a bad one means no web push."""
    subject = str((config or {}).get("subject") or "")
    if not subject and push_base(config):
        subject = webpush.audience(push_base(config))
    return subject if webpush.subject_ok(subject) else ""


def serve_push(client, target, lines, leftover, method, local):
    if key_refused(client, lines):
        return
    settings = load_settings().get("alerts")
    settings = settings if isinstance(settings, dict) else {}
    try:
        if local == PUSH_KEY_PATH and method == "GET":
            endpoint = (query_of(target).get("endpoint") or [""])[0]
            json_ok(client, {
                "public_key": webpush.public_key(),
                "subscribed": bool(endpoint) and webpush.is_subscribed(endpoint),
                "ready": bool(push_base(settings) and push_subject(settings)),
                "channel": str(settings.get("channel") or "none"),
            })
            return
        if method != "POST":
            json_error(client, 405, "Method Not Allowed", "bad_method", "Use POST")
            return
        try:
            data = json.loads(read_body(client, lines, leftover).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            json_error(client, 400, "Bad Request", "bad_request", "Send JSON")
            return
        if not isinstance(data, dict):
            data = {}
        if local == PUSH_SUBSCRIBE_PATH:
            if not webpush.add_subscription(data.get("subscription")):
                json_error(client, 400, "Bad Request", "bad_subscription", "That push subscription was not accepted.")
                return
            log("web push: phone subscribed")
            json_ok(client, {"ok": True})
        elif local == PUSH_UNSUBSCRIBE_PATH:
            if webpush.remove_subscription(str(data.get("endpoint") or "")):
                log("web push: phone unsubscribed")
            json_ok(client, {"ok": True})
        elif local == PUSH_TEST_PATH:
            endpoint = str(data.get("endpoint") or "")
            if not webpush.is_subscribed(endpoint):
                json_error(client, 409, "Conflict", "not_subscribed", "This phone is not subscribed. Turn notifications on first.")
                return
            subject = push_subject(settings)
            if not subject:
                json_error(client, 409, "Conflict", "no_subject",
                           "Set alerts.url in config.json to this page's https address first.")
                return
            message = webpush.declarative(APP_NAME, "Test notification. Tap to open.", push_base(settings))
            sent, problems = webpush.send_all(message, subject, only=endpoint)
            log("web push test: %s" % ("sent" if sent else "failed: " + "; ".join(problems)))
            record_alert("test", "webpush", APP_NAME, "Test notification. Tap to open.", "", "", False,
                         bool(sent), "sent" if sent else "failed: " + "; ".join(problems))
            json_ok(client, {"sent": sent, "problems": problems})
        else:
            json_error(client, 404, "Not Found", "not_found", "Unknown")
    except ImportError:
        log("web push: cryptography package missing")
        json_error(client, 503, "Service Unavailable", "push_unavailable", "Web push needs the cryptography package.")


AUTH_PREFIX = "/phone-api/auth/"
# Answered here, not by Hermes: no key goes out for them.
LOCAL_API = (BUSY_PATH, ACTIVE_PATH, DECIDE_PATH, PROFILES_PATH, META_PATH,
             CRON_PATH, CRON_RUNS_PATH, CRON_OUTPUT_PATH, UPLOAD_PATH, MEDIA_PATH,
             REACTIONS_PATH, REACTIONS_UNSEEN_PATH, SEARCH_PATH, DESKTOP_SEND_PATH, STATUS_PATH,
             CLARIFY_PATH, DESK_PATH, DESK_ACTION_PATH) + PUSH_PATHS
# Polls that must not keep a Face ID session awake.
BACKGROUND = (BUSY_PATH, ACTIVE_PATH, PROFILES_PATH, META_PATH, STATUS_PATH, DESK_PATH)
RUN_APPROVAL = re.compile(r"^/v1/runs/([A-Za-z0-9_.:-]{1,128})/approval$")


def server_key():
    key = read_env(os.path.join(HERMES_HOME, ".env"), ("API_SERVER_KEY",)).get("API_SERVER_KEY", "")
    return key if key and all(32 < ord(ch) < 127 for ch in key) else ""


def origin_ok(lines):
    config = faceid.load_config()
    sent = [line.partition(b":")[2].strip().decode("iso-8859-1") for line in lines
            if line.partition(b":")[0].strip().lower() == b"origin"]
    return bool(config) and len(sent) == 1 and sent[0] == config["origin"]


def locked(client):
    json_error(client, 401, "Unauthorized", "locked", "Locked. Unlock with Face ID.")


def json_ok(client, data, cookies=()):
    send_response(client, 200, "OK", json.dumps(data), "application/json",
                  ["Set-Cookie: " + c for c in cookies])


COVER_SIGNALS = ("blur", "pagehide", "hidden")


def away_note(query):
    """serve.log text for /auth/away?via=&ms=: which leave signal put the
    page's privacy cover up first, and how many ms before the page was hidden.
    Only the fixed signal names and an integer 0-60000 get through."""
    query = query or {}
    via = (query.get("via") or [""])[0]
    note = "cover via %s" % (via if via in COVER_SIGNALS else "unknown")
    ms = (query.get("ms") or [""])[0]
    if 0 < len(ms) <= 5 and ms.isascii() and ms.isdigit() and int(ms) <= 60000:
        note += ", %d ms early" % int(ms)
    return note


def serve_auth(client, method, local, lines, leftover, query=None):
    name = local[len(AUTH_PREFIX):]
    token = faceid.cookie_token(lines)
    grace = faceid_grace_s()
    if name == "status" and method == "GET":
        config = faceid.load_config()
        status = {"configured": config is not None,
                  "enrolled": bool(config and config["credentials"]),
                  "setup_open": faceid.setup_open(),
                  "unlocked": faceid.session_valid(token, grace=grace),
                  "grace_s": grace}
        json_ok(client, status)
        return
    if method != "POST":
        json_error(client, 405, "Method Not Allowed", "bad_method", "Use POST")
        return
    try:
        raw = read_body(client, lines, leftover) if name not in ("logout", "away", "back") else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send JSON")
        return
    if not isinstance(data, dict):
        data = {}
    try:
        if name == "register/options":
            if not faceid.check_setup_code(data.get("code")):
                log("face id setup: wrong or expired code")
                json_error(client, 403, "Forbidden", "bad_code", "That setup code is wrong or expired.")
                return
            json_ok(client, faceid.registration_options())
        elif name == "register":
            faceid.finish_registration(data.get("credential"))
            log("face id: passkey enrolled")
            json_ok(client, {"ok": True}, [faceid.session_cookie(faceid.new_session())])
        elif name == "login/options":
            json_ok(client, faceid.assertion_options("login", "login"))
        elif name == "login":
            faceid.verify_assertion(data.get("credential"), "login", "login")
            log("face id: unlocked")
            faceid.drop_session(token)
            json_ok(client, {"ok": True}, [faceid.session_cookie(faceid.new_session())])
        elif name == "approve/options":
            if not faceid.session_valid(token, touch=True, grace=grace):
                locked(client)
                return
            kind = data.get("kind")
            if kind not in ("desktop", "run"):
                raise faceid.AuthError("bad kind")
            json_ok(client, faceid.assertion_options(
                "approve", faceid.binding_for_approval(kind, data.get("run_id"), data.get("request_id"))))
        elif name == "logout":
            faceid.drop_session(token)
            json_ok(client, {"ok": True}, [faceid.clear_cookie()])
        elif name == "away":
            faceid.mark_away(token, grace)
            log("face id: away (%s)" % away_note(query))
            json_ok(client, {"ok": True})
        elif name == "back":
            if not faceid.mark_back(token, grace):
                locked(client)
                return
            log("face id: back")
            json_ok(client, {"ok": True})
        else:
            json_error(client, 404, "Not Found", "not_found", "Unknown")
    except faceid.AuthError as exc:
        log("face id %s refused: %s" % (name, exc))
        json_error(client, 403, "Forbidden", "faceid_failed", "Face ID check failed.")
    except ImportError:
        log("face id: cryptography package missing")
        json_error(client, 503, "Service Unavailable", "faceid_unavailable", "Face ID check is not installed.")


def serve_run_approval(client, head, local, lines, leftover, upstream_addr, api_key):
    """A phone run's approval in Face ID mode: Allow once or Deny only, one
    request, and Allow once must carry a Face ID signature for that request."""
    run_id = RUN_APPROVAL.match(local).group(1)
    try:
        data = json.loads(read_body(client, lines, leftover).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        json_error(client, 400, "Bad Request", "bad_request", "Send JSON with choice")
        return
    if not isinstance(data, dict):
        data = {}
    choice = data.get("choice")
    request_id = data.get("request_id") if isinstance(data.get("request_id"), str) else ""
    if choice not in PHONE_CHOICES:
        json_error(client, 400, "Bad Request", "bad_request", "Only Allow once or Deny can be sent from the phone")
        return
    if choice == "once":
        try:
            faceid.verify_assertion(data.get("assertion"), "approve",
                                    faceid.binding_for_approval("run", run_id, request_id))
        except faceid.AuthError as exc:
            log("run approval refused: %s" % exc)
            json_error(client, 403, "Forbidden", "faceid_required", "Face ID check failed. Try again.")
            return
    generation = data.get("execution_generation")
    if type(generation) is int and request_id:
        # Hermes v0.23+ answers a prompt only with exactly these three fields.
        forward = {"request_id": request_id, "execution_generation": generation, "choice": choice}
    else:
        forward = {"choice": choice, "request_id": request_id} if request_id else {"choice": choice}
    body = json.dumps(forward).encode()
    method, target, _lines = split_request(head)
    out = [("%s %s HTTP/1.1" % (method, target)).encode("ascii"), b"Content-Type: application/json",
           b"Content-Length: %d" % len(body)]
    for line in lines:
        name = line.partition(b":")[0].strip().lower()
        if name in (b"accept", b"idempotency-key"):
            out.append(line)
    proxy(client, b"\r\n".join(out) + b"\r\n\r\n", body, upstream_addr, api_key)


def handle_client(client, upstream_addr=UPSTREAM):
    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        head, leftover = read_headers(client)
        if head is None:
            return
        method, target, lines = split_request(head)
        path = origin_target(target).split("?", 1)[0]
        login = request_login(lines)
        if not login or login not in allowed_logins():
            # The login itself is not logged.
            log("%s %s refused, %s" % (method, path, "wrong login" if login else "no login"))
            send_response(client, 403, "Forbidden", "This page is limited to its owner's Tailscale login.\n")
            return
        local = mounted_target(target).split("?", 1)[0]
        if method not in ("GET", "HEAD") and faceid.enrolled() and not origin_ok(lines):
            # Cookies are per host, not per port: the dashboard on :443 is
            # "same-site" with this page. Only this page may change anything.
            log("%s %s refused, wrong origin" % (method, path))
            json_error(client, 403, "Forbidden", "bad_origin", "Wrong origin")
            return
        if local.startswith(AUTH_PREFIX):
            serve_auth(client, method, local, lines, leftover, query_of(target))
            return
        # /p/<profile>/... goes to that profile on the same Hermes listener,
        # with that profile's key. "rest" is the path inside the profile.
        profile, rest = split_profile(local)
        if profile is None:
            log("%s %s refused, unknown profile" % (method, path))
            json_error(client, 404, "Not Found", "unknown_profile", "Unknown profile")
            return
        api_key = None
        local_api = local in LOCAL_API
        if faceid.enrolled() and not page_request(method, target):
            token = faceid.cookie_token(lines)
            # Background polls do not count as use, so an idle page still locks.
            background = local in BACKGROUND or (method == "GET" and (rest.startswith("/v1/runs/") or local == REACTIONS_PATH))
            if not faceid.session_valid(token, touch=not background, grace=faceid_grace_s()):
                locked(client)
                return
            if not local_api:
                api_key = profile_key(profile)
                if not api_key:
                    send_response(client, 503, "Service Unavailable",
                                  '{"error":{"message":"No API key configured"}}', "application/json")
                    return
                if method == "POST" and RUN_APPROVAL.match(rest):
                    serve_run_approval(client, head, rest, lines, leftover, upstream_addr, api_key)
                    return
        elif profile != "default" and not local_api and not page_request(method, target):
            # API-key mode: the page holds the default profile's key. Check it
            # here, then send the request on with this profile's own key.
            if key_refused(client, lines):
                return
            api_key = profile_key(profile)
        if local == BUSY_PATH and method == "GET":
            # Polled every few seconds; not logged, to keep serve.log readable.
            serve_busy(client, target, lines)
            return
        if local == ACTIVE_PATH and method == "GET":
            serve_active(client, lines, target)
            return
        if local == PROFILES_PATH and method == "GET":
            serve_profiles(client, lines)
            return
        if local == META_PATH and method == "GET":
            serve_meta(client, target, lines)
            return
        if local in (CRON_PATH, CRON_RUNS_PATH, CRON_OUTPUT_PATH) and method == "GET":
            serve_cron(client, target, lines, local)
            return
        if local == STATUS_PATH and method == "GET":
            serve_status(client, lines)
            return
        if local == DESK_PATH and method == "GET":
            # Polled while the Desk screen is open; not logged.
            serve_desk(client, lines)
            return
        if local == DESK_ACTION_PATH and method == "POST":
            serve_desk_action(client, lines, leftover)
            return
        if local == DECIDE_PATH and method == "POST":
            serve_decide(client, lines, leftover)
            return
        if local == CLARIFY_PATH and method == "POST":
            serve_clarify(client, lines, leftover)
            return
        # Not logged: reaction reads are polled, and a search query is chat text.
        if (local == REACTIONS_PATH and method in ("GET", "POST")) or (local == REACTIONS_UNSEEN_PATH and method == "POST"):
            serve_reactions(client, target, lines, leftover, method, local)
            return
        if local == SEARCH_PATH and method == "GET":
            serve_search(client, target, lines)
            return
        if local == UPLOAD_PATH and method == "POST":
            serve_upload(client, target, lines, leftover)
            return
        if local == DESKTOP_SEND_PATH and method == "POST":
            # Logged inside: one line, without the text, paths or session.
            serve_desktop_send(client, target, lines, leftover)
            return
        if local == MEDIA_PATH and method == "GET":
            # Not logged: the query is a file path.
            serve_media(client, target, lines)
            return
        if local in PUSH_PATHS:
            # Logged inside (not the endpoint: it names the phone).
            serve_push(client, target, lines, leftover, method, local)
            return
        log("%s %s" % (method, path))
        note_poll(method, rest)
        if page_request(method, target):
            serve_page(client, method, target)
            return
        proxy(client, head, leftover, upstream_addr, api_key)
    except ValueError:
        with _suppress():
            send_response(client, 400, "Bad Request", "Bad request\n")
    except ConnectionRefusedError:
        with _suppress():
            send_response(client, 502, "Bad Gateway", "Hermes API is not reachable\n")
    except Exception as exc:
        log("proxy error: %s" % type(exc).__name__)
        with _suppress():
            send_response(client, 502, "Bad Gateway", "Hermes API is not reachable\n")


# --- Alerts -------------------------------------------------------------------
# Watches Hermes's durable run store. That store holds exactly the runs started
# with an Idempotency-Key, which is what this page sends, so it is the phone's
# runs. A run waiting for approval, or finishing, sends one alert unless the
# page is polling that run right now (the owner is already looking at it).
#
# Where alerts go is the "alerts" block of config.json, read every tick, so an
# edit takes effect without a restart:
#   {"channel": "telegram", "chat_id": "123456789", "url": "https://<host>:8443/"}
#   {"channel": "homeassistant", "notify": "mobile_app_my_iphone", "url": "..."}
#   {"channel": "webpush", "url": "https://<host>:8443/"}   (optional "subject")
# No block, or "channel": "none", turns alerts off. Secrets (TELEGRAM_BOT_TOKEN,
# HASS_URL, HASS_TOKEN) are read from Hermes's .env at send time and never
# logged. Telegram and Home Assistant text stays generic because it crosses
# their servers readable: no run ids, commands or session text. Web push is
# end-to-end encrypted to the phone, so it carries the session title and opens
# that session when tapped; it never carries commands or reply text.

WATCH_TICK = 3
# The page polls a live run every 2 seconds while it is on screen. iOS freezes
# the page soon after it leaves the screen, so a gap this long means nobody is
# looking.
WATCHING_WINDOW = 12
FAIL_BACKOFF = 30
TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
NOTIFY_NAME = re.compile(r"^[a-z0-9_]+$")
# A numeric chat id (negative for groups) or a public @channel name.
CHAT_ID = re.compile(r"^(-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32})$")
TELEGRAM_API = "https://api.telegram.org"  # tests point this at a fake

_polls = {}
_polls_lock = threading.Lock()
# None until a send fails. time.monotonic() can start near 0 in a new process,
# so a 0.0 start value would block every alert for the first FAIL_BACKOFF seconds.
_last_fail: list = [None]


def backing_off():
    return _last_fail[0] is not None and time.monotonic() - _last_fail[0] < FAIL_BACKOFF


def note_poll(method, path):
    if method != "GET" or not path.startswith("/v1/runs/"):
        return
    run_id = path[len("/v1/runs/"):].split("/", 1)[0]
    if run_id:
        with _polls_lock:
            _polls[run_id] = time.monotonic()


def watching(run_id):
    with _polls_lock:
        seen = _polls.get(run_id)
    return seen is not None and time.monotonic() - seen < WATCHING_WINDOW


# The page polls /phone-api/active every 5 seconds while it is on screen.
PAGE_KEY = "\0page"


# Home Screen badge sent with each web push: the page's own unread count at its
# last poll plus the sessions alerted since. Opening the page resets it.
_badge = {"base": 0, "sessions": set()}


def note_page(unread=None):
    with _polls_lock:
        _polls[PAGE_KEY] = time.monotonic()
        _badge["sessions"].clear()
        if unread is not None:
            _badge["base"] = min(int(unread), 999)


def badge_for(session_key):
    with _polls_lock:
        if session_key:
            _badge["sessions"].add(session_key)
        return _badge["base"] + len(_badge["sessions"])


def hash_for(session_id, profile):
    """The page's link to one session (app.js hashFor)."""
    if not session_id:
        return ""
    link = "#s=" + urllib.parse.quote(session_id, safe="")
    if profile and profile != "default":
        link += "&p=" + urllib.parse.quote(profile, safe="")
    return link


def session_title(profile, session_id):
    """The session's title for the alert, from state.db (read-only). A
    compressed session's title may sit on an earlier part of its lineage."""
    if not SESSION_ID.match(str(session_id or "")):
        return ""
    path = profile_file(profile, "state.db", STATE_DB)
    if not os.path.exists(path):
        return ""
    try:
        conn = ro_connect(path)
        try:
            current, seen = session_id, set()
            while current and current not in seen and len(seen) < 50:
                seen.add(current)
                row = conn.execute("SELECT title, parent_session_id FROM sessions WHERE id = ?",
                                   (current,)).fetchone()
                if not row:
                    break
                if row[0] and str(row[0]).strip():
                    return " ".join(str(row[0]).split())[:120]
                current = row[1]
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return ""


PREVIEW_MAX = 140
_MD_CODE = re.compile(r"```.*?(```|$)", re.S)
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_MARKS = re.compile(r"[*_`~#>|]+")
_MD_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


def preview_text(content):
    """The reply's first sentence as plain text, at most PREVIEW_MAX characters."""
    text = _MD_CODE.sub(" ", str(content or ""))
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("MEDIA:", "::", "@image:", "@file:")) or set(line) <= set("|-: "):
            continue
        if re.fullmatch(r"\[[A-Z_]+\]", line):  # control markers such as [SILENT]
            continue
        lines.append(_MD_BULLET.sub("", line))
    text = _MD_MARKS.sub("", _MD_LINK.sub(r"\1", " ".join(lines)))
    text = " ".join(text.split())
    if not text:
        return ""
    first = _SENTENCE_END.split(text, 1)[0]
    if len(first) > PREVIEW_MAX:
        first = first[:PREVIEW_MAX - 1].rsplit(" ", 1)[0].rstrip(",;:") + "\u2026"
    return first


def reply_preview(profile, session_id):
    """First sentence of the session's latest assistant reply (read-only), or ""."""
    if not SESSION_ID.match(str(session_id or "")):
        return ""
    path = profile_file(profile, "state.db", STATE_DB)
    if not os.path.exists(path):
        return ""
    try:
        conn = ro_connect(path)
        try:
            row = conn.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'assistant' "
                "AND content IS NOT NULL AND TRIM(content) != '' ORDER BY id DESC LIMIT 1",
                (session_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return preview_text(row[0]) if row else ""


def push_alert(profile, session_id, body, kind=""):
    """What a web push shows: the session title, a short line, and the link.
    kind (\"reply finished\", \"approval\", ...) only goes to the alert log."""
    return {"title": session_title(profile, session_id) or APP_NAME, "body": body,
            "link": hash_for(session_id, profile), "session": "%s/%s" % (profile or "default", session_id or ""),
            "kind": kind}


# Alert log: one JSON line per alert this app tried to send, whatever the
# channel, kept ALERT_LOG_DAYS. It answers "what was the alert I got at 7:05?"
# and feeds the Status screen's Recent alerts card. It holds session titles,
# which can name customers, so it stays on this Mac: mode 0600, git-ignored.
# The path follows LOG_PATH's folder unless ALERT_LOG_PATH is set, so tests
# that move LOG_PATH never write into the live log.
ALERT_LOG_PATH = None
ALERT_LOG_DAYS = 30
ALERT_LOG_PRUNE_EVERY = 3600
ALERT_CARD_LINES = 10
_alert_log_lock = threading.Lock()
_alert_log_pruned = [0.0]


def alert_log_path():
    return ALERT_LOG_PATH or os.path.join(os.path.dirname(LOG_PATH), "alert-log.jsonl")


def _alert_log_prune(handle, now):
    """Drop entries older than ALERT_LOG_DAYS, in place (the caller holds the flock)."""
    handle.seek(0)
    keep = []
    cutoff = now - ALERT_LOG_DAYS * 86400
    for line in handle.read().splitlines():
        try:
            if float(json.loads(line).get("ts") or 0) >= cutoff:
                keep.append(line)
        except (ValueError, AttributeError, TypeError):
            continue
    handle.seek(0)
    handle.write("".join(k + "\n" for k in keep))
    handle.truncate()


def record_alert(kind, channel, title, body, link, session, urgent, ok, detail=""):
    """Append one alert to the log. Never raises: a log problem must not stop alerts."""
    now = time.time()
    entry = {"ts": round(now, 3),
             "at": datetime.datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
             "kind": str(kind or "alert"), "channel": str(channel or ""),
             "title": str(title or "")[:200], "body": str(body or "")[:400],
             "link": str(link or ""), "session": str(session or ""),
             "urgent": bool(urgent), "ok": bool(ok), "detail": str(detail or "")[:300]}
    path = alert_log_path()
    try:
        with _alert_log_lock:
            # No O_APPEND: pruning rewrites the file in place. Every writer holds the flock and seeks to the end.
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(fd, "r+", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                try:
                    os.chmod(path, 0o600)
                    if now - _alert_log_pruned[0] > ALERT_LOG_PRUNE_EVERY:
                        _alert_log_pruned[0] = now
                        _alert_log_prune(handle, now)
                    handle.seek(0, os.SEEK_END)
                    handle.write(json.dumps(entry) + "\n")
                    handle.flush()
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)
    except (OSError, ValueError) as exc:
        log("alert log: could not write (%s)" % type(exc).__name__)


def read_alert_log(limit=None, now=None):
    """Logged alerts within ALERT_LOG_DAYS, newest first."""
    now = time.time() if now is None else now
    cutoff = now - ALERT_LOG_DAYS * 86400
    entries = []
    try:
        with open(alert_log_path(), encoding="utf-8") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and float(entry.get("ts") or 0) >= cutoff:
                    entries.append(entry)
    except (OSError, TypeError, ValueError):
        return []
    # Newest first; alerts in the same millisecond keep the file's order (later line = newer).
    order = sorted(range(len(entries)), key=lambda i: (float(entries[i].get("ts") or 0), i), reverse=True)
    entries = [entries[i] for i in order]
    return entries[:limit] if limit else entries


# A desktop approval alerts only after this long, so answering it at the desk
# does not also buzz the phone.
DESKTOP_ALERT_DELAY = 45


def check_desktop(config, approvals, alerted, now=None):
    now = time.time() if now is None else now
    open_ids = set()
    for item in approvals:
        rid = item["request_id"]
        open_ids.add(rid)
        if rid in alerted or now - (item.get("created") or now) < DESKTOP_ALERT_DELAY:
            continue
        if watching(PAGE_KEY):
            # The page is on screen and already shows it; never alert for this one later.
            alerted.add(rid)
            continue
        question = item.get("kind") == "clarify"
        push = push_alert(item.get("profile") or "default", item.get("session_key"),
                          "Has a question for you." if question else "Waiting for your approval on the desktop.",
                          "desktop question" if question else "desktop approval")
        text = ("%s has a question for you." if question else "%s is waiting for your approval on the desktop.") % APP_NAME
        if send_alert(config, text, True, push):
            alerted.add(rid)
            log("alert sent: desktop %s" % ("question" if question else "approval"))
    alerted.intersection_update(open_ids)


def alert_config():
    """The alerts block of config.json, checked, or None when alerts are off."""
    config = load_settings().get("alerts")
    if not isinstance(config, dict):
        return None
    channel = str(config.get("channel") or ("homeassistant" if config.get("notify") else ""))
    if channel == "webpush":
        if not push_base(config) or not push_subject(config):
            return None
    elif channel == "homeassistant":
        if not NOTIFY_NAME.match(str(config.get("notify") or "")):
            return None
    elif channel == "telegram":
        chat = str(config.get("chat_id") or "")
        if chat and not CHAT_ID.match(chat):
            return None
    else:
        return None
    return dict(config, channel=channel)


def read_env(path, names):
    found = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                name = name.strip()
                if name.startswith("export "):
                    name = name[len("export "):].strip()
                if name in names:
                    found[name] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return found


def env_path(config):
    return config.get("env") or os.path.join(HERMES_HOME, ".env")


def homeassistant_request(config, message, urgent):
    env = read_env(env_path(config), ("HASS_URL", "HASS_TOKEN"))
    base = env.get("HASS_URL", "").rstrip("/")
    token = env.get("HASS_TOKEN", "")
    if not base or not token:
        log("alert skipped: HASS_URL or HASS_TOKEN missing")
        return None
    data = {"tag": "hermes-phone",
            "push": {"interruption-level": "time-sensitive" if urgent else "active"}}
    if config.get("url"):
        data["url"] = str(config["url"])
    body = json.dumps({"title": "Hermes", "message": message, "data": data}).encode("utf-8")
    return urllib.request.Request(
        "%s/api/services/notify/%s" % (base, config["notify"]), data=body, method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})


def telegram_request(config, message, urgent):
    """Through the bot Hermes already runs. Sending does not disturb the
    gateway: a bot's own messages never come back to it as updates."""
    env = read_env(env_path(config), ("TELEGRAM_BOT_TOKEN", "TELEGRAM_HOME_CHANNEL"))
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat = str(config.get("chat_id") or env.get("TELEGRAM_HOME_CHANNEL") or "")
    if not token or not CHAT_ID.match(chat):
        log("alert skipped: Telegram bot token or chat id missing")
        return None
    payload = {"chat_id": chat, "text": message}
    if config.get("url"):
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "Open Hermes", "url": str(config["url"])}]]}
    return urllib.request.Request(
        "%s/bot%s/sendMessage" % (TELEGRAM_API, token), data=json.dumps(payload).encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json"})


ALERT_CHANNELS = {"homeassistant": homeassistant_request, "telegram": telegram_request}


# Why the last send went the way it did, for the alert log (alert threads only).
_send_detail = threading.local()


def webpush_send(config, push, urgent):
    """One alert to every subscribed phone. iOS gives web push no Time
    Sensitive level, so urgent only raises the push service's Urgency."""
    if not webpush.subscriptions():
        log("alert skipped: no phone has turned notifications on")
        _send_detail.text = "skipped: no phone has notifications on"
        return False
    message = webpush.declarative(push["title"], push["body"], push_base(config) + (push.get("link") or ""),
                                  badge_for(push.get("session")) if push.get("session") else None)
    try:
        sent, problems = webpush.send_all(message, push_subject(config), urgent)
    except ImportError:
        log("alert failed: web push needs the cryptography package")
        sent, problems = 0, ["cryptography package missing"]
    for problem in problems:
        log("alert failed: web push %s" % problem)
    _send_detail.text = ("sent to %d phone%s" % (sent, "" if sent == 1 else "s")) + (
        "; failed: " + "; ".join(problems) if problems else "")
    if not sent:
        _last_fail[0] = time.monotonic()
    return bool(sent)


def send_alert(config, message, urgent, push=None):
    """message is the generic text for Telegram and Home Assistant; push is the
    web push form (push_alert), defaulting to the app name and message.
    Every attempt, sent or not, goes to the alert log."""
    channel = config.get("channel") or "homeassistant"
    push = push or {"title": APP_NAME, "body": message, "link": ""}
    _send_detail.text = ""
    ok = _send_alert(config, channel, message, urgent, push)
    if channel == "webpush":
        title, body = push.get("title"), push.get("body")
    else:
        title, body = APP_NAME, message
    record_alert(push.get("kind"), channel, title, body, push.get("link"), push.get("session"),
                 urgent, ok, getattr(_send_detail, "text", "") or ("sent" if ok else "failed"))
    return ok


def _send_alert(config, channel, message, urgent, push):
    if backing_off():
        _send_detail.text = "skipped: waiting %ds after a failed send" % FAIL_BACKOFF
        return False
    if channel == "webpush":
        return webpush_send(config, push, urgent)
    request = ALERT_CHANNELS[channel](config, message, urgent)
    if request is None:
        _send_detail.text = "skipped: channel not set up (see serve.log)"
        _last_fail[0] = time.monotonic()
        return False
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
        return True
    except urllib.error.HTTPError as exc:
        # Only the status: the Telegram request URL carries the bot token.
        log("alert failed: HTTP %d" % exc.code)
        _send_detail.text = "failed: HTTP %d" % exc.code
    except urllib.error.URLError as exc:
        # The reason (refused, unreachable, DNS) names no secret; the URL and token stay out.
        reason = exc.reason
        log("alert failed: URLError %s %s" % (type(reason).__name__, getattr(reason, "errno", "") or ""))
        _send_detail.text = "failed: %s" % type(reason).__name__
    except Exception as exc:
        log("alert failed: %s" % type(exc).__name__)
        _send_detail.text = "failed: %s" % type(exc).__name__
    _last_fail[0] = time.monotonic()
    return False


def read_runs(db_path):
    # Hermes creates the store on the first run sent with an Idempotency-Key;
    # until then there is nothing to watch, which is not an error.
    if not os.path.exists(db_path):
        return {}
    uri = "file:%s?mode=ro" % urllib.parse.quote(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        rows = conn.execute("SELECT run_id, status_json FROM run_idempotency").fetchall()
    finally:
        conn.close()
    runs = {}
    for run_id, status_json in rows:
        try:
            status = json.loads(status_json)
        except ValueError:
            continue
        if isinstance(status, dict):
            runs[run_id] = status
    return runs


def check_runs(config, runs, known, alerted):
    for run_id, status in runs.items():
        now = str(status.get("status") or "")
        before = known.get(run_id)
        known[run_id] = now
        if now == "waiting_for_approval":
            approval = status.get("approval") or {}
            key = "%s:%s" % (run_id, approval.get("request_id") or status.get("updated_at"))
            if key in alerted or watching(run_id):
                continue
            push = push_alert(status.get("_profile"), status.get("session_id"), "Waiting for your approval.", "approval")
            if send_alert(config, "%s is waiting for your approval." % APP_NAME, True, push):
                alerted.add(key)
                log("alert sent: approval")
        elif status.get("question"):
            # A v0.23+ phone run asking a question (merge_live found it).
            key = "%s:q:%s" % (run_id, status["question"].get("request_id") or status.get("updated_at"))
            if key in alerted or watching(run_id):
                continue
            push = push_alert(status.get("_profile"), status.get("session_id"), "Has a question for you.", "question")
            if send_alert(config, "%s has a question for you." % APP_NAME, True, push):
                alerted.add(key)
                log("alert sent: question")
        elif now in TERMINAL and before is not None and before not in TERMINAL:
            # Stop is almost always the owner's own tap; nothing to report.
            if now == "cancelled" or watching(run_id):
                continue
            text = ("%s finished your reply." if now == "completed" else "%s could not finish your reply.") % APP_NAME
            body = "Reply finished." if now == "completed" else "Could not finish the reply."
            if now == "completed" and config.get("preview") is True:
                # Web push only: Telegram and Home Assistant alerts stay generic.
                body = reply_preview(status.get("_profile"), status.get("session_id")) or body
            push = push_alert(status.get("_profile"), status.get("session_id"), body,
                              "reply finished" if now == "completed" else "reply failed")
            if send_alert(config, text, False, push):
                log("alert sent: %s" % now)
    for run_id in [r for r in known if r not in runs]:
        del known[run_id]
        for key in [k for k in alerted if k.startswith(run_id + ":")]:
            alerted.discard(key)


def watch_runs():
    known = None
    alerted = set()
    desktop_alerted = set()
    last_error = ""
    while True:
        try:
            config = alert_config()
            if config is None:
                known = None
            else:
                if config.get("approvals_dir"):
                    approvals = desktop_approvals(config["approvals_dir"]) + desktop_questions(config["approvals_dir"])
                else:
                    approvals = all_active(with_reads=False)[1]
                check_desktop(config, approvals, desktop_alerted)
                if config.get("db"):
                    runs = read_runs(config["db"])
                else:
                    # Every profile's phone runs. Run ids are unique across profiles.
                    runs = {}
                    for name in served_profiles():
                        for run_id, status in read_runs(profile_file(name, "runs_idempotency.db", RUNS_DB)).items():
                            status["_profile"] = name
                            runs[run_id] = status
                merge_live(runs)
                if known is None:
                    # Start from what is already there, so a restart does not
                    # replay old finishes. A pending approval still alerts.
                    known = {run_id: str(s.get("status") or "") for run_id, s in runs.items()}
                check_runs(config, runs, known, alerted)
            if last_error:
                log("alert watcher: recovered")
            last_error = ""
        except Exception as exc:
            # Log each new failure once, not every tick.
            error = type(exc).__name__
            if error != last_error:
                log("alert watcher: %s" % error)
                last_error = error
        time.sleep(WATCH_TICK)


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return True


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        handle_client(self.request, UPSTREAM)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        log("connection failed")


def daemonize():
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.chdir("/")
    os.umask(0o022)
    devnull = os.open("/dev/null", os.O_RDONLY)
    log_fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(devnull, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    os.close(devnull)
    if log_fd > 2:
        os.close(log_fd)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def write_pid():
    with open(PID_PATH, "w") as handle:
        handle.write(str(os.getpid()))

    def _remove(signum=None, frame=None):
        try:
            if open(PID_PATH).read().strip() == str(os.getpid()):
                os.remove(PID_PATH)
        except Exception:
            pass
        if signum is not None:
            raise SystemExit(0)

    import atexit
    atexit.register(_remove)
    signal.signal(signal.SIGTERM, _remove)


def serve():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    server = Server(LISTEN, Handler)
    write_pid()
    threading.Thread(target=watch_runs, name="alerts", daemon=True).start()
    log("listening on %s:%d -> %s:%d" % (LISTEN[0], LISTEN[1], UPSTREAM[0], UPSTREAM[1]))
    signal.signal(signal.SIGTERM, lambda *_args: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    finally:
        server.server_close()


NOTIFY_LINK = re.compile(r"^#[A-Za-z0-9_\-/=&.%]{0,200}$")


def notify_args(args):
    """(text, title, link, urgent) from --notify's arguments. Raises ValueError."""
    text, title, link, urgent = None, "", "", False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--urgent":
            urgent = True
        elif arg in ("--title", "--link"):
            if i + 1 >= len(args):
                raise ValueError("%s needs a value" % arg)
            i += 1
            if arg == "--title":
                title = args[i][:120]
            else:
                if not NOTIFY_LINK.match(args[i]):
                    raise ValueError("--link must be an in-app #hash")
                link = args[i]
        elif text is None:
            text = arg
        else:
            raise ValueError("unexpected argument")
        i += 1
    if not text or not text.strip():
        raise ValueError("no text")
    return text[:400], title, link, urgent


def main(argv):
    if argv[:1] == ["--faceid-config"] and len(argv) == 3:
        faceid.configure(argv[1], argv[2])
        print("Face ID configured for %s (%s)" % (argv[1], argv[2]))
        return
    if argv[:1] == ["--setup-code"]:
        print("Setup code (10 minutes): %s" % faceid.new_setup_code())
        return
    if argv[:1] == ["--notify"] and len(argv) >= 2:
        # One alert through the configured channel (install test, update check,
        # or another local monitor using this app's channel as its own backup).
        #   --notify TEXT [--title TITLE] [--urgent] [--link #hash]
        try:
            text, title, link, urgent = notify_args(argv[1:])
        except ValueError as exc:
            print("usage: serve.py --notify TEXT [--title TITLE] [--urgent] [--link #hash] (%s)" % exc)
            sys.exit(2)
        config = alert_config()
        if config is None:
            print("alerts are off (no valid \"alerts\" block in config.json)")
            sys.exit(2)
        push = {"title": title or APP_NAME, "body": text, "link": link, "kind": "notify"}
        ok = send_alert(config, ("%s: %s" % (title, text)) if title else text, urgent, push)
        print("alert sent via %s" % config["channel"] if ok else "alert failed, see the line above")
        sys.exit(0 if ok else 1)
    foreground = "--foreground" in argv
    if not foreground:
        daemonize()
    serve()


if __name__ == "__main__":
    main(sys.argv[1:])
