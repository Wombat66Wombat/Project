#!/usr/bin/env python3
"""
Family Kitchen: your family orders on their phones, you cook from the tickets.

Start it (Mac):
    python3 ~/Downloads/kitchen.py

Then open http://localhost:8080/kitchen on this Mac. The Terminal shows the
address for the phones and the kitchen iPad; the "Family and phones" tab has
a QR code to scan.

Needs only Python 3.8 or newer. No internet, no accounts, nothing to install.
Phones must be on the same Wi-Fi as this computer.

Food, dishes, family and today's orders are saved next to this file in
kitchen_data.json, so nothing is lost when you stop and start it again.

Options:
    python3 kitchen.py --port 8081     use another port

Fonts: Barlow and Barlow Condensed by Jeremy Tribby,
SIL Open Font License 1.1 (https://openfontlicense.org).
"""

import errno
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = 8080
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(HERE, "kitchen_data.json")

LOCS = ("freezer", "fridge", "pantry")
STYLES = ("chef", "fried", "boiled", "steamed", "oven", "grilled", "raw")
SIZES = ("S", "M", "L")
STATUSES = ("new", "cooking", "ready", "served", "cancelled")
ACTIVE = ("new", "cooking", "ready")
KEEP_DONE_SECONDS = 12 * 3600  # served and cancelled orders stay visible this long
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ApiError(Exception):
    def __init__(self, status, code):
        Exception.__init__(self, code)
        self.status = status
        self.code = code


def clean(value, max_len):
    """Plain one-line text, trimmed and shortened."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_len]


def name_key(name):
    return " ".join(name.split()).lower()


def new_id():
    return uuid.uuid4().hex[:10]


# --------------------------------------------------------------------------
# Kitchen state
# --------------------------------------------------------------------------

class Kitchen:
    def __init__(self, path):
        self.path = path
        self.cond = threading.Condition()
        self.version = 1
        self.items = []      # {id, name, loc, on, left}
        self.dishes = []     # {id, name, uses: [item ids], on, left}
        self.people = {}     # key -> {name, always}
        self.orders = []
        self.open = True
        self.next_no = 1
        self._ip = "127.0.0.1"
        self._ip_checked = 0.0
        self._load()

    # ---- storage ----

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as exc:  # broken file: keep it, start fresh
            broken = self.path + ".broken"
            try:
                os.replace(self.path, broken)
            except OSError:
                pass
            print("Could not read %s (%s). Saved it as %s and started fresh." % (self.path, exc, broken))
            return
        self.items = data.get("items", [])
        self.dishes = data.get("dishes", [])
        self.people = data.get("people", {})
        self.orders = data.get("orders", [])
        self.open = bool(data.get("open", True))
        self.next_no = int(data.get("next_no", 1))
        self._prune()

    def _save(self):
        data = {
            "items": self.items, "dishes": self.dishes, "people": self.people,
            "orders": self.orders, "open": self.open, "next_no": self.next_no,
        }
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:
            print("Could not save %s: %s" % (self.path, exc))

    def _prune(self):
        cutoff = time.time() - KEEP_DONE_SECONDS
        self.orders = [o for o in self.orders if o["status"] in ACTIVE or o["updated"] >= cutoff]
        if not self.orders:
            self.next_no = 1  # numbers start again at No. 1 on a fresh day

    def _changed(self):
        self._prune()
        self.version += 1
        self._save()
        self.cond.notify_all()

    # ---- reading ----

    def lan_ip(self):
        if time.time() - self._ip_checked > 30:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("10.254.254.254", 1))  # sends nothing; only picks the Wi-Fi address
                self._ip = s.getsockname()[0]
            except OSError:
                self._ip = "127.0.0.1"
            finally:
                s.close()
            self._ip_checked = time.time()
        return self._ip

    def snapshot(self):
        ip = self.lan_ip()
        return {
            "version": self.version,
            "now": time.time(),
            "open": self.open,
            "items": self.items,
            "dishes": self.dishes,
            "people": sorted(self.people.values(), key=lambda p: p["name"].lower()),
            "orders": [{k: v for k, v in o.items() if k != "taken"} for o in self.orders],
            "family_url": "http://%s:%d/" % (ip, PORT),
            "kitchen_url": "http://%s:%d/kitchen" % (ip, PORT),
            "on_wifi": ip != "127.0.0.1",
        }

    def wait_for_change(self, since, timeout=25.0):
        """Long poll: answers at once if something changed, else waits."""
        with self.cond:
            end = time.time() + timeout
            while self.version == since:
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(left)
            return json.dumps(self.snapshot(), ensure_ascii=False)

    def _item(self, item_id):
        for it in self.items:
            if it["id"] == item_id:
                return it
        return None

    def _dish(self, dish_id):
        for d in self.dishes:
            if d["id"] == dish_id:
                return d
        return None

    def _order(self, order_id):
        for o in self.orders:
            if o["id"] == order_id:
                return o
        raise ApiError(404, "not_found")

    @staticmethod
    def _item_ok(it):
        return bool(it["on"]) and it["left"] != 0

    def _dish_ok(self, d):
        if not d["on"] or d["left"] == 0:
            return False
        for iid in d["uses"]:
            it = self._item(iid)
            if it is None or not self._item_ok(it):
                return False
        return True

    def _name_taken(self, name, skip_id=None):
        k = name_key(name)
        return any(x["id"] != skip_id and name_key(x["name"]) == k for x in self.items + self.dishes)

    @staticmethod
    def _left(value):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 99:
            raise ApiError(400, "bad_request")
        return value

    # ---- food ----

    def add_item(self, data):
        name = clean(data.get("name"), 30)
        loc = data.get("loc")
        if not name or loc not in LOCS:
            raise ApiError(400, "bad_request")
        if self._name_taken(name):
            raise ApiError(409, "exists")
        it = {"id": new_id(), "name": name, "loc": loc, "on": True, "left": None}
        self.items.append(it)
        self._changed()
        return it

    def update_item(self, item_id, data):
        it = self._item(item_id)
        if it is None:
            raise ApiError(404, "not_found")
        if "name" in data:
            name = clean(data["name"], 30)
            if not name:
                raise ApiError(400, "bad_request")
            if self._name_taken(name, item_id):
                raise ApiError(409, "exists")
            it["name"] = name
        if "loc" in data:
            if data["loc"] not in LOCS:
                raise ApiError(400, "bad_request")
            it["loc"] = data["loc"]
        if "on" in data:
            it["on"] = bool(data["on"])
        if "left" in data:
            it["left"] = self._left(data["left"])
        self._changed()
        return it

    def delete_item(self, item_id):
        self.items = [it for it in self.items if it["id"] != item_id]
        for d in self.dishes:
            d["uses"] = [i for i in d["uses"] if i != item_id]
        self._changed()
        return {"ok": True}

    # ---- dishes ----

    def _uses(self, value):
        if not isinstance(value, list) or len(value) > 12:
            raise ApiError(400, "bad_request")
        uses = []
        for iid in value:
            if not isinstance(iid, str) or self._item(iid) is None:
                raise ApiError(400, "bad_request")
            if iid not in uses:
                uses.append(iid)
        return uses

    def add_dish(self, data):
        name = clean(data.get("name"), 40)
        if not name:
            raise ApiError(400, "bad_request")
        if self._name_taken(name):
            raise ApiError(409, "exists")
        d = {"id": new_id(), "name": name, "uses": self._uses(data.get("uses", [])), "on": True, "left": None}
        self.dishes.append(d)
        self._changed()
        return d

    def update_dish(self, dish_id, data):
        d = self._dish(dish_id)
        if d is None:
            raise ApiError(404, "not_found")
        if "name" in data:
            name = clean(data["name"], 40)
            if not name:
                raise ApiError(400, "bad_request")
            if self._name_taken(name, dish_id):
                raise ApiError(409, "exists")
            d["name"] = name
        if "uses" in data:
            d["uses"] = self._uses(data["uses"])
        if "on" in data:
            d["on"] = bool(data["on"])
        if "left" in data:
            d["left"] = self._left(data["left"])
        self._changed()
        return d

    def delete_dish(self, dish_id):
        self.dishes = [d for d in self.dishes if d["id"] != dish_id]
        self._changed()
        return {"ok": True}

    # ---- family ----

    def set_person(self, data):
        name = clean(data.get("name"), 30)
        if not name:
            raise ApiError(400, "name")
        always = clean(data.get("always"), 200)
        self.people[name_key(name)] = {"name": name, "always": always}
        for o in self.orders:  # tickets on the board show the newest note
            if o["status"] in ACTIVE and name_key(o["name"]) == name_key(name):
                o["always"] = always
        self._changed()
        return self.people[name_key(name)]

    def delete_person(self, data):
        self.people.pop(name_key(clean(data.get("name"), 30)), None)
        self._changed()
        return {"ok": True}

    def set_open(self, data):
        self.open = bool(data.get("open"))
        self._changed()
        return {"open": self.open}

    # ---- orders ----

    def create_order(self, data):
        if not self.open:
            raise ApiError(409, "closed")
        name = clean(data.get("name"), 30)
        if not name:
            raise ApiError(400, "name")
        picks = data.get("picks")
        if not isinstance(picks, list) or not 1 <= len(picks) <= 12:
            raise ApiError(400, "bad_request")
        picks = list(dict.fromkeys(p for p in picks if isinstance(p, str)))

        need = {}      # id -> portions this order uses
        dishes = []
        items = []
        for pid in picks:
            d = self._dish(pid)
            if d is not None:
                if not self._dish_ok(d):
                    raise ApiError(409, "sold_out")
                uses = [self._item(i) for i in d["uses"]]
                need[d["id"]] = need.get(d["id"], 0) + 1
                for it in uses:
                    need[it["id"]] = need.get(it["id"], 0) + 1
                dishes.append({
                    "id": d["id"], "name": d["name"],
                    "uses": [it["name"] for it in uses],
                    "frozen": any(it["loc"] == "freezer" for it in uses),
                })
                continue
            it = self._item(pid)
            if it is None or not self._item_ok(it):
                raise ApiError(409, "sold_out")
            need[it["id"]] = need.get(it["id"], 0) + 1
            items.append({"id": it["id"], "name": it["name"], "frozen": it["loc"] == "freezer"})
        if not dishes and not items:
            raise ApiError(400, "bad_request")

        for thing_id, n in need.items():
            thing = self._item(thing_id) or self._dish(thing_id)
            if thing["left"] is not None and thing["left"] < n:
                raise ApiError(409, "sold_out")
        taken = {}
        for thing_id, n in need.items():
            thing = self._item(thing_id) or self._dish(thing_id)
            if thing["left"] is not None:
                thing["left"] -= n
                taken[thing_id] = n

        spice = data.get("spice")
        if isinstance(spice, bool) or spice not in (0, 1, 2, 3):
            spice = 0
        when = data.get("when")
        if when not in ("asap", "together") and not (isinstance(when, str) and TIME_RE.match(when)):
            when = "asap"
        person = self.people.get(name_key(name))
        if person is None:
            person = self.people[name_key(name)] = {"name": name, "always": ""}
        now = time.time()
        order = {
            "id": new_id(),
            "no": self.next_no,
            "name": name,
            "dishes": dishes,
            "items": items,
            "style": data.get("style") if data.get("style") in STYLES else "chef",
            "spice": spice,
            "size": data.get("size") if data.get("size") in SIZES else "M",
            "when": when,
            "note": clean(data.get("note"), 200),
            "always": person["always"],
            "status": "new",
            "created": now,
            "updated": now,
            "taken": taken,
            "reason": "",
            "cancelled_by": "",
        }
        self.orders.append(order)
        self.next_no += 1
        self._changed()
        names = [x["name"] for x in dishes + items]
        print("  New order No. %d from %s: %s" % (order["no"], name, ", ".join(names)))
        return {k: v for k, v in order.items() if k != "taken"}

    def _give_back(self, order):
        for thing_id, n in order.get("taken", {}).items():
            thing = self._item(thing_id) or self._dish(thing_id)
            if thing is not None and thing["left"] is not None:
                thing["left"] = min(99, thing["left"] + n)
        order["taken"] = {}

    def set_status(self, order_id, data):
        o = self._order(order_id)
        status = data.get("status")
        if status not in STATUSES:
            raise ApiError(400, "bad_request")
        if o["status"] == "cancelled":
            raise ApiError(409, "cancelled")
        if status == "cancelled":
            self._give_back(o)
            o["reason"] = clean(data.get("reason"), 120)
            o["cancelled_by"] = "kitchen"
        o["status"] = status
        o["updated"] = time.time()
        self._changed()
        return {"ok": True}

    def family_cancel(self, order_id, data):
        o = self._order(order_id)
        if name_key(o["name"]) != name_key(clean(data.get("name"), 30)):
            raise ApiError(403, "not_yours")
        if o["status"] != "new":
            raise ApiError(409, "too_late")
        self._give_back(o)
        o["status"] = "cancelled"
        o["cancelled_by"] = "family"
        o["updated"] = time.time()
        self._changed()
        return {"ok": True}

    def clear_done(self, data):
        self.orders = [o for o in self.orders if o["status"] in ACTIVE]
        self._changed()
        return {"ok": True}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

POST_ROUTES = [
    (re.compile(r"^/api/order$"), "create_order"),
    (re.compile(r"^/api/order/(\w+)/status$"), "set_status"),
    (re.compile(r"^/api/order/(\w+)/cancel$"), "family_cancel"),
    (re.compile(r"^/api/clear-done$"), "clear_done"),
    (re.compile(r"^/api/items$"), "add_item"),
    (re.compile(r"^/api/items/(\w+)$"), "update_item"),
    (re.compile(r"^/api/items/(\w+)/delete$"), "delete_item_route"),
    (re.compile(r"^/api/dishes$"), "add_dish"),
    (re.compile(r"^/api/dishes/(\w+)$"), "update_dish"),
    (re.compile(r"^/api/dishes/(\w+)/delete$"), "delete_dish_route"),
    (re.compile(r"^/api/person$"), "set_person"),
    (re.compile(r"^/api/person/delete$"), "delete_person"),
    (re.compile(r"^/api/open$"), "set_open"),
]


class Handler(BaseHTTPRequestHandler):
    kitchen = None
    server_version = "FamilyKitchen/1.0"

    def log_message(self, fmt, *args):  # keep the Terminal quiet
        pass

    def _send(self, status, body, ctype, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj):
        body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        self._send(status, body.encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        try:
            url = urlparse(self.path)
            path = url.path
            if path in ("/", "/order"):
                self._send(200, FAMILY_PAGE, "text/html; charset=utf-8")
            elif path == "/kitchen":
                self._send(200, KITCHEN_PAGE, "text/html; charset=utf-8")
            elif path == "/fonts.css":
                self._send(200, FONTS_CSS, "text/css; charset=utf-8", "public, max-age=604800")
            elif path == "/api/state":
                try:
                    since = int(parse_qs(url.query).get("since", ["-1"])[0])
                except ValueError:
                    since = -1
                body = self.kitchen.wait_for_change(since)
                self._json(200, body if body is not None else {"unchanged": True})
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon", "public, max-age=604800")
            else:
                self._json(404, {"error": "not_found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_HEAD = do_GET

    def do_POST(self):
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 20000:
                    raise ApiError(413, "too_large")
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    raise ApiError(400, "bad_request")
                if not isinstance(data, dict):
                    raise ApiError(400, "bad_request")
                path = urlparse(self.path).path
                for pattern, method in POST_ROUTES:
                    m = pattern.match(path)
                    if m:
                        k = self.kitchen
                        with k.cond:
                            if method == "delete_item_route":
                                result = k.delete_item(m.group(1))
                            elif method == "delete_dish_route":
                                result = k.delete_dish(m.group(1))
                            else:
                                result = getattr(k, method)(*(m.groups() + (data,)))
                        self._json(200, result)
                        return
                raise ApiError(404, "not_found")
            except ApiError as err:
                self._json(err.status, {"error": err.code})
        except (BrokenPipeError, ConnectionResetError):
            pass


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

COMMON_CSS = r"""
:root{--ink:#16181b;--muted:#5f666e;--line:#d6dadf;--bg:#f3f4f6;--yellow:#ffd43b;--red:#d4261c;
--green:#1d8f4e;--ice:#d3e9f5;--dark:#1b1c1e;
--head:"Barlow Condensed","Avenir Next Condensed","Arial Narrow",sans-serif;
--body:"Barlow",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;font-family:var(--body);font-size:17px;line-height:1.35;color:var(--ink);background:var(--bg)}
h1,h2,h3{font-family:var(--head);font-weight:700;margin:0;line-height:1.1}
button,input,select,textarea{font:inherit;color:inherit}
button{cursor:pointer;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
.btn{display:inline-flex;align-items:center;justify-content:center;border:0;border-radius:8px;
padding:14px 22px;font-weight:600;font-size:19px;background:var(--dark);color:#fff;text-align:center}
.btn.yellow{background:var(--yellow);color:var(--ink)}
.btn:disabled{opacity:.4;cursor:default}
.link{background:none;border:0;padding:6px 4px;text-decoration:underline;text-underline-offset:3px;
font-size:18px;color:inherit}
.opt{border:2px solid var(--ink);background:#fff;border-radius:10px;padding:10px 16px;font-weight:600;font-size:17px}
.opt.on{background:var(--ink);color:#fff}
input[type=text],select,textarea{width:100%;border:2px solid var(--line);border-radius:10px;padding:12px;
background:#fff;font-size:17px}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--ink)}
.always{border:3px solid var(--red);color:var(--red);padding:9px 14px;font-weight:600}
.offline{position:sticky;top:0;z-index:40;background:var(--red);color:#fff;text-align:center;padding:10px;font-weight:600}
.toast{position:fixed;left:50%;bottom:100px;transform:translateX(-50%);z-index:50;background:var(--dark);color:#fff;
padding:12px 20px;border-radius:10px;font-weight:600;max-width:90vw;text-align:center;box-shadow:0 4px 16px rgba(0,0,0,.3)}
.muted{color:var(--muted)}
"""

FAMILY_CSS = r"""
body{background:#fff;padding-bottom:120px}
.topbar{display:flex;align-items:center;gap:10px;background:var(--dark);color:#fff;padding:12px 20px;
padding-top:max(12px,env(safe-area-inset-top))}
.topbar .brand{font-family:var(--head);font-weight:700;font-size:26px}
.topbar .me{margin-left:auto;background:none;border:0;color:#fff;font-size:17px;padding:4px}
.topbar .me u{text-underline-offset:3px}
.lang{border:2px solid currentColor;background:none;border-radius:8px;padding:3px 10px;font-weight:600;font-size:15px}
.banner{padding:16px 20px;text-align:center;font-family:var(--head);font-weight:700;font-size:26px}
.banner.closed{background:var(--yellow)}
.banner.ready{background:var(--green);color:#fff}
main{max-width:520px;margin:0 auto;padding:4px 20px 20px}
main h2{font-size:34px;margin:30px 0 16px}
.dishes{display:grid;gap:12px}
.dish{display:block;width:100%;text-align:left;border:3px solid var(--ink);background:#fff;border-radius:10px;padding:14px 18px}
.dish.on{background:var(--yellow)}
.dish .n{display:block;font-family:var(--head);font-weight:700;font-size:28px;line-height:1.15}
.dish .u{display:block;color:var(--muted);font-size:16px;margin-top:2px}
.dish.on .u{color:var(--ink)}
.fridge{position:relative;border-radius:26px;padding:16px 16px 18px;margin-bottom:40px;
background:linear-gradient(90deg,#a9170f,#d42a20 30%,#cf251b 70%,#a9170f);box-shadow:0 2px 0 #8f130d}
.fridge::before,.fridge::after{content:"";position:absolute;bottom:-14px;width:34px;height:14px;background:var(--ink)}
.fridge::before{left:38px}
.fridge::after{right:38px}
.comp{position:relative;padding:16px 40px 18px 14px;border-bottom:7px solid #c4c9cf}
.comp.ice{background:#cfe6f3}
.comp.cold{background:#eef0f3}
.comp{border-radius:3px}
.comp:first-child{border-radius:18px 18px 3px 3px}
.comp + .comp{margin-top:16px}
.comp::after{content:"";position:absolute;right:13px;top:18px;width:12px;height:calc(100% - 64px);max-height:150px;
min-height:40px;background:#fff;border-radius:6px;box-shadow:0 1px 2px rgba(0,0,0,.25)}
.comp h3,.cupboard h3{font-size:26px;margin:0 0 16px}
.shelf{display:flex;flex-wrap:wrap;gap:10px}
.food{min-width:112px;text-align:left;background:#fff;border:2px solid #a2a9b1;border-top:10px solid #7a838c;
border-radius:8px;padding:9px 16px 8px;font-size:20px;font-weight:500;line-height:1.25}
.food small{display:block;font-size:15px;color:var(--muted);font-weight:400}
.food.on{background:var(--yellow);border:3px solid var(--ink);border-top:10px solid var(--ink);padding:8px 15px 7px}
.food.on small{color:var(--ink)}
.cupboard{background:#f0dcc0;border:16px solid #b77a3e;border-radius:4px;padding:16px 16px 20px;
box-shadow:inset 0 -7px 0 #e2ccae}
.empty{color:var(--muted);font-size:18px;padding:12px 0}
.field{margin:22px 0}
.field .lbl{font-weight:500;font-size:20px;margin-bottom:10px}
.seg{display:flex;flex-wrap:wrap;gap:10px}
.seg + select{margin-top:12px}
textarea{resize:vertical;min-height:60px}
.always-me{margin-top:10px;font-size:16px}
.sendbar{position:fixed;left:0;right:0;bottom:0;z-index:20;background:var(--dark);color:#fff;display:flex;
align-items:center;gap:14px;padding:14px 20px;padding-bottom:max(14px,env(safe-area-inset-bottom))}
.sendbar .sum{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:19px}
.sendbar .sum.none{color:#9aa0a6}
.card{border:2px solid var(--ink);border-radius:10px;overflow:hidden;margin-bottom:14px}
.card .hd{display:flex;justify-content:space-between;align-items:baseline;gap:10px;padding:10px 16px;
background:var(--yellow);font-family:var(--head);font-weight:700;font-size:24px}
.card.cooking .hd{background:var(--red);color:#fff}
.card.ready .hd{background:var(--green);color:#fff}
.card.served .hd,.card.cancelled .hd{background:var(--line)}
.card .bd{padding:12px 16px 14px}
.card .what{font-family:var(--head);font-weight:700;font-size:24px;line-height:1.15}
.card .prefs{color:var(--muted);margin-top:2px}
.steps{display:flex;gap:6px;margin-top:12px}
.steps i{flex:1;height:8px;border-radius:4px;background:#e3e6ea}
.steps i.done{background:var(--ink)}
.others .row{display:flex;align-items:center;gap:12px;padding:14px 0;border-top:1px solid var(--line)}
.others .row:first-of-type{border-top:0}
.others .txt{flex:1;min-width:0}
.others .who{font-family:var(--head);font-weight:700;font-size:24px}
.setup .known{display:flex;flex-wrap:wrap;gap:10px;margin:4px 0 20px}
.setup label{display:block;margin:16px 0}
.setup label span{display:block;font-weight:500;font-size:18px;margin-bottom:8px}
.setup .btn{width:100%;margin-top:10px}
"""

KITCHEN_CSS = r"""
body{background:#c9cdd2;min-height:100vh}
.kbar{position:sticky;top:0;z-index:10;display:flex;align-items:center;flex-wrap:wrap;gap:6px 6px;
background:var(--dark);padding:14px 20px}
.tab{background:none;border:0;color:#fff;font-family:var(--head);font-weight:700;font-size:27px;padding:5px 18px;border-radius:7px}
.tab.on{background:var(--yellow);color:var(--ink)}
.kbar .right{margin-left:auto;display:flex;gap:12px;align-items:center}
.pill{border-radius:8px;padding:11px 22px;font-weight:600;font-size:18px;border:2px solid #6b7178;background:transparent;color:#fff}
.pill.white{background:#fff;color:var(--ink);border-color:#fff}
.pill.yellow{background:var(--yellow);color:var(--ink);border-color:var(--yellow)}
.pill.red{background:var(--red);border-color:var(--red)}
.pill.small{padding:6px 12px;font-size:15px}
.kbar.flash{animation:flash 1.2s ease-in-out 3}
@keyframes flash{50%{background:var(--yellow)}}
.totals{background:#fff;display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 32px;padding:14px 26px 16px;
box-shadow:inset 0 -9px 8px -6px rgba(0,0,0,.25)}
.totals .lbl{font-size:21px}
.totals b{font-family:var(--head);font-weight:700;font-size:31px}
.totals .x{font-size:21px;margin-left:4px}
.board{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:24px;padding:20px 26px;align-items:start}
.ticket{background:#fff;box-shadow:0 2px 6px rgba(0,0,0,.18)}
.ticket .hd{display:flex;align-items:baseline;justify-content:space-between;gap:10px;padding:12px 18px;background:var(--yellow)}
.ticket.cooking .hd{background:var(--red);color:#fff}
.ticket.ready .hd{background:var(--green);color:#fff}
.ticket .who{font-family:var(--head);font-weight:700;font-size:38px;line-height:1.05;overflow-wrap:anywhere}
.ticket .age{font-weight:500;font-size:21px;white-space:nowrap}
.ticket .sub{padding:12px 18px;font-weight:600;font-size:20px;border-bottom:2px dashed var(--line)}
.ticket .sub .late{color:var(--red)}
.ticket .bd{padding:16px 18px 12px}
.ticket .always{font-size:20px;margin-bottom:16px}
.ticket .line{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
.ticket .it{font-family:var(--head);font-weight:700;font-size:34px;line-height:1.22}
.ticket .uses{color:var(--muted);font-size:20px;margin:0 0 6px}
.tag{flex:none;background:var(--ice);color:#163f57;font-weight:600;font-size:16px;padding:2px 8px;border-radius:4px;margin-top:9px}
.ticket .prefs{font-size:21px;margin-top:14px}
.ticket .note{font-size:21px;font-weight:600;margin-top:14px}
.ticket .why{color:var(--muted);margin-top:8px}
.ticket .btn{width:100%;margin-top:18px;font-size:23px;padding:17px}
.ticket .links{display:flex;justify-content:space-between;gap:8px;margin-top:12px}
.nothing{grid-column:1/-1;background:#fff;padding:30px;font-size:21px;text-align:center}
.done{margin:0 26px 30px;background:#fff;padding:6px 20px 14px}
.done summary{cursor:pointer;font-family:var(--head);font-weight:700;font-size:24px;padding:10px 0}
.done .row{display:flex;gap:14px;align-items:baseline;padding:8px 0;border-top:1px solid var(--line);font-size:18px}
.done .row .st{margin-left:auto;color:var(--muted);white-space:nowrap}
.panel{max-width:1040px;margin:0 auto;padding:24px 20px 60px}
.kcard{background:#fff;padding:20px 22px;margin-bottom:22px;box-shadow:0 2px 6px rgba(0,0,0,.12)}
.kcard h2{font-size:32px;margin-bottom:6px}
.kcard p{margin:0 0 14px;color:var(--muted)}
.addrow{display:flex;gap:10px;flex-wrap:wrap}
.addrow input{flex:3;min-width:200px}
.addrow select{flex:1;min-width:140px;width:auto}
.kcard>.frow:first-child{border-top:0}
.frow{display:flex;align-items:center;flex-wrap:wrap;gap:10px 16px;padding:12px 0;border-top:1px solid var(--line)}
.frow .nm{flex:1;min-width:150px;font-size:21px;font-weight:600}
.frow.off .nm{color:#9aa0a6;text-decoration:line-through}
.frow .warn{flex-basis:100%;color:var(--red);font-weight:600;font-size:16px}
.frow .chips{flex-basis:100%}
.toggle{border:2px solid var(--ink);border-radius:8px;padding:8px 14px;font-weight:600;background:var(--ink);color:#fff;min-width:118px}
.toggle.off{background:#fff;color:var(--ink)}
.stepper{display:inline-flex;align-items:center;gap:6px}
.stepper button{width:40px;height:40px;border:2px solid var(--ink);background:#fff;border-radius:8px;font-size:22px;font-weight:700;line-height:1}
.stepper b{min-width:68px;text-align:center;font-weight:600}
.stepper b.zero{color:var(--red)}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{border:2px dashed #9aa2ab;background:#fff;border-radius:999px;padding:6px 14px;font-size:16px}
.chip.on{border-style:solid;border-color:var(--ink);background:var(--yellow);font-weight:600}
.quick{margin-top:14px}
.quick .lbl{font-size:15px;color:var(--muted);margin-bottom:6px}
.qr-wrap{display:flex;gap:26px;flex-wrap:wrap;align-items:flex-start}
.qr svg{display:block;width:260px;height:260px}
.qr-text{flex:1;min-width:260px}
.qr-text h3{font-size:24px;margin:18px 0 8px}
.qr-text h3:first-child{margin-top:0}
.url{font-family:ui-monospace,Menlo,monospace;font-size:20px;background:var(--bg);border:2px solid var(--line);
padding:10px 12px;border-radius:8px;word-break:break-all;-webkit-user-select:all;user-select:all}
.alert{color:var(--red);font-weight:600;margin-top:12px}
.prow{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px;padding:12px 0;border-top:1px solid var(--line)}
.prow .nm{font-family:var(--head);font-weight:700;font-size:26px;min-width:120px}
.prow .al{flex:1;min-width:200px}
#print-area{display:none}
@media print{
 body.printing>*:not(#print-area){display:none!important}
 body.printing{background:#fff}
 body.printing #print-area{display:block}
 #print-area .ticket{box-shadow:none;border:3px solid #000;max-width:420px}
 #print-area .ticket .hd{background:#fff!important;color:#000!important;border-bottom:3px solid #000}
 #print-area .btn,#print-area .links{display:none}
 #print-area .tag{border:1px solid #000;background:#fff}
 #print-area .qr-print{text-align:center;padding-top:40px}
 #print-area .qr-print svg{width:9cm;height:9cm}
 #print-area .qr-print h1{font-size:44px;margin-bottom:20px}
 #print-area .qr-print p{font-size:20px;font-family:ui-monospace,Menlo,monospace}
}
"""

COMMON_JS = r"""
'use strict';
const T = {
en: {
  brand: 'Family Kitchen', offline: 'Lost connection to the kitchen. Is the Mac still on?',
  closed: 'The kitchen is closed right now',
  who_title: "Who's eating?", who_sub: 'Only needed once on this phone.', known: 'Tap your name:',
  your_name: 'Your name', always_lbl: 'Always (allergies, things you never eat)',
  always_ph: 'e.g. no mushrooms, nut allergy', go: "Let's eat", change: 'change',
  pick_dish: 'Pick a dish', build: 'Or build your own', build_only: 'Build your plate',
  nothing_yet: "The kitchen hasn't added any food yet.",
  freezer: 'Freezer', fridge: 'Fridge', pantry: 'Cupboard', left: n => `${n} left`,
  how: 'How do you like it?', style_lbl: 'Cooked how', spice_lbl: 'How spicy', size_lbl: 'Portion',
  when_lbl: 'When', note_lbl: 'Anything else?', note_ph: 'e.g. crispy skin please',
  style_chef: "Cook's choice", style_fried: 'Pan-fried', style_boiled: 'Boiled', style_steamed: 'Steamed',
  style_oven: 'Oven-baked', style_grilled: 'Grilled', style_raw: 'Raw / salad',
  spice_0: 'Not spicy', spice_1: 'A little spicy', spice_2: 'Spicy', spice_3: 'Very spicy',
  size_S: 'Small', size_M: 'Normal', size_L: 'Big', psize_S: 'Small portion', psize_L: 'Big portion',
  when_asap: 'As soon as possible', when_together: 'With everyone', when_pick: 'At a time',
  when_at: x => `At ${x}`,
  send: 'Send to kitchen', nothing_picked: 'Nothing picked yet', sent: 'Sent! The kitchen has your order.',
  your_orders: 'Your orders', your_always: x => `On all your orders: ${x}`,
  st_new: 'Sent', st_cooking: 'Cooking', st_ready: 'Ready!', st_served: 'Served', st_cancelled: 'Cancelled',
  cant_make: "The kitchen can't make this.", you_cancelled: 'You cancelled this.',
  cancel: 'Cancel order', confirm_cancel: 'Cancel this order?', ready_banner: 'Your food is ready!',
  others: 'What the others are having', same: 'Same for me', copied: 'Copied. Check it, then send.',
  no: n => `No. ${n}`, just_now: 'just now', min: m => `${m} min`, hmin: (h, m) => `${h} h ${m} min`,
  err_closed: 'The kitchen is closed right now.', err_sold_out: 'Sorry, something you picked just ran out.',
  err_name: 'Please type your name.', err_too_late: 'Too late, the kitchen has already started.',
  err_exists: 'That is already on the list.', err_generic: "That didn't work. Please try again.",
  tab_orders: 'Orders', tab_food: 'Food', tab_menu: 'Menu', tab_family: 'Family and phones',
  bell_off: 'Bell is off', bell_on: 'Bell is on', is_open: 'Kitchen is open', is_closed: 'Kitchen is closed',
  still: 'Still to cook:', nothing_to_cook: 'Nothing to cook right now.',
  n_big: n => `${n} big`, n_small: n => `${n} small`,
  start: 'Start cooking', ready: 'Ready', served: 'Served', step_back: 'Step back', cant: "Can't make it",
  print: 'Print', cant_reason: 'Tell them why? (optional)', frozen: 'Frozen', uses: x => `Uses ${x}`,
  always_t: x => `Always: ${x}`, late: 'late',
  no_orders: 'No orders yet. New ones appear here by themselves.',
  done_title: n => `Done today (${n})`, clear: 'Clear list', by_family: 'cancelled by them',
  food_sub: 'Add what you really have. Only food marked “On offer” is shown to the family.',
  add_food_ph: 'New food, e.g. Salmon', add: 'Add', quick: 'Quick add:',
  on_offer: 'On offer', hidden: 'Hidden', limit: 'Limit portions', no_limit: 'No limit',
  n_left: n => `${n} left`, delete: 'Delete', confirm_delete: x => `Delete “${x}”?`,
  menu_title: 'Dishes', menu_sub: 'A dish is shown when everything it uses is on offer. Each order uses one portion of every ingredient.',
  dish_ph: 'Dish, e.g. Kimchi fried rice', uses_lbl: 'Tap what it uses:', add_dish: 'Add dish',
  needs_food: 'Add food in the Food tab first.', missing: x => `Not shown: ${x} not on offer`,
  no_dishes: 'No dishes yet. The family can still build their own plate.',
  phones_title: 'Phones', phones_sub: 'Scan with the phone camera. The phone must be on the same Wi-Fi. No app or account needed.',
  print_qr: 'Print QR code', ipad_title: 'Kitchen iPad',
  ipad_sub: 'Open this in Safari on the iPad. Set Auto-Lock to “Never” while you cook.',
  no_wifi: "This Mac doesn't seem to be on Wi-Fi, so phones can't reach it.",
  people_title: 'Family', people_sub: 'Everyone who has ordered. “Always” is shown in red on every ticket.',
  no_people: 'Nobody yet.', edit: 'Edit', remove: 'Remove',
  always_prompt: x => `Always for ${x} (allergies, things they never eat):`,
  new_order: 'New order!', qr_caption: 'Scan to order food',
},
de: {
  brand: 'Familienküche', offline: 'Keine Verbindung zur Küche. Ist der Mac noch an?',
  closed: 'Die Küche ist gerade geschlossen',
  who_title: 'Wer isst mit?', who_sub: 'Nur einmal auf diesem Handy nötig.', known: 'Tippe auf deinen Namen:',
  your_name: 'Dein Name', always_lbl: 'Immer (Allergien, was du nie isst)',
  always_ph: 'z. B. keine Pilze, Nussallergie', go: 'Los geht’s', change: 'ändern',
  pick_dish: 'Wähle ein Gericht', build: 'Oder stell es selbst zusammen', build_only: 'Stell deinen Teller zusammen',
  nothing_yet: 'Die Küche hat noch kein Essen eingetragen.',
  freezer: 'Gefrierfach', fridge: 'Kühlschrank', pantry: 'Vorratsschrank', left: n => `noch ${n}`,
  how: 'Wie hättest du es gern?', style_lbl: 'Zubereitung', spice_lbl: 'Wie scharf', size_lbl: 'Portion',
  when_lbl: 'Wann', note_lbl: 'Sonst noch was?', note_ph: 'z. B. Haut bitte knusprig',
  style_chef: 'Wie der Koch will', style_fried: 'Gebraten', style_boiled: 'Gekocht', style_steamed: 'Gedämpft',
  style_oven: 'Aus dem Ofen', style_grilled: 'Gegrillt', style_raw: 'Roh / Salat',
  spice_0: 'Nicht scharf', spice_1: 'Etwas scharf', spice_2: 'Scharf', spice_3: 'Sehr scharf',
  size_S: 'Klein', size_M: 'Normal', size_L: 'Groß', psize_S: 'Kleine Portion', psize_L: 'Große Portion',
  when_asap: 'So schnell wie möglich', when_together: 'Mit allen zusammen', when_pick: 'Zu einer Uhrzeit',
  when_at: x => `Um ${x}`,
  send: 'An die Küche senden', nothing_picked: 'Noch nichts ausgewählt', sent: 'Gesendet! Die Küche hat deine Bestellung.',
  your_orders: 'Deine Bestellungen', your_always: x => `Auf allen deinen Bestellungen: ${x}`,
  st_new: 'Gesendet', st_cooking: 'Wird gekocht', st_ready: 'Fertig!', st_served: 'Serviert', st_cancelled: 'Storniert',
  cant_make: 'Die Küche kann das nicht machen.', you_cancelled: 'Du hast das storniert.',
  cancel: 'Bestellung stornieren', confirm_cancel: 'Diese Bestellung stornieren?', ready_banner: 'Dein Essen ist fertig!',
  others: 'Das essen die anderen', same: 'Für mich auch', copied: 'Übernommen. Prüfen, dann senden.',
  no: n => `Nr. ${n}`, just_now: 'gerade eben', min: m => `${m} Min.`, hmin: (h, m) => `${h} Std. ${m} Min.`,
  err_closed: 'Die Küche ist gerade geschlossen.', err_sold_out: 'Etwas davon ist leider gerade alle.',
  err_name: 'Bitte gib deinen Namen ein.', err_too_late: 'Zu spät, die Küche hat schon angefangen.',
  err_exists: 'Das steht schon auf der Liste.', err_generic: 'Das hat nicht geklappt. Bitte nochmal versuchen.',
  tab_orders: 'Bestellungen', tab_food: 'Essen', tab_menu: 'Gerichte', tab_family: 'Familie und Handys',
  bell_off: 'Klingel ist aus', bell_on: 'Klingel ist an', is_open: 'Küche ist offen', is_closed: 'Küche ist zu',
  still: 'Noch zu kochen:', nothing_to_cook: 'Gerade nichts zu kochen.',
  n_big: n => `${n} groß`, n_small: n => `${n} klein`,
  start: 'Kochen starten', ready: 'Fertig', served: 'Serviert', step_back: 'Zurück', cant: 'Geht nicht',
  print: 'Drucken', cant_reason: 'Warum? (optional)', frozen: 'Gefroren', uses: x => `Mit ${x}`,
  always_t: x => `Immer: ${x}`, late: 'zu spät',
  no_orders: 'Noch keine Bestellungen. Neue erscheinen hier von selbst.',
  done_title: n => `Heute erledigt (${n})`, clear: 'Liste leeren', by_family: 'selbst storniert',
  food_sub: 'Trag ein, was wirklich da ist. Die Familie sieht nur Essen, das „Im Angebot“ ist.',
  add_food_ph: 'Neues Essen, z. B. Lachs', add: 'Hinzufügen', quick: 'Schnell hinzufügen:',
  on_offer: 'Im Angebot', hidden: 'Versteckt', limit: 'Portionen begrenzen', no_limit: 'Keine Grenze',
  n_left: n => `noch ${n}`, delete: 'Löschen', confirm_delete: x => `„${x}“ löschen?`,
  menu_title: 'Gerichte', menu_sub: 'Ein Gericht wird angezeigt, wenn alles, was es braucht, im Angebot ist. Jede Bestellung verbraucht eine Portion jeder Zutat.',
  dish_ph: 'Gericht, z. B. Kimchi-Bratreis', uses_lbl: 'Tippe an, was es braucht:', add_dish: 'Gericht hinzufügen',
  needs_food: 'Trag zuerst Essen im Tab „Essen“ ein.', missing: x => `Nicht sichtbar: ${x} nicht im Angebot`,
  no_dishes: 'Noch keine Gerichte. Die Familie kann trotzdem selbst zusammenstellen.',
  phones_title: 'Handys', phones_sub: 'Mit der Handykamera scannen. Das Handy muss im selben WLAN sein. Keine App, kein Konto.',
  print_qr: 'QR-Code drucken', ipad_title: 'Küchen-iPad',
  ipad_sub: 'Auf dem iPad in Safari öffnen. Beim Kochen „Automatische Sperre“ auf „Nie“ stellen.',
  no_wifi: 'Der Mac scheint nicht im WLAN zu sein. Handys erreichen ihn so nicht.',
  people_title: 'Familie', people_sub: 'Alle, die schon bestellt haben. „Immer“ steht rot auf jedem Bon.',
  no_people: 'Noch niemand.', edit: 'Ändern', remove: 'Entfernen',
  always_prompt: x => `Immer für ${x} (Allergien, was nie gegessen wird):`,
  new_order: 'Neue Bestellung!', qr_caption: 'Scannen und Essen bestellen',
}};

let LANG = localStorage.getItem('fk-lang') || ((navigator.language || 'en').toLowerCase().startsWith('de') ? 'de' : 'en');
document.documentElement.lang = LANG;
function t(k, ...a) {
  let v = T[LANG][k];
  if (v === undefined) v = T.en[k];
  if (v === undefined) return k;
  return typeof v === 'function' ? v(...a) : v;
}
function setLang(l) { LANG = l; localStorage.setItem('fk-lang', l); document.documentElement.lang = l; }
function applyStatic() {
  document.querySelectorAll('[data-t]').forEach(e => { e.textContent = t(e.dataset.t); });
  document.querySelectorAll('[data-tp]').forEach(e => { e.placeholder = t(e.dataset.tp); });
  const lb = document.getElementById('lang');
  if (lb) lb.textContent = LANG === 'de' ? 'EN' : 'DE';
}

const $ = (s, r = document) => r.querySelector(s);
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const k in (attrs || {})) {
    const v = attrs[k];
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'value') e.value = v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    e.append(c instanceof Node ? c : String(c));
  }
  return e;
}
const memo = {};
function section(el, key, build) {
  if (memo[el.id] === key) return;
  memo[el.id] = key;
  el.replaceChildren(...[build()].flat(Infinity).filter(x => x !== null && x !== undefined && x !== false));
}
function resetMemo() { for (const k in memo) delete memo[k]; }
const lc = s => (s || '').trim().replace(/\s+/g, ' ').toLowerCase();
const sleep = ms => new Promise(r => setTimeout(r, ms));
let OFFSET = 0;
const now = () => Date.now() / 1000 + OFFSET;
function ago(ts) {
  const m = Math.floor((now() - ts) / 60);
  if (m < 1) return t('just_now');
  if (m < 60) return t('min', m);
  return t('hmin', Math.floor(m / 60), m % 60);
}
function clock(ts) { const d = new Date(ts * 1000); return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0'); }
function whenText(o) {
  if (o.when === 'together') return t('when_together');
  if (o.when === 'asap' || !o.when) return t('when_asap');
  return t('when_at', o.when);
}
function prefsText(o) {
  const p = [];
  if (o.style && o.style !== 'chef') p.push(t('style_' + o.style));
  p.push(t('spice_' + o.spice));
  if (o.size !== 'M') p.push(t('psize_' + o.size));
  return p.join(' · ');
}
const orderNames = o => o.dishes.map(d => d.name).concat(o.items.map(i => i.name));
const itemOk = it => it.on && it.left !== 0;
function dishOk(d, items) {
  if (!d.on || d.left === 0) return false;
  return d.uses.every(id => { const it = items.find(x => x.id === id); return it && itemOk(it); });
}

async function api(path, body) {
  let r;
  try {
    r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  } catch (e) { throw new Error('generic'); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || 'generic');
  return j;
}
function errText(e) { const k = 'err_' + (e && e.message); return T.en[k] ? t(k) : t('err_generic'); }
let toastTimer = null;
function toast(msg) {
  let el = $('#toast');
  if (!el) { el = h('div', { id: 'toast', class: 'toast', role: 'status' }); document.body.append(el); }
  el.textContent = msg; el.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { el.hidden = true; }, 3200);
}

let pollCtl = null, kick = false;
async function poll(onState) {
  let v = -1, fails = 0;
  for (;;) {
    pollCtl = new AbortController();
    const timer = setTimeout(() => pollCtl.abort(), 40000);
    try {
      const r = await fetch('/api/state?since=' + v, { cache: 'no-store', signal: pollCtl.signal });
      if (!r.ok) throw new Error('http');
      const j = await r.json();
      fails = 0; kick = false; $('#offline').hidden = true;
      if (!j.unchanged) { v = j.version; OFFSET = j.now - Date.now() / 1000; onState(j); }
    } catch (e) {
      if (kick) { kick = false; v = -1; continue; }
      if (++fails > 1) $('#offline').hidden = false;
      await sleep(2000);
    } finally { clearTimeout(timer); }
  }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && pollCtl) { kick = true; pollCtl.abort(); }
});
"""

QR_JS = r"""
// Small QR code encoder (byte mode, error correction M, versions 1-6: up to 106 bytes).
const QR = (() => {
  const SPEC = [[1, 10, 1, 16], [2, 16, 1, 28], [3, 26, 1, 44], [4, 18, 2, 32], [5, 24, 2, 43], [6, 16, 4, 27]];
  const ALIGN = { 2: 18, 3: 22, 4: 26, 5: 30, 6: 34 };
  function mul(x, y) { let z = 0; for (let i = 7; i >= 0; i--) { z = (z << 1) ^ ((z >>> 7) * 0x11D); z ^= ((y >>> i) & 1) * x; } return z; }
  function divisor(deg) {
    const r = new Array(deg).fill(0); r[deg - 1] = 1; let root = 1;
    for (let i = 0; i < deg; i++) {
      for (let j = 0; j < deg; j++) { r[j] = mul(r[j], root); if (j + 1 < deg) r[j] ^= r[j + 1]; }
      root = mul(root, 2);
    }
    return r;
  }
  function remainder(data, div) {
    const r = div.map(() => 0);
    for (const b of data) { const f = b ^ r.shift(); r.push(0); div.forEach((c, i) => { r[i] ^= mul(c, f); }); }
    return r;
  }
  function encode(text) {
    const bytes = Array.from(new TextEncoder().encode(text));
    const spec = SPEC.find(s => 12 + bytes.length * 8 <= s[2] * s[3] * 8);
    if (!spec) throw new Error('QR text too long');
    const [ver, ecLen, nb, dl] = spec, cap = nb * dl, size = ver * 4 + 17;
    const bits = [], put = (v, n) => { for (let i = n - 1; i >= 0; i--) bits.push((v >>> i) & 1); };
    put(4, 4); put(bytes.length, 8); bytes.forEach(b => put(b, 8));
    put(0, Math.min(4, cap * 8 - bits.length));
    while (bits.length % 8) bits.push(0);
    const data = [];
    for (let i = 0; i < bits.length; i += 8) { let v = 0; for (let j = 0; j < 8; j++) v = (v << 1) | bits[i + j]; data.push(v); }
    for (let p = 0xEC; data.length < cap; p ^= 0xEC ^ 0x11) data.push(p);
    const div = divisor(ecLen), blocks = [], ecs = [];
    for (let b = 0; b < nb; b++) { const blk = data.slice(b * dl, (b + 1) * dl); blocks.push(blk); ecs.push(remainder(blk, div)); }
    const all = [];
    for (let i = 0; i < dl; i++) blocks.forEach(b => all.push(b[i]));
    for (let i = 0; i < ecLen; i++) ecs.forEach(e => all.push(e[i]));

    const m = [], fn = [];
    for (let y = 0; y < size; y++) { m.push(new Array(size).fill(false)); fn.push(new Array(size).fill(false)); }
    const set = (x, y, d) => { m[y][x] = d; fn[y][x] = true; };
    for (let i = 0; i < size; i++) { set(6, i, i % 2 === 0); set(i, 6, i % 2 === 0); }
    const finder = (cx, cy) => {
      for (let dy = -4; dy <= 4; dy++) for (let dx = -4; dx <= 4; dx++) {
        const x = cx + dx, y = cy + dy, d = Math.max(Math.abs(dx), Math.abs(dy));
        if (x >= 0 && x < size && y >= 0 && y < size) set(x, y, d !== 2 && d !== 4);
      }
    };
    finder(3, 3); finder(size - 4, 3); finder(3, size - 4);
    if (ALIGN[ver]) {
      const c = ALIGN[ver];
      for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) set(c + dx, c + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
    }
    const format = mask => {
      const d = (0 << 3) | mask; // level M = 00
      let rem = d;
      for (let i = 0; i < 10; i++) rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
      const b = ((d << 10) | rem) ^ 0x5412, bit = i => ((b >>> i) & 1) !== 0;
      for (let i = 0; i <= 5; i++) set(8, i, bit(i));
      set(8, 7, bit(6)); set(8, 8, bit(7)); set(7, 8, bit(8));
      for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
      for (let i = 0; i < 8; i++) set(size - 1 - i, 8, bit(i));
      for (let i = 8; i < 15; i++) set(8, size - 15 + i, bit(i));
      set(8, size - 8, true);
    };
    format(0);
    let i = 0;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < size; vert++) {
        for (let j = 0; j < 2; j++) {
          const x = right - j, up = ((right + 1) & 2) === 0, y = up ? size - 1 - vert : vert;
          if (!fn[y][x] && i < all.length * 8) { m[y][x] = ((all[i >>> 3] >>> (7 - (i & 7))) & 1) === 1; i++; }
        }
      }
    }
    const MASKS = [
      (x, y) => (x + y) % 2 === 0, (x, y) => y % 2 === 0, (x, y) => x % 3 === 0, (x, y) => (x + y) % 3 === 0,
      (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0, (x, y) => (x * y) % 2 + (x * y) % 3 === 0,
      (x, y) => ((x * y) % 2 + (x * y) % 3) % 2 === 0, (x, y) => ((x + y) % 2 + (x * y) % 3) % 2 === 0];
    const apply = k => { for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) if (!fn[y][x] && MASKS[k](x, y)) m[y][x] = !m[y][x]; };
    const penalty = () => {
      let p = 0, dark = 0;
      for (let a = 0; a < size; a++) {
        let rr = 1, rc = 1;
        for (let b = 1; b <= size; b++) {
          if (b < size && m[a][b] === m[a][b - 1]) rr++; else { if (rr >= 5) p += rr - 2; rr = 1; }
          if (b < size && m[b][a] === m[b - 1][a]) rc++; else { if (rc >= 5) p += rc - 2; rc = 1; }
        }
      }
      for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) {
        if (m[y][x]) dark++;
        if (x < size - 1 && y < size - 1 && m[y][x] === m[y][x + 1] && m[y][x] === m[y + 1][x] && m[y][x] === m[y + 1][x + 1]) p += 3;
      }
      const total = size * size;
      p += (Math.ceil(Math.abs(dark * 20 - total * 10) / total) - 1) * 10;
      return p;
    };
    let best = 0, bestP = Infinity;
    for (let k = 0; k < 8; k++) { apply(k); format(k); const p = penalty(); if (p < bestP) { bestP = p; best = k; } apply(k); }
    apply(best); format(best);
    return m;
  }
  function svg(text) {
    const m = encode(text), n = m.length, q = 4, w = n + 2 * q;
    let d = '';
    for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) if (m[y][x]) d += `M${x + q} ${y + q}h1v1h-1z`;
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${w}" shape-rendering="crispEdges" role="img" aria-label="QR code"><rect width="${w}" height="${w}" fill="#fff"/><path d="${d}" fill="#000"/></svg>`;
  }
  return { encode, svg };
})();
"""

FAMILY_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1b1c1e"><meta name="apple-mobile-web-app-capable" content="yes">
<title>Family Kitchen</title>
<link rel="stylesheet" href="/fonts.css"><style>/*CSS*/</style></head>
<body class="family">
<div id="offline" class="offline" hidden data-t="offline"></div>
<header class="topbar">
  <span class="brand" data-t="brand"></span>
  <button id="me" class="me" type="button" hidden></button>
  <button id="lang" class="lang" type="button"></button>
</header>
<div id="closed" class="banner closed" hidden data-t="closed"></div>
<div id="ready" class="banner ready" hidden data-t="ready_banner"></div>

<main id="setup" class="setup" hidden>
  <h2 data-t="who_title"></h2>
  <p class="muted" data-t="who_sub"></p>
  <div id="known-wrap" hidden><div class="muted" data-t="known"></div><div id="known" class="known"></div></div>
  <label><span data-t="your_name"></span><input id="setup-name" type="text" maxlength="30" autocomplete="given-name"></label>
  <label><span data-t="always_lbl"></span><input id="setup-always" type="text" maxlength="200" data-tp="always_ph"></label>
  <button id="setup-go" class="btn yellow" type="button" data-t="go"></button>
</main>

<main id="app" hidden>
  <div id="mine"></div>
  <div id="dish-wrap"></div>
  <div id="food-wrap"></div>
  <h2 data-t="how"></h2>
  <div id="form"></div>
  <div class="field"><div class="lbl" data-t="note_lbl"></div>
    <textarea id="note" maxlength="200" rows="2" data-tp="note_ph"></textarea>
    <div id="always-me" class="always always-me" hidden></div></div>
  <div id="others" class="others"></div>
</main>

<div id="sendbar" class="sendbar" hidden>
  <div id="sum" class="sum"></div>
  <button id="send" class="btn yellow" type="button" data-t="send"></button>
</div>
<script>/*JS*/</script></body></html>
"""

FAMILY_JS = r"""
const F = {
  st: null, me: null, sel: new Set(), prev: {}, sending: false,
  form: { style: 'chef', spice: 0, size: 'M', when: 'asap', at: '' },
};
try { F.me = JSON.parse(localStorage.getItem('fk-me')); } catch (e) { F.me = null; }

function avail() {
  const s = F.st;
  const items = s.items.filter(itemOk);
  const dishes = s.dishes.filter(d => dishOk(d, s.items));
  return { items, dishes };
}
function pickName(id) {
  const s = F.st;
  const x = s.dishes.find(d => d.id === id) || s.items.find(i => i.id === id);
  return x ? x.name : '';
}
function toggle(id) {
  if (F.sel.has(id)) F.sel.delete(id); else F.sel.add(id);
  render();
}

function renderDishes() {
  const { dishes } = avail();
  const key = JSON.stringify([dishes, [...F.sel], LANG]);
  section($('#dish-wrap'), key, () => {
    if (!dishes.length) return [];
    const byId = id => (F.st.items.find(i => i.id === id) || {}).name;
    return [h('h2', {}, t('pick_dish')), h('div', { class: 'dishes' }, dishes.map(d => {
      const on = F.sel.has(d.id);
      const uses = d.uses.map(byId).filter(Boolean).join(' · ');
      return h('button', { type: 'button', class: 'dish' + (on ? ' on' : ''), 'aria-pressed': String(on), onclick: () => toggle(d.id) },
        h('span', { class: 'n' }, d.name),
        (uses || d.left !== null) ? h('span', { class: 'u' }, [uses, d.left !== null ? t('left', d.left) : ''].filter(Boolean).join('  ·  ')) : null);
    }))];
  });
}

function renderFood() {
  const { items, dishes } = avail();
  const key = JSON.stringify([items, [...F.sel], LANG, dishes.length]);
  section($('#food-wrap'), key, () => {
    const tile = it => {
      const on = F.sel.has(it.id);
      return h('button', { type: 'button', class: 'food' + (on ? ' on' : ''), 'aria-pressed': String(on), onclick: () => toggle(it.id) },
        it.name, it.left !== null ? h('small', {}, t('left', it.left)) : null);
    };
    const at = loc => items.filter(i => i.loc === loc);
    const comp = (loc) => at(loc).length ? h('div', { class: 'comp ' + (loc === 'freezer' ? 'ice' : 'cold') }, h('h3', {}, t(loc)), h('div', { class: 'shelf' }, at(loc).map(tile))) : null;
    const out = [h('h2', {}, dishes.length ? t('build') : t('build_only'))];
    if (!items.length) { out.push(h('p', { class: 'empty' }, t('nothing_yet'))); return out; }
    if (at('freezer').length || at('fridge').length) out.push(h('div', { class: 'fridge' }, comp('freezer'), comp('fridge')));
    if (at('pantry').length) out.push(h('div', { class: 'cupboard' }, h('h3', {}, t('pantry')), h('div', { class: 'shelf' }, at('pantry').map(tile))));
    return out;
  });
}

function timeOptions() {
  const d = new Date(now() * 1000);
  d.setSeconds(0, 0);
  d.setMinutes(Math.ceil((d.getMinutes() + 20) / 15) * 15);
  const out = [];
  for (let i = 0; i < 16; i++) { out.push(clock(d.getTime() / 1000)); d.setMinutes(d.getMinutes() + 15); }
  return out;
}
function renderForm() {
  const f = F.form;
  if (f.when === 'at' && !f.at) f.at = timeOptions()[0];
  const times = f.when === 'at' ? timeOptions() : [];
  if (f.at && f.when === 'at' && !times.includes(f.at)) times.unshift(f.at);
  section($('#form'), JSON.stringify([f, LANG, times]), () => {
    const seg = (key, opts) => h('div', { class: 'seg' }, opts.map(([v, label]) =>
      h('button', { type: 'button', class: 'opt' + (f[key] === v ? ' on' : ''), 'aria-pressed': String(f[key] === v),
        onclick: () => { f[key] = v; renderForm(); } }, label)));
    const field = (lbl, ...kids) => h('div', { class: 'field' }, h('div', { class: 'lbl' }, lbl), kids);
    return [
      field(t('style_lbl'), seg('style', ['chef', 'fried', 'boiled', 'steamed', 'oven', 'grilled', 'raw'].map(s => [s, t('style_' + s)]))),
      field(t('spice_lbl'), seg('spice', [0, 1, 2, 3].map(s => [s, t('spice_' + s)]))),
      field(t('size_lbl'), seg('size', ['S', 'M', 'L'].map(s => [s, t('size_' + s)]))),
      field(t('when_lbl'), seg('when', [['asap', t('when_asap')], ['together', t('when_together')], ['at', t('when_pick')]]),
        f.when === 'at' ? h('select', { 'aria-label': t('when_pick'), onchange: e => { f.at = e.target.value; } },
          times.map(x => { const o = h('option', { value: x }, x); if (x === f.at) o.selected = true; return o; })) : null),
    ];
  });
}

function mine() {
  const me = lc(F.me.name);
  return F.st.orders.filter(o => lc(o.name) === me &&
    (['new', 'cooking', 'ready'].includes(o.status) || now() - o.updated < 3600)).sort((a, b) => b.no - a.no);
}
function renderMine() {
  const list = mine();
  const steps = { new: 1, cooking: 2, ready: 3, served: 4, cancelled: 0 };
  section($('#mine'), JSON.stringify([list, LANG]), () => {
    if (!list.length) return [];
    return [h('h2', {}, t('your_orders')), list.map(o => h('div', { class: 'card ' + o.status },
      h('div', { class: 'hd' }, h('span', {}, t('no', o.no)), h('span', {}, t('st_' + o.status))),
      h('div', { class: 'bd' },
        h('div', { class: 'what' }, orderNames(o).join(', ')),
        h('div', { class: 'prefs' }, [whenText(o), prefsText(o)].join(' · ')),
        o.status === 'cancelled'
          ? h('div', { class: 'prefs' }, o.cancelled_by === 'family' ? t('you_cancelled') : t('cant_make') + (o.reason ? ' “' + o.reason + '”' : ''))
          : h('div', { class: 'steps', 'aria-hidden': 'true' }, [1, 2, 3, 4].map(n => h('i', { class: n <= steps[o.status] ? 'done' : '' }))),
        o.status === 'new' ? h('button', { type: 'button', class: 'link', onclick: () => cancelOrder(o) }, t('cancel')) : null)))];
  });
  const readyNow = list.filter(o => o.status === 'ready');
  $('#ready').hidden = !readyNow.length;
  for (const o of list) {
    if (F.prev[o.id] && F.prev[o.id] !== 'ready' && o.status === 'ready' && navigator.vibrate) navigator.vibrate([300, 150, 300]);
    F.prev[o.id] = o.status;
  }
}
async function cancelOrder(o) {
  if (!confirm(t('confirm_cancel'))) return;
  try { await api('/api/order/' + o.id + '/cancel', { name: F.me.name }); } catch (e) { toast(errText(e)); }
}

function renderOthers() {
  const me = lc(F.me.name);
  const list = F.st.orders.filter(o => lc(o.name) !== me && ['new', 'cooking', 'ready'].includes(o.status));
  const { items, dishes } = avail();
  const okIds = new Set(items.map(i => i.id).concat(dishes.map(d => d.id)));
  section($('#others'), JSON.stringify([list, LANG, [...okIds]]), () => {
    if (!list.length) return [];
    return [h('h2', {}, t('others')), list.map(o => {
      const ids = o.dishes.map(d => d.id).concat(o.items.map(i => i.id)).filter(id => okIds.has(id));
      return h('div', { class: 'row' },
        h('div', { class: 'txt' }, h('div', { class: 'who' }, o.name), h('div', {}, orderNames(o).join(', ')), h('div', { class: 'muted' }, prefsText(o))),
        h('button', { type: 'button', class: 'opt', disabled: ids.length ? null : true, onclick: () => copyOrder(o, ids) }, t('same')));
    })];
  });
}
function copyOrder(o, ids) {
  F.sel = new Set(ids);
  const at = /^\d\d:\d\d$/.test(o.when);
  F.form = { style: o.style, spice: o.spice, size: o.size, when: at ? 'at' : o.when, at: at ? o.when : '' };
  render();
  window.scrollTo({ top: ($('#dish-wrap').offsetTop || 0) - 10, behavior: 'smooth' });
  toast(t('copied'));
}

function renderBar() {
  const names = [...F.sel].map(pickName).filter(Boolean);
  const sum = $('#sum');
  sum.textContent = names.length ? names.join(', ') : t('nothing_picked');
  sum.classList.toggle('none', !names.length);
  $('#send').disabled = !names.length || !F.st.open || F.sending;
}

function render() {
  if (!F.st || !F.me) return;
  const { items, dishes } = avail();
  const okIds = new Set(items.map(i => i.id).concat(dishes.map(d => d.id)));
  for (const id of [...F.sel]) if (!okIds.has(id)) F.sel.delete(id);
  $('#closed').hidden = F.st.open;
  renderMine(); renderDishes(); renderFood(); renderForm(); renderOthers(); renderBar();
  const person = F.st.people.find(p => lc(p.name) === lc(F.me.name));
  const always = person ? person.always : '';
  $('#always-me').hidden = !always;
  $('#always-me').textContent = always ? t('your_always', always) : '';
}

async function send() {
  if (!F.sel.size || F.sending) return;
  F.sending = true; renderBar();
  const f = F.form;
  try {
    await api('/api/order', {
      name: F.me.name, picks: [...F.sel], style: f.style, spice: f.spice, size: f.size,
      when: f.when === 'at' ? f.at : f.when, note: $('#note').value,
    });
    F.sel.clear(); $('#note').value = '';
    toast(t('sent'));
    window.scrollTo({ top: 0, behavior: 'smooth' });
  } catch (e) { toast(errText(e)); }
  F.sending = false;
  render();
}

function showSetup() {
  $('#app').hidden = true; $('#sendbar').hidden = true; $('#me').hidden = true; $('#setup').hidden = false;
  if (F.me) { $('#setup-name').value = F.me.name; }
  const person = F.st && F.me && F.st.people.find(p => lc(p.name) === lc(F.me.name));
  if (person) $('#setup-always').value = person.always;
  renderKnown();
}
function renderKnown() {
  const people = F.st ? F.st.people : [];
  $('#known-wrap').hidden = !people.length;
  section($('#known'), JSON.stringify(people), () => people.map(p => h('button', { type: 'button', class: 'opt', onclick: () => {
    $('#setup-name').value = p.name; $('#setup-always').value = p.always; } }, p.name)));
}
function showApp() {
  $('#setup').hidden = true; $('#app').hidden = false; $('#sendbar').hidden = false;
  const me = $('#me'); me.hidden = false;
  me.replaceChildren(F.me.name + ' · ', h('u', {}, t('change')));
  render();
}
async function saveSetup() {
  const name = $('#setup-name').value.trim().replace(/\s+/g, ' ');
  if (!name) { toast(t('err_name')); $('#setup-name').focus(); return; }
  try {
    await api('/api/person', { name, always: $('#setup-always').value });
    F.me = { name };
    localStorage.setItem('fk-me', JSON.stringify(F.me));
    showApp();
  } catch (e) { toast(errText(e)); }
}

function relabel() { resetMemo(); applyStatic(); if (!$('#app').hidden) showApp(); else renderKnown(); }
$('#lang').onclick = () => { setLang(LANG === 'de' ? 'en' : 'de'); relabel(); };
$('#me').onclick = showSetup;
$('#setup-go').onclick = saveSetup;
$('#send').onclick = send;
applyStatic();
if (F.me) showApp(); else showSetup();
setInterval(() => { if (F.st && F.me && !$('#app').hidden) render(); }, 30000);
poll(st => { F.st = st; if (!$('#app').hidden) render(); else renderKnown(); });
"""

KITCHEN_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1b1c1e"><meta name="apple-mobile-web-app-capable" content="yes">
<title>Kitchen</title>
<link rel="stylesheet" href="/fonts.css"><style>/*CSS*/</style></head>
<body class="kitchen">
<div id="offline" class="offline" hidden data-t="offline"></div>
<header id="kbar" class="kbar">
  <button class="tab" type="button" data-tab="orders" data-t="tab_orders"></button>
  <button class="tab" type="button" data-tab="food" data-t="tab_food"></button>
  <button class="tab" type="button" data-tab="menu" data-t="tab_menu"></button>
  <button class="tab" type="button" data-tab="family" data-t="tab_family"></button>
  <div class="right">
    <button id="bell" class="pill" type="button"></button>
    <button id="open" class="pill white" type="button"></button>
    <button id="lang" class="pill small" type="button"></button>
  </div>
</header>

<section id="tab-orders" hidden>
  <div id="totals" class="totals"></div>
  <div id="board" class="board"></div>
  <div id="done"></div>
</section>

<section id="tab-food" class="panel" hidden>
  <div class="kcard">
    <h2 data-t="tab_food"></h2>
    <p data-t="food_sub"></p>
    <form id="add-food" class="addrow">
      <input id="food-name" type="text" maxlength="30" data-tp="add_food_ph">
      <select id="food-loc"></select>
      <button class="btn yellow" type="submit" data-t="add"></button>
    </form>
  </div>
  <div id="food-list"></div>
</section>

<section id="tab-menu" class="panel" hidden>
  <div class="kcard">
    <h2 data-t="menu_title"></h2>
    <p data-t="menu_sub"></p>
    <form id="add-dish" class="addrow">
      <input id="dish-name" type="text" maxlength="40" data-tp="dish_ph">
      <button class="btn yellow" type="submit" data-t="add_dish"></button>
    </form>
    <div class="quick"><div class="lbl" data-t="uses_lbl"></div><div id="dish-uses" class="chips"></div></div>
  </div>
  <div id="dish-list"></div>
</section>

<section id="tab-family" class="panel" hidden>
  <div class="kcard"><div id="qr-block"></div></div>
  <div class="kcard"><h2 data-t="people_title"></h2><p data-t="people_sub"></p><div id="people"></div></div>
</section>

<div id="print-area"></div>
<script>/*JS*/</script></body></html>
"""

KITCHEN_JS = r"""
const K = { st: null, tab: localStorage.getItem('fk-tab') || 'orders', bell: false, ac: null, wake: null, seen: null, newUses: new Set() };
const LOCS = ['freezer', 'fridge', 'pantry'];
const SUGGEST = {
  freezer: [['Dumplings', 'Dumplings'], ['Prawns', 'Garnelen'], ['Salmon', 'Lachs'], ['Chicken', 'Hähnchen'], ['Fish fingers', 'Fischstäbchen'], ['Peas', 'Erbsen'], ['Spinach', 'Spinat'], ['Fries', 'Pommes']],
  fridge: [['Eggs', 'Eier'], ['Broccoli', 'Brokkoli'], ['Kimchi', 'Kimchi'], ['Tofu', 'Tofu'], ['Mushrooms', 'Pilze'], ['Cheese', 'Käse'], ['Peppers', 'Paprika'], ['Sausages', 'Würstchen']],
  pantry: [['Rice', 'Reis'], ['Noodles', 'Nudeln'], ['Ramen', 'Ramen'], ['Potatoes', 'Kartoffeln'], ['Bread', 'Brot'], ['Lentils', 'Linsen']],
};

async function call(path, body) { try { return await api(path, body); } catch (e) { toast(errText(e)); return null; } }

// ---------- header ----------
function showTab(tab) {
  K.tab = tab; localStorage.setItem('fk-tab', tab);
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('on', b.dataset.tab === tab));
  ['orders', 'food', 'menu', 'family'].forEach(x => { $('#tab-' + x).hidden = x !== tab; });
  render();
}
function renderHeader() {
  const bell = $('#bell');
  bell.textContent = K.bell ? t('bell_on') : t('bell_off');
  bell.className = 'pill' + (K.bell ? ' yellow' : '');
  const open = $('#open');
  const isOpen = !K.st || K.st.open;
  open.textContent = isOpen ? t('is_open') : t('is_closed');
  open.className = 'pill ' + (isOpen ? 'white' : 'red');
}
function beep() {
  const a = K.ac; if (!a) return;
  const t0 = a.currentTime;
  [[880, 0], [1175, 0.2], [1568, 0.4]].forEach(([f, dt]) => {
    const o = a.createOscillator(), g = a.createGain();
    o.type = 'sine'; o.frequency.value = f;
    g.gain.setValueAtTime(0.0001, t0 + dt);
    g.gain.exponentialRampToValueAtTime(0.5, t0 + dt + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dt + 0.35);
    o.connect(g); g.connect(a.destination);
    o.start(t0 + dt); o.stop(t0 + dt + 0.4);
  });
}
async function keepAwake() {
  try { if (K.bell && navigator.wakeLock && document.visibilityState === 'visible') K.wake = await navigator.wakeLock.request('screen'); } catch (e) { K.wake = null; }
}
async function toggleBell() {
  if (!K.bell) {
    try { K.ac = K.ac || new (window.AudioContext || window.webkitAudioContext)(); await K.ac.resume(); } catch (e) { K.ac = null; }
    K.bell = true; beep(); keepAwake();
  } else {
    K.bell = false;
    if (K.wake) { K.wake.release().catch(() => {}); K.wake = null; }
  }
  renderHeader();
}
document.addEventListener('visibilitychange', keepAwake);
function announce(fresh) {
  if (K.bell) beep();
  const bar = $('#kbar'); bar.classList.remove('flash'); void bar.offsetWidth; bar.classList.add('flash');
  document.title = '(' + fresh + ') ' + t('new_order');
  setTimeout(() => { document.title = 'Kitchen'; }, 8000);
}

// ---------- orders ----------
function due(o) {
  if (!/^\d\d:\d\d$/.test(o.when)) return null;
  const d = new Date(o.created * 1000);
  const [hh, mm] = o.when.split(':').map(Number);
  d.setHours(hh, mm, 0, 0);
  let s = d.getTime() / 1000;
  if (s < o.created - 6 * 3600) s += 86400;
  return s;
}
function setStatus(o, status, extra) { return call('/api/order/' + o.id + '/status', Object.assign({ status }, extra || {})); }
function cantMake(o) {
  const why = prompt(t('cant_reason'), '');
  if (why === null) return;
  setStatus(o, 'cancelled', { reason: why });
}
function ticket(o, forPrint) {
  const d = due(o);
  const late = d && now() > d && o.status !== 'ready';
  const next = { new: ['cooking', 'start'], cooking: ['ready', 'ready'], ready: ['served', 'served'] }[o.status];
  const back = { cooking: 'new', ready: 'cooking' }[o.status];
  const tag = frozen => frozen ? h('span', { class: 'tag' }, t('frozen')) : null;
  return h('div', { class: 'ticket ' + o.status },
    h('div', { class: 'hd' }, h('span', { class: 'who' }, o.name), h('span', { class: 'age' }, forPrint ? clock(o.created) : ago(o.created))),
    h('div', { class: 'sub' }, t('no', o.no) + ' · ', h('span', { class: late ? 'late' : '' }, whenText(o) + (late ? ' (' + t('late') + ')' : ''))),
    h('div', { class: 'bd' },
      o.always ? h('div', { class: 'always' }, t('always_t', o.always)) : null,
      o.dishes.map(x => [
        h('div', { class: 'line' }, h('span', { class: 'it' }, x.name), tag(x.frozen)),
        x.uses.length ? h('div', { class: 'uses' }, t('uses', x.uses.join(', '))) : null]),
      o.items.map(x => h('div', { class: 'line' }, h('span', { class: 'it' }, x.name), tag(x.frozen))),
      h('div', { class: 'prefs' }, prefsText(o)),
      o.note ? h('div', { class: 'note' }, '“' + o.note + '”') : null,
      next ? h('button', { type: 'button', class: 'btn', onclick: () => setStatus(o, next[0]) }, t(next[1])) : null,
      h('div', { class: 'links' },
        back ? h('button', { type: 'button', class: 'link', onclick: () => setStatus(o, back) }, t('step_back')) : null,
        o.status !== 'ready' ? h('button', { type: 'button', class: 'link', onclick: () => cantMake(o) }, t('cant')) : null,
        h('button', { type: 'button', class: 'link', onclick: () => printTicket(o) }, t('print')))));
}
function printEl(el) {
  $('#print-area').replaceChildren(el);
  document.body.classList.add('printing');
  const done = () => { document.body.classList.remove('printing'); window.removeEventListener('afterprint', done); };
  window.addEventListener('afterprint', done);
  setTimeout(() => window.print(), 50);
}
function printTicket(o) { printEl(ticket(o, true)); }

function renderOrders() {
  const s = K.st;
  const active = s.orders.filter(o => ['new', 'cooking', 'ready'].includes(o.status)).sort((a, b) => a.no - b.no);
  const finished = s.orders.filter(o => o.status === 'served' || o.status === 'cancelled').sort((a, b) => b.updated - a.updated);
  const bucket = Math.floor(now() / 30);
  section($('#totals'), JSON.stringify([active, LANG]), () => {
    const cook = active.filter(o => o.status !== 'ready');
    const tot = new Map();
    for (const o of cook) for (const name of orderNames(o)) {
      const e = tot.get(name) || { n: 0, S: 0, L: 0 };
      e.n++; if (o.size !== 'M') e[o.size]++;
      tot.set(name, e);
    }
    if (!tot.size) return h('span', { class: 'lbl' }, t('nothing_to_cook'));
    return [h('span', { class: 'lbl' }, t('still')), [...tot].map(([name, e]) => {
      const extra = [e.L ? t('n_big', e.L) : '', e.S ? t('n_small', e.S) : ''].filter(Boolean).join(', ');
      return h('span', {}, h('b', {}, e.n + ' × ' + name), extra ? h('span', { class: 'x' }, '(' + extra + ')') : null);
    })];
  });
  section($('#board'), JSON.stringify([active, LANG, bucket]), () =>
    active.length ? active.map(o => ticket(o, false)) : h('div', { class: 'nothing' }, t('no_orders')));
  section($('#done'), JSON.stringify([finished, LANG]), () => {
    if (!finished.length) return [];
    return h('details', { class: 'done' }, h('summary', {}, t('done_title', finished.length)),
      finished.map(o => h('div', { class: 'row' },
        h('b', {}, t('no', o.no) + ' ' + o.name), h('span', {}, orderNames(o).join(', ')),
        h('span', { class: 'st' }, t('st_' + o.status) + (o.cancelled_by === 'family' ? ' (' + t('by_family') + ')' : (o.reason ? ' “' + o.reason + '”' : '')) + ' · ' + clock(o.updated)))),
      h('button', { type: 'button', class: 'link', onclick: () => call('/api/clear-done') }, t('clear')));
  });
}

// ---------- food ----------
function stepper(thing, path) {
  if (thing.left === null) return h('button', { type: 'button', class: 'link', onclick: () => call(path, { left: 2 }) }, t('limit'));
  return h('span', { class: 'stepper' },
    h('button', { type: 'button', 'aria-label': '-1', onclick: () => call(path, { left: Math.max(0, thing.left - 1) }) }, '−'),
    h('b', { class: thing.left === 0 ? 'zero' : '' }, t('n_left', thing.left)),
    h('button', { type: 'button', 'aria-label': '+1', onclick: () => call(path, { left: Math.min(99, thing.left + 1) }) }, '+'),
    h('button', { type: 'button', class: 'link', style: 'width:auto;border:0;font-size:16px;font-weight:400', onclick: () => call(path, { left: null }) }, t('no_limit')));
}
function onOff(thing, path) {
  return h('button', { type: 'button', class: 'toggle' + (thing.on ? '' : ' off'), 'aria-pressed': String(!!thing.on),
    onclick: () => call(path, { on: !thing.on }) }, thing.on ? t('on_offer') : t('hidden'));
}
function del(thing, path) {
  return h('button', { type: 'button', class: 'link', onclick: () => { if (confirm(t('confirm_delete', thing.name))) call(path + '/delete'); } }, t('delete'));
}
function renderFoodTab() {
  const items = K.st.items;
  section($('#food-list'), JSON.stringify([items, LANG]), () => LOCS.map(loc => {
    const here = items.filter(i => i.loc === loc);
    const names = new Set(items.map(i => lc(i.name)));
    const sugg = SUGGEST[loc].filter(p => !names.has(lc(p[0])) && !names.has(lc(p[1])));
    return h('div', { class: 'kcard' }, h('h2', {}, t(loc)),
      here.map(it => h('div', { class: 'frow' + (itemOk(it) ? '' : ' off') },
        h('span', { class: 'nm' }, it.name), onOff(it, '/api/items/' + it.id), stepper(it, '/api/items/' + it.id), del(it, '/api/items/' + it.id))),
      sugg.length ? h('div', { class: 'quick' }, h('div', { class: 'lbl' }, t('quick')), h('div', { class: 'chips' },
        sugg.map(p => { const name = LANG === 'de' ? p[1] : p[0];
          return h('button', { type: 'button', class: 'chip', onclick: () => call('/api/items', { name, loc }) }, '+ ' + name); }))) : null);
  }));
}

// ---------- menu ----------
function renderMenuTab() {
  const { items, dishes } = K.st;
  for (const id of [...K.newUses]) if (!items.some(i => i.id === id)) K.newUses.delete(id);
  section($('#dish-uses'), JSON.stringify([items, [...K.newUses], LANG]), () => items.length
    ? items.map(it => h('button', { type: 'button', class: 'chip' + (K.newUses.has(it.id) ? ' on' : ''),
        onclick: () => { if (K.newUses.has(it.id)) K.newUses.delete(it.id); else K.newUses.add(it.id); renderMenuTab(); } }, it.name))
    : h('span', { class: 'muted' }, t('needs_food')));
  section($('#dish-list'), JSON.stringify([items, dishes, LANG]), () => {
    if (!dishes.length) return h('div', { class: 'kcard' }, h('p', {}, t('no_dishes')));
    return h('div', { class: 'kcard' }, dishes.map(d => {
      const path = '/api/dishes/' + d.id;
      const missing = d.uses.map(id => items.find(i => i.id === id)).filter(it => it && !itemOk(it)).map(it => it.name);
      return h('div', { class: 'frow' + (dishOk(d, items) ? '' : ' off') },
        h('span', { class: 'nm' }, d.name), onOff(d, path), stepper(d, path), del(d, path),
        missing.length && d.on ? h('div', { class: 'warn' }, t('missing', missing.join(', '))) : null,
        h('div', { class: 'chips' }, items.map(it => {
          const on = d.uses.includes(it.id);
          return h('button', { type: 'button', class: 'chip' + (on ? ' on' : ''),
            onclick: () => call(path, { uses: on ? d.uses.filter(x => x !== it.id) : d.uses.concat(it.id) }) }, it.name);
        })));
    }));
  });
}

// ---------- family ----------
function qrNode(url) {
  const box = h('div', { class: 'qr' });
  try { box.innerHTML = QR.svg(url); } catch (e) { box.textContent = url; }
  return box;
}
function renderFamilyTab() {
  const s = K.st;
  section($('#qr-block'), JSON.stringify([s.family_url, s.kitchen_url, s.on_wifi, LANG]), () =>
    h('div', { class: 'qr-wrap' }, qrNode(s.family_url),
      h('div', { class: 'qr-text' },
        h('h3', {}, t('phones_title')), h('p', {}, t('phones_sub')), h('div', { class: 'url' }, s.family_url),
        h('button', { type: 'button', class: 'link', onclick: () => printEl(h('div', { class: 'qr-print' }, h('h1', {}, t('qr_caption')), qrNode(s.family_url), h('p', {}, s.family_url))) }, t('print_qr')),
        h('h3', {}, t('ipad_title')), h('div', { class: 'url' }, s.kitchen_url), h('p', {}, t('ipad_sub')),
        s.on_wifi ? null : h('div', { class: 'alert' }, t('no_wifi')))));
  section($('#people'), JSON.stringify([s.people, LANG]), () => s.people.length ? s.people.map(p => h('div', { class: 'prow' },
    h('span', { class: 'nm' }, p.name),
    h('span', { class: 'al' }, p.always ? h('span', { class: 'always' }, t('always_t', p.always)) : h('span', { class: 'muted' }, '—')),
    h('button', { type: 'button', class: 'link', onclick: () => {
      const v = prompt(t('always_prompt', p.name), p.always);
      if (v !== null) call('/api/person', { name: p.name, always: v });
    } }, t('edit')),
    h('button', { type: 'button', class: 'link', onclick: () => { if (confirm(t('confirm_delete', p.name))) call('/api/person/delete', { name: p.name }); } }, t('remove'))))
    : h('p', {}, t('no_people')));
}

function render() {
  if (!K.st) return;
  renderHeader();
  if (K.tab === 'orders') renderOrders();
  else if (K.tab === 'food') renderFoodTab();
  else if (K.tab === 'menu') renderMenuTab();
  else renderFamilyTab();
}
function onState(st) {
  const ids = st.orders.map(o => o.id);
  if (K.seen) {
    const fresh = st.orders.filter(o => !K.seen.has(o.id) && o.status === 'new');
    if (fresh.length) announce(fresh.length);
  }
  K.seen = new Set(ids);
  K.st = st;
  render();
}
function buildLocSelect() {
  const sel = $('#food-loc'), v = sel.value || 'fridge';
  sel.replaceChildren(...LOCS.map(l => h('option', { value: l }, t(l))));
  sel.value = v;
}

document.querySelectorAll('.tab').forEach(b => { b.onclick = () => showTab(b.dataset.tab); });
$('#bell').onclick = toggleBell;
$('#open').onclick = () => K.st && call('/api/open', { open: !K.st.open });
$('#lang').onclick = () => { setLang(LANG === 'de' ? 'en' : 'de'); resetMemo(); applyStatic(); buildLocSelect(); render(); };
$('#add-food').onsubmit = async e => {
  e.preventDefault();
  const name = $('#food-name').value.trim();
  if (!name) return;
  if (await call('/api/items', { name, loc: $('#food-loc').value })) { $('#food-name').value = ''; $('#food-name').focus(); }
};
$('#add-dish').onsubmit = async e => {
  e.preventDefault();
  const name = $('#dish-name').value.trim();
  if (!name) return;
  if (await call('/api/dishes', { name, uses: [...K.newUses] })) { $('#dish-name').value = ''; K.newUses.clear(); resetMemo(); render(); }
};
applyStatic(); buildLocSelect(); renderHeader(); showTab(K.tab);
setInterval(() => { if (K.tab === 'orders') render(); }, 20000);
poll(onState);
"""

# Barlow / Barlow Condensed (SIL Open Font License 1.1), latin subset, base64 woff2.
FONT_FILES = [
    ("Barlow", 400, [
        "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",
    ]),
    ("Barlow", 500, [
        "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",
        "+K3oxBlqala5No3PrUxSqLKn3vxbJ/LUL7lXe3/5/8TyPUzfnuJ9e5b+4t9z3XcZ7gQg2Quo7BTw/2N4zgMK560HVPIlBqE7",
        "2lHdsZLQbRY0d4Dyd0jOADp5WgkCmqd5EhARGPghRc0lyeFFqheAO6sEAX779oNYOVD5y2f1zrfY+LmvPf8/074BtL7SK/6N",
        "EwcyDmgFpBlnZntBS1Bz3TNLhLWXzoBalwAKZd/GXC5RHThjLXuQ2Ok6d/MTziz2y5n8DOiClqiBs4Qud/ozQusSODxYksAQ",
        "4uY6sQlcwClMOJzo/YyX0z3pjKj1FNY0A94LX3eAf8KZcFTtMTmtdXlfweBCmB9rPTsv8qV+sv30l9svOKP2gk6BatayX15n",
        "T08UDYvjJl2pTuwIbfm8LCB121esYc+JXO5+Q/r0EpPtmORSvGYdTmkpOGRFxd9hKVCy0uAwy9x4z5MUH6M409bDistSLE93",
        "Ae8ppxzeU04NbN3MKZUMpL+0VikqYlb/8h3uewZz9IjyYxdUJX2TXu6yHdXiR2I9lN507fnISnheS9YLrtTdmT47gsDHqkCQ",
        "zX3ZMQAlzw+P76zZxP8PUQKk96Uvz/vWlAkllcGWlIqQg7uBvYqnBWdhS7YfBohVv2b+LavSeN/65zTiO4AP7/17DnQxu4f+",
        "rV7FrevmBFSGAwjg+6ixvR0YvT5Ms27UaZ+m54cHKO2QmfVsxl2/yBrZKza5sk3YrgrUsbY+LGgPAgqVpx9wPhlInBt7nWBm",
        "4Be4FtfsXi87Ctz2szJoJcKzOj7atWnf7DDFbIQbE0KhapzTi7063AXwqoNKRDIKEMrHtaVJ+BcLDLR6jEtlKeUC2FRWfbKW",
        "RbtMPk8NcpXNgFm57sAZhTwQ82ee/BEwAEb4Iapo4D9mdC4TByajX4bFJEPa08gwufA4fMZtbChv9ymn4W8AZ6nsmtNT0X6Q",
        "vvvS+kWTrkiqNntU5nplrSbm5IucD4hthJNA2x975tcnoXbp07M1iXoc2kWDnJnJFgXMyG/qpqzFAfVigHyJ9AaLUYm5yKmx",
        "Yg7qfjxR5ZJuQnJhnNyyqpOSWloWnDJEhU16Fimc05nTuHfNP5mSTy6xF/T5E/gjgak6PRlVHAXvy9dEnlsE5QldJs+A32Lp",
        "W8XeVqlmTVf8G21IpAAueW6dsZbgw5fyNsygx5quiikTPHIrv/WItfDE4IqtrIm6Z0q8BNsr2Da248BwEqZLnoZiM9mncUe2",
        "M4QjM/o//tbaQdSeKeRh92Ofy56A7/hFjoF+6ykWweksxYmwdxh7b0poZognxmMStt2koGAD70OgfAnIe4DV7sHxxh2KHxN+",
        "Xi0wjZ2S7i0gmsmsE9tOOSVVU+ym/B8GRB39KFahlZa/VQABVbQjYBXoADjpkNzDpNq0h4u1dI+g1LkOzaZAhaBK69hgoPbw",
        "o/qZKX4OaTGoi3u4TuWG3FPcJzT44TooFPEJc2kyqEefqXIVaNOqy4gpKrQZtOhqn14cKnJaSsbzvi3KRLhUb6YTFbEdYI9x",
        "A07/HOtu437TA2ZHT87NoaakYsBR1qi2jdjaYnJ9Jots4TqnkcLOHtoh3iKOSDi0iTt0Gd2IZrItKjtFkMn6a2n7ZsezJHDN",
        "hPItat896gCRAI4gcMJnmm3XYoclsgm1EnlArM1xn/uChJRMji995WvfyP1Ok7Y9XuukUzqc8YqddtGYV9XS0TMwOutbnc4x",
        "MbOw+kEeD9xkvelGa3j59PH7Xr7+nn+9AQFBIWHnDRs1NQKMKAiCQkVRQLES00RMN9MsM6z1P+8p9fB7QX6L51SqMtscY55R",
        "rUatOj/6WL1DDkfFaBiJ0TEEVlktAUvid9RMfTfK/2tFYdFYDBaLxWHxMWKWEKvEkkouJXappZVeRpllxYkbL36CshMmSpwk",
        "aTITfvW7P9QVJ0Omd0Hr8axz1LNiUDHZRYnWYBIbh/hyvG83l2M+scde+3zgHVsdcBAFitzk5tuPFgoLvJlSrP/72V0cXFle",
        "s0ETZyokPrpFFnrB8140L3Uajb5Lmy59hoyZMmfJWl627F5yzQWLuV1y1cVb4ZvnhMP0Lr1PfS09ZZEQbSSvSznNu0xPSt8w",
        "GYgPyj91dTSh9vj2xq4L9MwmO+Inr9O73qFof2HEcW/t1L68tnU2XKBo8qd2BqRoP8wTyzxz1LRlKHMafmgpJ/wEUn68pTez",
        "V9Nd8W8prcgaZ0ECNKpRa3qNI9Tg8BpADWhUi2NeA6Lm3wIawFkAQAA1gCMAAMABAAEcAwAiujpcmNp5dV3zqXMP8930/1Cq",
        "aVyKh1FcnSmZ36WNX9qlnsZtm46O+0GwhvrTUEW6Fi7cbc11xTzsPXdX/LOyA9XeKc30puQtOA/1dmq/45w+nNnTejKyBTvz",
        "+7p/kirXDKNb84d/gCq/BA==",
    ]),
    ("Barlow", 600, [
        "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",
        "DZpc3mZb+796VZo2vyYpyzhcnpqbypZ82pIlVqmsQdaOqRgfezJKVatKN0mTw45lmBY/UkrP91izloM+/61sFuknCJMjXJiD",
        "jX/fyiNJbjqktHrwB2rIXLSqXmvLbkpdsiozrVNvs2qmZH2iybJsqpAZMkplm/gm3Rb5FI26yJP4ZySf6NOnHfw9kb35zKH4",
        "2EP7BxaoFf/Ob8jYTigVsdsz9B+DW6xhN6ilcnRYW0+HBTs9RmNfU5bT22Jrr5+tEF/qsZqX3xMnJxxLNy0Gm4ges5rf093Y",
        "2Jfoy/rKhhWQXaFK+flZKSD2MEGgCjyiUVJpBcSSY1Zwepac0NalxSPGfZZT0frgaYrk0VZl40hDXo0801pNLq/YtLFnGsDA",
        "7ymqCetobeRt90zeFTc1RtfqSIFt7rcy9fNNjcxTPEgSJpsLa7McCi0Tix65tjpEXAIehRJDpSEh9s4fTtaxtoW2hUoDE8FT",
        "VCVfyuny+HzTQ1cKUeLeYAKhaG1fQnxLjVokmDTrj5wj4nr2YCqI2hwj7Jt6Zoz6wUktLr+3w9nxo256PtPya5PMpphM/oGs",
        "61gwt/myay0T2paN4vOn+WeHCkSC+R+IeHPmiditCh0Ay3WsR9mIAH0Grm4wG9qP3NVDp6TxfURvXLW6Yel18436KmfqhBaZ",
        "t2gtuWcqZekZ5dL9ZrN+MzE4naE2t/x+HI+ya1Ns7L7Bf7kxB8/c4MadP3d8vkq0eft7Ae/2oUMiRdyhdMPH4FcT8+bweKpF",
        "INR9XnntNdbxx42Zxye2unzedmdHY79IPH0+LubF7/A3JAhq/dveC0QR80Ed2eMyrTd5nWaz12VUAl3mWAs/bnucIC4uIq7O",
        "jAP+9WSDgqE9qbk41KA0Go9Y4gOSIEyiFjnc6dmTEqLoHE4ImeCuhx3uTTcY3VZ1zPSFG7MdjAhshVe+KN6DxC+kois/v5In",
        "W5N+bGDT6Vo6LcRr3h3Bu78+LmHPBT5tbzhOsq3i49BWUcTAsPkCkvdxVhC1KC9XM5LcD7K+yrprigmRiofX48cTdQlJktYn",
        "ekJHdojr7iARaA2ELk7hOkuZQLBBILz4y+ukZKv8aqITpdF1BEdm2R3Be7iUHTPlAS98oFVPpMMg/CUEaSk9R9ZBWEUKHBOK",
        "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",
    ]),
    ("Barlow Condensed", 600, [
        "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",
        "Sm1un8bF1Rd4+obuHs/03batZf70LYaojdOcjfVznk8yknY14G/X8/Qb1/4b+WB6fVW0Deunmb6tSHdWhtCwd+n0fhncdm8o",
        "VBUjBHSTSiyh7TnW9QxUleL+Nykb4RW45gsT1tPovlOOywqoWbkgYcrtrzS4l4ZL/o2ZHiS7u+UVjAexM2XJ5NJ2ruDItAma",
        "iNzrnWg2mdbESQDv552JTl8acZ3KHT849XO3w0w+qE4t9pBfyK2iklpKtzphCGUVUJ4nbr+L/NTciFeRDoqDAo7M7XRo5ypm",
        "xsC+gLcv0s9L1FJ1OJBq7nekpcKEZvoh859NreOo2mhjKGuludd8P9BwQTnXrH6SKf9lKZGhh9q391yDfg1dd7KNsAH+d60z",
        "0qaku10iQZl0J2fRiY6rCQXCaIqu4bvpu5gDXbeye0LGAUbYgRGV3iCRdX69r0mozmYjuXS6tMzqtJpiQ9tA26vr27TfMeaX",
        "mdgah5JdzhDMxX/AvoggUZKKhFTLEWQmfQWWnokOr9ny9VmZzRhhCGQBsdeS3tj2pN96vkCzfFB9VhRcjlQxcthHqyREF67p",
        "c9006JTJR0DHe4KZvBq37Tubh+tikmPTWVuzDodZS6/zP6bueYzfC+Ur3SQ5ZPvKZh+AQDzIWaeWbZisWluE2xGHdcc4T+eD",
        "UmsxZNUu5g2pyzgrwByPMJWYjqForSz4nWsU619YxpG2UsRQxtR3CAvNhLXheF2xhEmuTXUWt3rdGiyK/TYMYFvAoy7fzMt3",
        "e4eKxCmMOW3s6mSDLSRm5FBt9CGyEErEJKNsw5vJK5MjYtPoh3Y/k29Fg2eiH9J3RePOpqBdvjrLG5F2L0FOVeQm/XAhZ7Ob",
        "brUZWt1deQ+CPPAlx5WoA6fh5DvM8krYKld/keRD7n9aYdXaVCXEdu06dUboRpWHEcdqkHbBH0SCoKtuGUzsua4LdL7Ml71Q",
        "aBH5UVaZpNk/VQrjusY0DTurT7GnLKUirAxOBGcleEIH6Z/MbzSfvpcouZWIv0QQoLiF9JeOyMUaudh6WJYFUkKpDThoUFMo",
        "lEDkeAd1f8Uw0AhGYqqqlVcgzR1jjEXPJfMYUBNoAMyYlOmbuNSzbkTloqC+kQlMwFeXIydVMUBZjsIoiOJJETf1WXD28ZfW",
        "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",
        "LrK2cu4hrVAAAAAA",
    ]),
    ("Barlow Condensed", 700, [
        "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",
    ]),
]


def build_page(html, css, js):
    return html.replace("/*CSS*/", COMMON_CSS + css).replace("/*JS*/", js).encode("utf-8")


FAMILY_PAGE = build_page(FAMILY_HTML, FAMILY_CSS, COMMON_JS + FAMILY_JS)
KITCHEN_PAGE = build_page(KITCHEN_HTML, KITCHEN_CSS, COMMON_JS + QR_JS + KITCHEN_JS)
FONTS_CSS = "".join(
    "@font-face{font-family:'%s';font-style:normal;font-weight:%d;font-display:swap;"
    "src:url(data:font/woff2;base64,%s) format('woff2')}\n" % (family, weight, "".join(data))
    for family, weight, data in FONT_FILES
).encode("utf-8")


# --------------------------------------------------------------------------
# Start
# --------------------------------------------------------------------------

def main():
    global PORT
    args = sys.argv[1:]
    if "--port" in args:
        try:
            PORT = int(args[args.index("--port") + 1])
        except (IndexError, ValueError):
            print("Usage: python3 kitchen.py [--port 8080]")
            sys.exit(2)

    kitchen = Kitchen(DATA_FILE)
    Handler.kitchen = kitchen
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 48, 98):
            print("Port %d is already in use. Is Family Kitchen already running in another Terminal window?" % PORT)
            print("Close that one, or start this one on another port:  python3 kitchen.py --port %d" % (PORT + 1))
            sys.exit(1)
        raise
    server.daemon_threads = True

    ip = kitchen.lan_ip()
    print()
    print("  Family Kitchen is running.")
    print()
    print("  Kitchen on this Mac:   http://localhost:%d/kitchen" % PORT)
    if ip != "127.0.0.1":
        print("  Kitchen on the iPad:   http://%s:%d/kitchen" % (ip, PORT))
        print("  Family phones:         http://%s:%d/   (or scan the QR code under 'Family and phones')" % (ip, PORT))
    else:
        print("  This computer does not seem to be on Wi-Fi, so phones can't reach it yet.")
    print()
    print("  Keep this window open while you cook. Press Ctrl+C to stop.")
    print()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Kitchen closed. Your food list and family are saved in %s" % DATA_FILE)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
