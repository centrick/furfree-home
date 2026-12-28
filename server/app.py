#!/usr/bin/env python3
"""Furfree Home shop server.

Serves the static site, plus:
  * /api/checkout       cart -> Stripe Checkout page (prices come from catalog.json)
  * /api/chat/...       website chat, stored on this server
  * /admin              admin page: orders (read from Stripe), sales, chats
  * Telegram alerts     new chat messages and new paid orders

Standard library only, Python 3.8+. Settings come from environment variables
(see server/README.md and server/furfree.env.example).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SITE_DIR = os.path.realpath(os.path.dirname(HERE))


def env(name, default=""):
    return os.environ.get(name, default).strip()


STRIPE_KEY = env("STRIPE_SECRET_KEY")
STRIPE_API = env("STRIPE_API_BASE", "https://api.stripe.com").rstrip("/")
ADMIN_PASSWORD = env("ADMIN_PASSWORD")
SITE_URL = env("SITE_URL", "https://furfree.cygenixstack.com").rstrip("/")
DATA_DIR = os.path.expanduser(env("DATA_DIR", "~/furfree-data"))
HOST = env("HOST", "127.0.0.1")
PORT = int(env("PORT", "8787"))
COOKIE_SECURE = env("COOKIE_INSECURE") != "1"
TG_TOKEN = env("TELEGRAM_BOT_TOKEN")
TG_CHAT = env("TELEGRAM_CHAT_ID")
TG_API = env("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
ORDER_POLL_SECONDS = int(env("ORDER_POLL_SECONDS", "120"))
ALLOWED_COUNTRIES = ["US", "GB"]
ORDER_STATUSES = ["new", "ordered", "shipped", "delivered", "refunded"]

with open(os.path.join(HERE, "catalog.json"), encoding="utf-8") as f:
    CATALOG = json.load(f)


def log(msg):
    sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


# ---------------------------------------------------------------- database
DB = None
DB_LOCK = threading.Lock()


def init_db():
    global DB
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass
    DB = sqlite3.connect(os.path.join(DATA_DIR, "furfree.db"), check_same_thread=False)
    DB.row_factory = sqlite3.Row
    with DB_LOCK:
        DB.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversations(
              id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, name TEXT, email TEXT,
              page TEXT, created INTEGER, updated INTEGER, unread INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS messages(
              id INTEGER PRIMARY KEY, conv_id INTEGER NOT NULL, sender TEXT NOT NULL,
              text TEXT NOT NULL, created INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS messages_conv ON messages(conv_id, id);
            CREATE TABLE IF NOT EXISTS admin_sessions(token_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS fulfilment(
              session_id TEXT PRIMARY KEY, status TEXT, cj_order TEXT, tracking TEXT, note TEXT, updated INTEGER);
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
            """
        )
        DB.commit()


def query(sql, args=()):
    with DB_LOCK:
        rows = DB.execute(sql, args).fetchall()
        DB.commit()
        return rows


def execute(sql, args=()):
    with DB_LOCK:
        cur = DB.execute(sql, args)
        DB.commit()
        return cur.lastrowid


def kv_get(k, default=None):
    rows = query("SELECT v FROM kv WHERE k=?", (k,))
    return rows[0]["v"] if rows else default


def kv_set(k, v):
    execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- rate limits
_hits = {}
_hits_lock = threading.Lock()


def limited(key, limit, window):
    now = time.time()
    with _hits_lock:
        arr = [t for t in _hits.get(key, []) if now - t < window]
        blocked = len(arr) >= limit
        if not blocked:
            arr.append(now)
        _hits[key] = arr
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]:
                del _hits[k]
        return blocked


# ---------------------------------------------------------------- telegram
def notify(text):
    if not (TG_TOKEN and TG_CHAT):
        return

    def go():
        try:
            data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text[:3500]}).encode()
            req = urllib.request.Request(TG_API + "/bot" + TG_TOKEN + "/sendMessage", data=data)
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:  # never let a failed alert break the request
            log("telegram failed: %s" % type(e).__name__)

    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- stripe
class StripeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def stripe(method, path, params=()):
    body = urllib.parse.urlencode(list(params))
    url = STRIPE_API + path
    data = None
    if method == "GET" and body:
        url += "?" + body
    elif method == "POST":
        data = body.encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + STRIPE_KEY,
        "Content-Type": "application/x-www-form-urlencoded",
    })
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        raise StripeError(e.code, msg or "Stripe error %d" % e.code)
    except urllib.error.URLError as e:
        raise StripeError(502, "Cannot reach Stripe: %s" % e.reason)


class BadRequest(Exception):
    pass


REF_RE = re.compile(r"^[A-Za-z0-9]{3,20}$")
_promo_names = {}


def find_promo(code):
    """Active Stripe promotion code id for an affiliate code, or None."""
    if not code or not REF_RE.match(code):
        return None
    try:
        r = stripe("GET", "/v1/promotion_codes", [("code", code.upper()), ("active", "true"), ("limit", "1")])
    except StripeError as e:
        log("promo lookup failed: %s" % e.message)
        return None
    data = r.get("data", [])
    if not data:
        return None
    _promo_names[data[0]["id"]] = data[0].get("code", code.upper())
    return data[0]["id"]


def promo_name(pid):
    if pid not in _promo_names:
        try:
            _promo_names[pid] = stripe("GET", "/v1/promotion_codes/%s" % pid).get("code", "")
        except StripeError:
            return ""
    return _promo_names[pid]


def create_checkout(items, ref=None):
    if not isinstance(items, list) or not items or len(items) > 30:
        raise BadRequest("Your cart is empty.")
    merged = {}
    for it in items:
        if not isinstance(it, dict):
            raise BadRequest("Something in your cart is not valid. Please refresh the page.")
        p = CATALOG.get(str(it.get("id", "")))
        qty = it.get("qty")
        if not p or not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= 10:
            raise BadRequest("Something in your cart is not valid. Please refresh the page.")
        want = str(it.get("color", "")).lower()
        color = next((c for c in p["colors"] if c.lower() == want), None)
        if color is None:
            raise BadRequest("Please choose a color for %s." % p["name"])
        key = (str(it["id"]), color)
        merged[key] = min(10, merged.get(key, 0) + qty)
    params = [
        ("mode", "payment"),
        ("success_url", SITE_URL + "/thanks.html"),
        ("cancel_url", SITE_URL + "/#cart"),
        ("billing_address_collection", "required"),
        ("phone_number_collection[enabled]", "true"),
        ("metadata[source]", "cart"),
        # Delivery time shown before payment, so buyers know what to expect (fewer "not received" disputes)
        ("custom_text[shipping_address][message]",
         "Ships in 7-10 business days. Delivery takes 7-14 more days with free tracking. "
         "We email your tracking number as soon as your order ships."),
        ("custom_text[submit][message]",
         "Your card statement will show FURFREE HOME. Questions? Use the chat on our site "
         "or email operations@cygenixstack.com. 30-day returns."),
    ]
    promo = find_promo(ref)
    if promo:
        # Affiliate link: apply their code automatically
        params += [("discounts[0][promotion_code]", promo), ("metadata[ref]", ref.upper())]
    else:
        # Lets buyers type an affiliate code on the Stripe page
        params.append(("allow_promotion_codes", "true"))
    for i, c in enumerate(ALLOWED_COUNTRIES):
        params.append(("shipping_address_collection[allowed_countries][%d]" % i, c))
    for n, ((pid, color), qty) in enumerate(merged.items()):
        p = CATALOG[pid]
        pre = "line_items[%d]" % n
        params += [
            (pre + "[price_data][currency]", "usd"),
            (pre + "[price_data][unit_amount]", str(p["price"])),
            (pre + "[price_data][product_data][name]", "%s - %s" % (p["name"], color)),
            (pre + "[price_data][product_data][images][0]", SITE_URL + "/" + p["image"]),
            (pre + "[quantity]", str(qty)),
        ]
    return stripe("POST", "/v1/checkout/sessions", params)["url"]


_orders = {"t": 0.0, "data": None}
_orders_lock = threading.Lock()
_line_items = {}


def list_paid_sessions(since=None):
    sessions, after = [], None
    for _ in range(30):
        params = [("status", "complete"), ("limit", "100")]
        if since is not None:
            params.append(("created[gt]", str(since)))
        if after:
            params.append(("starting_after", after))
        r = stripe("GET", "/v1/checkout/sessions", params)
        data = r.get("data", [])
        sessions += data
        if not r.get("has_more") or not data:
            break
        after = data[-1]["id"]
    return [s for s in sessions if s.get("payment_status") in ("paid", "no_payment_required")]


def line_items(sid):
    if sid not in _line_items:
        r = stripe("GET", "/v1/checkout/sessions/%s/line_items" % sid, [("limit", "100")])
        _line_items[sid] = [
            {"name": x.get("description", ""), "qty": x.get("quantity", 0), "amount": x.get("amount_total", 0)}
            for x in r.get("data", [])
        ]
    return _line_items[sid]


def addr(a):
    a = a or {}
    return {k: a.get(k) or "" for k in ("line1", "line2", "city", "state", "postal_code", "country")}


def to_order(s):
    cd = s.get("customer_details") or {}
    ship = (s.get("collected_information") or {}).get("shipping_details") or s.get("shipping_details") or {}
    return {
        "id": s["id"],
        "created": s.get("created", 0),
        "total": s.get("amount_total", 0),
        "currency": (s.get("currency") or "usd").upper(),
        "source": "cart" if (s.get("metadata") or {}).get("source") == "cart" else "link",
        "email": cd.get("email") or "",
        "phone": cd.get("phone") or "",
        "billing_name": cd.get("name") or "",
        "ship_name": ship.get("name") or cd.get("name") or "",
        "ship": addr(ship.get("address") or cd.get("address")),
        "items": line_items(s["id"]),
        "code": order_code(s),
        "discount": (s.get("total_details") or {}).get("amount_discount", 0) or 0,
    }


def order_code(s):
    for d in s.get("discounts") or []:
        pid = d.get("promotion_code")
        if isinstance(pid, dict):
            pid = pid.get("id")
        if pid:
            return promo_name(pid)
    return (s.get("metadata") or {}).get("ref", "")


def get_orders(force=False):
    with _orders_lock:
        if not force and _orders["data"] is not None and time.time() - _orders["t"] < 60:
            data = _orders["data"]
        else:
            data = [to_order(s) for s in list_paid_sessions()]
            _orders["data"], _orders["t"] = data, time.time()
    fl = {r["session_id"]: dict(r) for r in query("SELECT * FROM fulfilment")}
    out = []
    for o in data:
        f = fl.get(o["id"], {})
        o = dict(o, status=f.get("status") or "new", cj_order=f.get("cj_order") or "",
                 tracking=f.get("tracking") or "", note=f.get("note") or "")
        out.append(o)
    return out


def order_text(o):
    items = ", ".join("%s x%d" % (i["name"], i["qty"]) for i in o["items"])
    a = o["ship"]
    where = ", ".join(x for x in (a["city"], a["state"], a["country"]) if x)
    code = "\n🏷 Code %s (-US$%.2f)" % (o["code"], o["discount"] / 100) if o.get("code") else ""
    return "🛒 New order US$%.2f\n%s\n%s (%s)%s\n%s/admin" % (
        o["total"] / 100, items, o["ship_name"], where, code, SITE_URL)


def order_watcher():
    """Polls Stripe for new paid orders and sends a Telegram alert for each."""
    if not (STRIPE_KEY and TG_TOKEN and TG_CHAT):
        return
    last = kv_get("last_order_created")
    if last is None:
        kv_set("last_order_created", int(time.time()))  # first run: don't alert on old orders
    while True:
        try:
            last = int(kv_get("last_order_created", "0"))
            new = sorted(list_paid_sessions(since=last), key=lambda s: s.get("created", 0))
            for s in new:
                notify(order_text(to_order(s)))
                kv_set("last_order_created", s.get("created", last))
            if new:
                with _orders_lock:
                    _orders["data"] = None
        except Exception as e:
            log("order watcher: %s" % e)
        time.sleep(max(30, ORDER_POLL_SECONDS))


# ---------------------------------------------------------------- http
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,100}\.[^@\s]{2,24}$")
SESSION_RE = re.compile(r"^cs_(test|live)_[A-Za-z0-9]{10,200}$")
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif", ".svg": "image/svg+xml",
    ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8", ".xml": "application/xml",
    ".mp4": "video/mp4",
}


def clean(s, n):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(s or "")).strip()[:n]


class Handler(BaseHTTPRequestHandler):
    server_version = "Furfree"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # never log query strings (chat tokens)
    def log_request(self, code="-", size="-"):
        log("%s %s %s %s" % (self.ip(), self.command, urllib.parse.urlsplit(self.path).path[:200], code))

    def log_message(self, fmt, *args):
        pass

    def ip(self):
        h = self.headers.get("CF-Connecting-IP") or (self.headers.get("X-Forwarded-For") or "").split(",")[0]
        return h.strip() or self.client_address[0]

    def send(self, code, body, ctype, extra=None, head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def json(self, code, obj, extra=None):
        h = {"Cache-Control": "no-store"}
        h.update(extra or {})
        self.send(code, json.dumps(obj).encode(), "application/json", h)

    def body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 16384:
            raise BadRequest("Request too large or empty.")
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise BadRequest("Expected JSON.")
        try:
            data = json.loads(self.rfile.read(n))
        except ValueError:
            raise BadRequest("Bad JSON.")
        if not isinstance(data, dict):
            raise BadRequest("Bad JSON.")
        return data

    # ---------------- admin session
    def admin_ok(self):
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except cookies.CookieError:
            return False
        if "ff_admin" not in c:
            return False
        rows = query("SELECT expires FROM admin_sessions WHERE token_hash=?", (sha(c["ff_admin"].value),))
        return bool(rows) and rows[0]["expires"] > time.time()

    def cookie(self, value, max_age):
        parts = ["ff_admin=" + value, "Path=/", "HttpOnly", "SameSite=Strict", "Max-Age=%d" % max_age]
        if COOKIE_SECURE:
            parts.append("Secure")
        return {"Set-Cookie": "; ".join(parts)}

    # ---------------- routing
    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        u = urllib.parse.urlsplit(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        try:
            if path == "/api/health":
                return self.json(200, {"ok": True, "checkout": bool(STRIPE_KEY)})
            if path == "/api/chat/messages":
                return self.chat_messages(qs)
            if path in ("/admin", "/admin/"):
                with open(os.path.join(HERE, "admin.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8", {
                        "Cache-Control": "no-store", "X-Frame-Options": "DENY",
                        "X-Robots-Tag": "noindex, nofollow"}, head)
            if path.startswith("/api/admin/"):
                if not self.admin_ok():
                    return self.json(401, {"error": "Please log in."})
                if path == "/api/admin/conversations":
                    return self.admin_conversations()
                if path == "/api/admin/conversation":
                    return self.admin_conversation(qs)
                if path == "/api/admin/orders":
                    return self.admin_orders(qs)
            if path.startswith("/api/"):
                return self.json(404, {"error": "Not found"})
            return self.static(path, head)
        except BadRequest as e:
            return self.json(400, {"error": str(e)})
        except StripeError as e:
            log("stripe %s: %s" % (e.status, e.message))
            return self.json(502, {"error": "Stripe: " + e.message})
        except Exception as e:
            log("error GET %s: %r" % (path, e))
            return self.json(500, {"error": "Server error"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path == "/api/checkout":
                return self.checkout()
            if path == "/api/chat/send":
                return self.chat_send()
            if path == "/api/admin/login":
                return self.admin_login()
            if path.startswith("/api/admin/"):
                if self.headers.get("X-Admin") != "1" or not self.admin_ok():
                    return self.json(401, {"error": "Please log in."})
                if path == "/api/admin/logout":
                    return self.admin_logout()
                if path == "/api/admin/reply":
                    return self.admin_reply()
                if path == "/api/admin/order":
                    return self.admin_order()
            return self.json(404, {"error": "Not found"})
        except BadRequest as e:
            return self.json(400, {"error": str(e)})
        except StripeError as e:
            log("stripe %s: %s" % (e.status, e.message))
            return self.json(502, {"error": "Checkout is not available right now. Please try again, or use the Buy now button."})
        except Exception as e:
            log("error POST %s: %r" % (path, e))
            return self.json(500, {"error": "Server error"})

    # ---------------- static files
    def static(self, path, head):
        path = urllib.parse.unquote(path)
        if path.endswith("/"):
            path += "index.html"
        parts = [p for p in path.split("/") if p]
        if ("\x00" in path or not parts or parts[0] == "server"
                or any(p.startswith(".") for p in parts)):
            return self.not_found(head)
        full = os.path.realpath(os.path.join(SITE_DIR, *parts))
        ctype = STATIC_TYPES.get(os.path.splitext(full)[1].lower())
        if not full.startswith(SITE_DIR + os.sep) or not ctype or not os.path.isfile(full):
            return self.not_found(head)
        with open(full, "rb") as f:
            data = f.read()
        cache = "no-cache" if ctype.startswith("text/html") else "public, max-age=86400"
        self.send(200, data, ctype, {"Cache-Control": cache}, head)

    def not_found(self, head):
        self.send(404, b"<!DOCTYPE html><title>Not found</title><p>Page not found. <a href='/'>Go to Furfree Home</a></p>",
                  "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, head)

    # ---------------- checkout
    def checkout(self):
        if limited("checkout:" + self.ip(), 20, 60):
            return self.json(429, {"error": "Too many tries. Please wait a minute."})
        if not STRIPE_KEY:
            return self.json(503, {"error": "Checkout is not available right now. Please use the Buy now button."})
        body = self.body()
        ref = body.get("ref")
        url = create_checkout(body.get("items"), ref if isinstance(ref, str) else None)
        return self.json(200, {"url": url})

    # ---------------- chat (visitor)
    def conv_for(self, token):
        if not TOKEN_RE.match(token or ""):
            raise BadRequest("Bad chat token.")
        rows = query("SELECT * FROM conversations WHERE token_hash=?", (sha(token),))
        return rows[0] if rows else None

    def chat_send(self):
        ip = self.ip()
        if limited("chat:" + ip, 20, 60):
            return self.json(429, {"error": "You're sending messages too fast. Please wait a moment."})
        d = self.body()
        token = str(d.get("token", ""))
        text = clean(d.get("text"), 1000)
        name = clean(d.get("name"), 80)
        email = clean(d.get("email"), 120)
        if not text:
            raise BadRequest("Please type a message.")
        if email and not EMAIL_RE.match(email):
            raise BadRequest("Please check your email address.")
        now = int(time.time())
        conv = self.conv_for(token)
        if conv is None:
            if limited("newchat:" + ip, 5, 3600):
                return self.json(429, {"error": "Please wait a while before starting another chat, or email us."})
            cid = execute("INSERT INTO conversations(token_hash,name,email,page,created,updated,unread) VALUES(?,?,?,?,?,?,0)",
                          (sha(token), name, email, clean(d.get("page"), 200), now, now))
            conv_name, conv_email = name, email
        else:
            cid = conv["id"]
            conv_name = conv["name"] or name
            conv_email = conv["email"] or email
            execute("UPDATE conversations SET name=?, email=? WHERE id=?", (conv_name, conv_email, cid))
        mid = execute("INSERT INTO messages(conv_id,sender,text,created) VALUES(?,?,?,?)", (cid, "visitor", text, now))
        execute("UPDATE conversations SET updated=?, unread=unread+1 WHERE id=?", (now, cid))
        who = conv_name or "Visitor"
        if conv_email:
            who += " <%s>" % conv_email
        notify("💬 %s:\n%s\n\nReply: %s/admin" % (who, text[:500], SITE_URL))
        return self.json(200, {"ok": True, "id": mid})

    def chat_messages(self, qs):
        if limited("poll:" + self.ip(), 120, 60):
            return self.json(429, {"error": "Too many requests."})
        conv = self.conv_for((qs.get("token") or [""])[0])
        if conv is None:
            return self.json(200, {"messages": []})
        try:
            after = int((qs.get("after") or ["0"])[0])
        except ValueError:
            after = 0
        rows = query("SELECT id,sender,text,created FROM messages WHERE conv_id=? AND id>? ORDER BY id LIMIT 200",
                     (conv["id"], after))
        return self.json(200, {"messages": [
            {"id": r["id"], "from": "me" if r["sender"] == "visitor" else "shop", "text": r["text"], "at": r["created"]}
            for r in rows]})

    # ---------------- admin
    def admin_login(self):
        if limited("login:" + self.ip(), 5, 600):
            return self.json(429, {"error": "Too many tries. Wait 10 minutes."})
        if not ADMIN_PASSWORD:
            return self.json(503, {"error": "ADMIN_PASSWORD is not set on the server."})
        pw = str(self.body().get("password", ""))
        if not hmac.compare_digest(sha(pw), sha(ADMIN_PASSWORD)):
            return self.json(401, {"error": "Wrong password."})
        token = secrets.token_urlsafe(32)
        days = 14
        execute("DELETE FROM admin_sessions WHERE expires<?", (int(time.time()),))
        execute("INSERT INTO admin_sessions(token_hash,expires) VALUES(?,?)", (sha(token), int(time.time()) + days * 86400))
        return self.json(200, {"ok": True}, self.cookie(token, days * 86400))

    def admin_logout(self):
        c = cookies.SimpleCookie()
        c.load(self.headers.get("Cookie") or "")
        if "ff_admin" in c:
            execute("DELETE FROM admin_sessions WHERE token_hash=?", (sha(c["ff_admin"].value),))
        return self.json(200, {"ok": True}, self.cookie("", 0))

    def admin_conversations(self):
        rows = query("""SELECT c.id,c.name,c.email,c.page,c.created,c.updated,c.unread,
                        (SELECT text FROM messages m WHERE m.conv_id=c.id ORDER BY m.id DESC LIMIT 1) AS last,
                        (SELECT sender FROM messages m WHERE m.conv_id=c.id ORDER BY m.id DESC LIMIT 1) AS last_from
                        FROM conversations c ORDER BY c.updated DESC LIMIT 300""")
        return self.json(200, {"conversations": [dict(r) for r in rows]})

    def admin_conversation(self, qs):
        try:
            cid = int((qs.get("id") or ["0"])[0])
        except ValueError:
            raise BadRequest("Bad id.")
        rows = query("SELECT id,sender,text,created FROM messages WHERE conv_id=? ORDER BY id", (cid,))
        execute("UPDATE conversations SET unread=0 WHERE id=?", (cid,))
        return self.json(200, {"messages": [dict(r) for r in rows]})

    def admin_reply(self):
        d = self.body()
        text = clean(d.get("text"), 2000)
        cid = d.get("id")
        if not text or not isinstance(cid, int):
            raise BadRequest("Type a reply first.")
        if not query("SELECT id FROM conversations WHERE id=?", (cid,)):
            raise BadRequest("Chat not found.")
        now = int(time.time())
        execute("INSERT INTO messages(conv_id,sender,text,created) VALUES(?,?,?,?)", (cid, "admin", text, now))
        execute("UPDATE conversations SET updated=?, unread=0 WHERE id=?", (now, cid))
        return self.json(200, {"ok": True})

    def admin_orders(self, qs):
        if not STRIPE_KEY:
            return self.json(503, {"error": "STRIPE_SECRET_KEY is not set on the server."})
        return self.json(200, {"orders": get_orders(force=(qs.get("refresh") or [""])[0] == "1")})

    def admin_order(self):
        d = self.body()
        sid = str(d.get("id", ""))
        status = str(d.get("status", "new"))
        if not SESSION_RE.match(sid) or status not in ORDER_STATUSES:
            raise BadRequest("Bad order.")
        execute("""INSERT INTO fulfilment(session_id,status,cj_order,tracking,note,updated) VALUES(?,?,?,?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET status=excluded.status, cj_order=excluded.cj_order,
                   tracking=excluded.tracking, note=excluded.note, updated=excluded.updated""",
                (sid, status, clean(d.get("cj_order"), 100), clean(d.get("tracking"), 100),
                 clean(d.get("note"), 500), int(time.time())))
        return self.json(200, {"ok": True})


def telegram_setup():
    """Prints the chat id of whoever last messaged the bot, and sends a test alert."""
    if not TG_TOKEN:
        print("Set TELEGRAM_BOT_TOKEN first (see README).")
        return
    with urllib.request.urlopen(TG_API + "/bot" + TG_TOKEN + "/getUpdates", timeout=20) as r:
        updates = json.loads(r.read()).get("result", [])
    chats = {}
    for u in updates:
        chat = (u.get("message") or {}).get("chat") or {}
        if chat.get("id") is not None:
            chats[chat["id"]] = chat.get("first_name") or chat.get("title") or ""
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start (or send it 'hi'), then run this again.")
        return
    for cid, name in chats.items():
        print("TELEGRAM_CHAT_ID=%s   (%s)" % (cid, name))
    if TG_CHAT:
        data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": "✅ Furfree alerts are working."}).encode()
        urllib.request.urlopen(urllib.request.Request(TG_API + "/bot" + TG_TOKEN + "/sendMessage", data=data), timeout=20).read()
        print("Test alert sent to %s." % TG_CHAT)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "telegram-setup":
        return telegram_setup()
    init_db()
    if not STRIPE_KEY:
        log("WARNING: STRIPE_SECRET_KEY not set: cart checkout and orders are off.")
    if not ADMIN_PASSWORD:
        log("WARNING: ADMIN_PASSWORD not set: admin page login is off.")
    if not (TG_TOKEN and TG_CHAT):
        log("Telegram alerts off (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to turn on).")
    threading.Thread(target=order_watcher, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    log("Furfree server on http://%s:%d serving %s (data in %s)" % (HOST, PORT, SITE_DIR, DATA_DIR))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
