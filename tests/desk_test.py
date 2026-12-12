"""Offline test of the optional Desk screen (config.json "desk"): the proxy routes that run the
owner's desk helper, and the page wiring.

Usage: python3 -I tests/desk_test.py <repo-dir> <empty-scratch-dir>

The helper is a fake script written into the scratch folder; nothing real is read or changed.
"""
import http.client
import json
import os
import socket
import sys
import threading

repo, work = sys.argv[1], sys.argv[2]
os.makedirs(work, exist_ok=True)
sys.path.insert(0, repo)
import serve  # noqa: E402
import faceid  # noqa: E402

serve.CONFIG_PATH = os.path.join(work, "config.json")
serve.LOG_PATH = os.path.join(work, "serve.log")
faceid.CONFIG_PATH = os.path.join(work, "faceid.json")
faceid.SETUP_PATH = os.path.join(work, "faceid-setup.json")
# FAIL ISOLATION: config, Face ID and the alert log must all be scratch files.
_scratch = os.path.realpath(work)
for _path in (faceid.CONFIG_PATH, faceid.SETUP_PATH, serve.CONFIG_PATH, serve.LOG_PATH, serve.alert_log_path()):
    if os.path.commonpath([os.path.realpath(_path), _scratch]) != _scratch:
        print("FAIL ISOLATION: would touch live file %s" % _path)
        sys.exit(1)

KEY = "desk-test-key-0123456789"
home = os.path.join(work, "home")
os.makedirs(home, exist_ok=True)
with open(os.path.join(home, ".env"), "w") as handle:
    handle.write("API_SERVER_KEY=%s\n" % KEY)
allow = os.path.join(work, "allowed-logins.txt")
with open(allow, "w") as handle:
    handle.write("owner@example.com\n")
serve.HERMES_HOME = home
serve.STATE_DB = os.path.join(home, "state.db")
serve.ALLOW_PATH = allow

# The fake helper: echoes what it was asked, so the test can see the mode and the body it got.
helper = os.path.join(work, "helper.py")
with open(helper, "w") as handle:
    handle.write(
        "import json, sys\n"
        "mode = sys.argv[-1]\n"
        "body = sys.stdin.read()\n"
        "if mode == 'snapshot':\n"
        "    print(json.dumps({'updated': 1, 'recaps': [{'id': 'r1', 'headline': 'hi'}], 'chats': [], 'list': []}))\n"
        "elif mode == 'action':\n"
        "    b = json.loads(body)\n"
        "    if b.get('action') == 'boom':\n"
        "        print('not json')\n"
        "    elif b.get('action') == 'slow':\n"
        "        import time; time.sleep(5)\n"
        "    else:\n"
        "        print(json.dumps({'ok': True, 'got': b}))\n")
SLOW_TIMEOUT = 2


def write_config(desk):
    with open(serve.CONFIG_PATH, "w") as handle:
        json.dump({"desk": desk} if desk is not None else {}, handle)


results = []


def check(name, ok):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name)


class H(serve.socketserver.BaseRequestHandler):
    def handle(self):
        serve.handle_client(self.request, ("127.0.0.1", 9))


listener = socket.socket()
listener.bind(("127.0.0.1", 0))
port = listener.getsockname()[1]
listener.close()
server = serve.Server(("127.0.0.1", port), H)
threading.Thread(target=server.serve_forever, daemon=True).start()


def call(method, path, body=None, key=KEY):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Tailscale-User-Login": "owner@example.com"}
    if key:
        h["Authorization"] = "Bearer " + key
    if body is not None:
        h["Content-Type"] = "application/json"
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    out = r.status, r.read()
    c.close()
    return out


# serve.log() writes to stderr (the LaunchAgent sends it to serve.log): keep it in a scratch file.
_log_handle = open(serve.LOG_PATH, "w", encoding="utf-8")
_saved_stderr = sys.stderr
sys.stderr = _log_handle

# --- Off by default ---------------------------------------------------------
write_config(None)
st, body = call("GET", "/phone-api/profiles")
check("profiles says desk off", st == 200 and json.loads(body).get("desk") is False)
st, body = call("GET", "/phone-api/desk")
check("desk off: 502 with a reason", st == 502 and b"turned off" in body)
write_config({"enabled": True, "command": "not a list"})
check("bad command = off", serve.desk_settings() is None)
write_config({"enabled": True, "command": [sys.executable, ""]})
check("empty argument = off", serve.desk_settings() is None)

# --- On ---------------------------------------------------------------------
write_config({"enabled": True, "command": [sys.executable, helper]})
st, body = call("GET", "/phone-api/profiles")
check("profiles says desk on", st == 200 and json.loads(body).get("desk") is True)
st, body = call("GET", "/phone-api/desk")
data = json.loads(body) if st == 200 else {}
check("snapshot passed through", st == 200 and data.get("recaps", [{}])[0].get("headline") == "hi")
cards = data.get("phone_cards") or []
check("proxy adds Recent alerts + Cron cards", [c.get("id") for c in cards] == ["alerts", "cron"])
check("snapshot needs the key", call("GET", "/phone-api/desk", key="wrong")[0] == 401)

st, body = call("POST", "/phone-api/desk/action", json.dumps({"action": "task_add", "title": "milk"}))
got = json.loads(body).get("got") if st == 200 else {}
check("action body reaches the helper", st == 200 and got == {"action": "task_add", "title": "milk"})
check("action needs the key", call("POST", "/phone-api/desk/action", json.dumps({"action": "x"}), key="wrong")[0] == 401)
check("action without an action refused", call("POST", "/phone-api/desk/action", json.dumps({"x": 1}))[0] == 400)
check("action not JSON refused", call("POST", "/phone-api/desk/action", "nope")[0] == 400)
check("too-big action refused", call("POST", "/phone-api/desk/action",
                                     json.dumps({"action": "x", "pad": "a" * (serve.DESK_IN_MAX + 10)}))[0] == 400)
st, body = call("POST", "/phone-api/desk/action", json.dumps({"action": "boom"}))
check("helper sending no JSON = 502", st == 502 and b"no JSON" in body)
saved = serve.DESK_ACTION_TIMEOUT
serve.DESK_ACTION_TIMEOUT = SLOW_TIMEOUT
st, body = call("POST", "/phone-api/desk/action", json.dumps({"action": "slow"}))
serve.DESK_ACTION_TIMEOUT = saved
check("slow helper times out = 502", st == 502 and b"too long" in body)
write_config({"enabled": True, "command": [os.path.join(work, "missing-helper")]})
st, body = call("GET", "/phone-api/desk")
check("missing helper = 502", st == 502 and b"could not start" in body)

# The log names the action but never its content.
sys.stderr = _saved_stderr
_log_handle.close()
with open(serve.LOG_PATH, encoding="utf-8") as handle:
    log_text = handle.read()
check("action logged by name only", "desk action: task_add" in log_text and "milk" not in log_text)

# --- Page wiring --------------------------------------------------------------
with open(os.path.join(repo, "page", "index.html"), encoding="utf-8") as handle:
    index = handle.read()
check("index loads desk.js before app.js",
      -1 < index.find('<script src="desk.js">') < index.find('<script src="app.js">'))
check("desk.js is served", serve.STATIC.get("/desk.js", ("",))[0] == "page/desk.js")
with open(os.path.join(repo, "page", "desk.js"), encoding="utf-8") as handle:
    desk_js = handle.read()
check("desk.js uses no innerHTML", "innerHTML" not in desk_js)
check("desk.js has no inline styles", "style=" not in desk_js and ".style." not in desk_js)

server.shutdown()
print("%d/%d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
