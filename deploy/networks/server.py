"""Sandbox for the outside services Studio talks to.

One process answers for all of them, told apart by the Host header. What is posted is kept in /data/state.json. A thread
lets made-up followers react: likes grow, comments and mentions come in, and Facebook calls our webhook as it does for real.
"""
import base64
import hashlib
import hmac
import json
import os
import random
import re
import ssl
import struct
import threading
import time
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

STATE = "/data/state.json"
SECRET = os.environ.get("FACEBOOK_APP_SECRET", "")
CALL_BACK = os.environ.get("CALL_BACK", "")
LOCK = threading.RLock()
DB = {"n": 1000, "posts": {}, "notes": {}, "media": {}, "convos": {}}
if os.path.exists(STATE):
    with open(STATE) as f:
        DB.update(json.load(f))

FANS = [
    ("5001", "Nadia Okonkwo", "nadia"), ("5002", "Jürgen Weiß", "juergen"), ("5003", "María José Peña", "mjpena"),
    ("5004", "Tom Baker", "tombaker"), ("5005", "Aiko Tanaka", "aiko"), ("5006", "Olu Adeyemi", "olu"),
]
SAYINGS = [
    "Love this! ❤️", "When will you be open on Sunday?", "This is terrible, my order never arrived", "Is it gluten free?",
    "Great work, thank you so much", "How much is it?", "Broken link, please fix", "Can you ship to Zürich?", "👏👏👏",
    "I am very disappointed with the service", "Awesome, see you there!", "What are the opening hours over the holidays?",
]


def now():
    return datetime.now(timezone.utc)


def iso(t, z="Z"):
    return t.strftime("%Y-%m-%dT%H:%M:%S") + z


def next_id():
    with LOCK:
        DB["n"] += random.randint(1, 7)
        return DB["n"]


def save():
    with LOCK:
        text = json.dumps(DB)
    with open(STATE + ".new", "w") as f:
        f.write(text)
    os.replace(STATE + ".new", STATE)


def who(token):
    """The account behind a token: the tokens we hand out carry the name."""
    m = re.search(r"~([a-z0-9_.-]+)", token or "")
    return m.group(1) if m else "studio"


def nice(name):
    return " ".join(p.capitalize() for p in re.split(r"[_.-]", name.split(".")[0] if "." in name else name))


def number(text, span=1000, base=0):
    return base + int(hashlib.sha256(text.encode()).hexdigest()[:8], 16) % span


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(name, hours):
    body = {"sub": "did:plc:" + name, "iat": int(time.time()), "exp": int(time.time()) + hours * 3600}
    return "%s.%s.~%s" % (b64(b'{"alg":"ES256K"}'), b64(json.dumps(body).encode()), name)


def picture(seed, w=640, h=480):
    r = random.Random(seed)
    a, b = [r.randrange(256) for _ in range(3)], [r.randrange(256) for _ in range(3)]
    rows = b"".join(b"\0" + bytes(int(a[c] + (b[c] - a[c]) * (x + y) / (w + h)) for x in range(w) for c in range(3)) for y in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")


def post_new(net, owner, text, key=None, **more):
    with LOCK:
        if key:
            for p in DB["posts"].values():
                if p.get("key") == key:
                    return p
        pid = str(next_id())
        p = {"id": pid, "net": net, "owner": owner, "text": text, "at": iso(now()), "key": key, "likes": 0, "shares": 0, "comments": [], **more}
        DB["posts"][pid] = p
    save()
    return p


def feed(host):
    news = host == "news.example.org"
    title = "The Small Business News" if news else "Corner Bakery Blog"
    items = []
    day = now().replace(hour=8, minute=0, second=0, microsecond=0)
    subjects = ["Five ideas for a slow Tuesday", "What we learned from 1,000 posts", "Sourdough & patience", "How to answer an angry comment",
                "Ein Jahr Bäckerei in Köln", "Prices, honestly", "The case for posting less", "Photos with a phone", "A calendar for spring",
                "Why we closed on Mondays", "Hashtags that still work", "Our supplier, a portrait"]
    for i, s in enumerate(subjects):
        at = day - timedelta(days=i * 2, hours=i)
        link = "https://%s/%s" % (host, re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-"))
        items.append((s.replace("&", "&amp;"), link, at))
    if news:
        body = "".join('<entry><title>%s</title><link href="%s"/><id>%s</id><updated>%s</updated><summary>In short: %s.</summary></entry>' % (s, l, l, iso(t), s) for s, l, t in items)
        return '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>%s</title><link href="https://%s/"/>%s</feed>' % (title, host, body)
    body = "".join("<item><title>%s</title><link>%s</link><guid>%s</guid><pubDate>%s</pubDate><description>&lt;p&gt;In short: %s.&lt;/p&gt;</description></item>" % (
        s, l, l, t.strftime("%a, %d %b %Y %H:%M:%S +0000"), s) for s, l, t in items)
    return '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>%s</title><link>https://%s/</link><description>News</description>%s</channel></rss>' % (title, host, body)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        print(self.headers.get("Host", "-") if self.headers else "-", a[0] % a[1:], flush=True)

    def send(self, code, body=b"", kind="application/json", **headers):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def take(self):
        if "chunked" in self.headers.get("Transfer-Encoding", ""):
            out = b""
            while True:
                n = int(self.rfile.readline().split(b";")[0] or b"0", 16)
                part = self.rfile.read(n)
                self.rfile.readline()
                if not n:
                    return out
                out += part
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def answer(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        url = urlsplit(self.path)
        path, query = unquote(url.path), {k: v[-1] for k, v in parse_qs(url.query).items()}
        raw = self.take()
        kind = self.headers.get("Content-Type", "")
        data = {}
        if "json" in kind and raw:
            data = json.loads(raw)
        elif "urlencoded" in kind:
            data = {k: v[-1] for k, v in parse_qs(raw.decode()).items()}
        token = self.headers.get("Authorization", "").removeprefix("Bearer ") or self.headers.get("api-key", "") or query.get("access_token", "")
        if path == "/up":
            return self.send(200, {"ok": True, "posts": len(DB["posts"])})
        if path == "/state":
            return self.send(200, DB)
        time.sleep(random.uniform(0.01, 0.08))
        if "wrong" in token:
            return self.send(401, {"error": "invalid_token", "message": "The access token is not valid"})
        name = {"bsky.social": "bluesky", "mastodon.example.com": "mastodon", "dev.to": "devto", "www.linkedin.com": "linkedin", "api.linkedin.com": "linkedin",
                "graph.facebook.com": "facebook", "api.unsplash.com": "unsplash", "images.unsplash.com": "unsplash_image",
                "blog.example.com": "blog", "news.example.org": "blog"}.get(host)
        if not name:
            return self.send(404, {"error": "no such host " + host})
        return getattr(self, name)(self.command, path, query, data, token, raw, host)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = answer

    # ---- Bluesky ---------------------------------------------------------------------------------------------------
    def bluesky(self, method, path, q, data, token, raw, host):
        call, me = path.removeprefix("/xrpc/"), who(token)
        if call == "com.atproto.server.createSession":
            if "wrong" in data.get("password", ""):
                return self.send(401, {"error": "AuthenticationRequired", "message": "Invalid identifier or password"})
            n = data["identifier"].lower().split("@")[0]
            return self.send(200, {"did": "did:plc:" + n, "handle": n, "accessJwt": jwt(n, 2), "refreshJwt": jwt(n, 1440)})
        if call == "com.atproto.server.refreshSession":
            return self.send(200, {"did": "did:plc:" + me, "handle": me, "accessJwt": jwt(me, 2), "refreshJwt": jwt(me, 1440)})
        if call == "com.atproto.server.deleteSession":
            return self.send(200, {})
        if call == "com.atproto.server.getSession":
            return self.send(200, {"did": "did:plc:" + me, "handle": me, "active": True})
        if call == "app.bsky.actor.getProfile":
            return self.send(200, {"did": "did:plc:" + me, "handle": me, "displayName": nice(me), "followersCount": number(me, 4000, 120), "postsCount": len(DB["posts"])})
        if call == "com.atproto.identity.resolveHandle":
            h = q.get("handle", "")
            return self.send(200, {"did": "did:plc:" + h}) if "nobody" not in h else self.send(400, {"error": "InvalidRequest", "message": "Unable to resolve handle"})
        if call == "com.atproto.repo.uploadBlob":
            ref = "bafkrei" + hashlib.sha256(raw).hexdigest()[:40]
            return self.send(200, {"blob": {"$type": "blob", "ref": {"$link": ref}, "mimeType": self.headers.get("Content-Type"), "size": len(raw)}})
        if call == "com.atproto.repo.createRecord":
            text = data["record"].get("text", "")
            if len(text) > 300 * 4:
                return self.send(400, {"error": "InvalidRequest", "message": "Invalid app.bsky.feed.post record: Record/text must not be longer than 300 graphemes"})
            p = post_new("bluesky", me, text)
            return self.send(200, {"uri": "at://did:plc:%s/app.bsky.feed.post/3k%s" % (me, p["id"]), "cid": "bafyrei" + hashlib.sha256(p["id"].encode()).hexdigest()[:40]})
        return self.send(501, {"error": "MethodNotImplemented", "message": call})

    # ---- Mastodon --------------------------------------------------------------------------------------------------
    def toot(self, p):
        me = p["owner"]
        return {"id": p["id"], "created_at": p["at"], "content": "<p>%s</p>" % p["text"], "visibility": p.get("visibility", "public"), "url": "https://mastodon.example.com/@%s/%s" % (me, p["id"]),
                "in_reply_to_id": p.get("reply_to"), "favourites_count": p["likes"], "reblogs_count": p["shares"], "replies_count": len(p["comments"]),
                "account": {"id": str(number(me)), "acct": me, "display_name": nice(me)}, "media_attachments": [{"id": m} for m in p.get("media", [])]}

    def mastodon(self, method, path, q, data, token, raw, host):
        me = who(token)
        if path == "/api/v1/apps":
            return self.send(200, {"id": "7", "name": data.get("client_name"), "client_id": "studio-" + b64(os.urandom(9)), "client_secret": b64(os.urandom(24))})
        if path == "/oauth/token":
            if "wrong" in data.get("code", ""):
                return self.send(400, {"error": "invalid_grant", "error_description": "The provided authorization grant is invalid"})
            return self.send(200, {"access_token": "mst-%s~%s" % (b64(os.urandom(9)), data["code"].split("~")[-1]), "token_type": "Bearer", "scope": data.get("scope", "read write"), "created_at": int(time.time())})
        if path == "/oauth/revoke":
            return self.send(200, {})
        if path == "/api/v2/instance":
            return self.send(200, {"domain": host, "version": "4.4.1", "configuration": {"statuses": {"max_characters": 500, "max_media_attachments": 4}}})
        if path == "/api/v1/accounts/verify_credentials":
            return self.send(200, {"id": str(number(me)), "username": me, "acct": me, "display_name": nice(me), "avatar": "https://images.unsplash.com/avatar-" + me, "followers_count": number(me, 900, 40)})
        if path == "/api/v2/media":
            mid = str(next_id())
            with LOCK:
                DB["media"][mid] = {"size": len(raw), "owner": me}
            return self.send(200, {"id": mid, "type": "image", "url": "https://mastodon.example.com/media/" + mid})
        if m := re.fullmatch(r"/api/v1/media/(\d+)", path):
            return self.send(200, {"id": m[1], "url": "x"}) if m[1] in DB["media"] else self.send(404, {"error": "Record not found"})
        if path == "/api/v1/statuses" and method == "POST":
            text = data.get("status", "")
            if len(text) > 500:
                return self.send(422, {"error": "Validation failed: Text character limit of 500 exceeded"})
            media = [v for k, v in data.items() if k.startswith("media_ids")]
            p = post_new("mastodon", me, text, key=self.headers.get("Idempotency-Key"), visibility=data.get("visibility", "public"), reply_to=data.get("in_reply_to_id"), media=media)
            return self.send(200, self.toot(p))
        if m := re.fullmatch(r"/api/v1/statuses/(\d+)", path):
            p = DB["posts"].get(m[1])
            return self.send(200, self.toot(p)) if p else self.send(404, {"error": "Record not found"})
        if path == "/api/v1/notifications":
            return self.send(200, list(reversed(DB["notes"].get(me, [])[-40:])))
        if m := re.fullmatch(r"/api/v1/notifications/(\d+)", path):
            for n in DB["notes"].get(me, []):
                if n["id"] == m[1]:
                    return self.send(200, n)
            return self.send(404, {"error": "Record not found"})
        return self.send(404, {"error": "The page you were looking for doesn't exist"})

    # ---- DEV.to ----------------------------------------------------------------------------------------------------
    def devto(self, method, path, q, data, token, raw, host):
        me = who("~" + token.split("-")[-1])
        if path == "/api/users/me":
            return self.send(200, {"type_of": "user", "id": number(me, 90000, 100), "username": me, "name": nice(me), "profile_image": "https://images.unsplash.com/avatar-" + me})
        if path == "/api/articles" and method == "POST":
            a = data["article"]
            if not a.get("title"):
                return self.send(422, {"error": "Validation failed: Title can't be blank", "status": 422})
            p = post_new("devto", me, a["title"], tags=a.get("tags", []))
            slug = re.sub(r"[^a-z0-9]+", "-", a["title"].lower()).strip("-")
            return self.send(201, {"type_of": "article", "id": int(p["id"]), "title": a["title"], "url": "https://dev.to/%s/%s-%s" % (me, slug, p["id"]), "tag_list": ", ".join(a.get("tags", []) or []), "published_at": p["at"]})
        return self.send(404, {"error": "not found", "status": 404})

    # ---- LinkedIn --------------------------------------------------------------------------------------------------
    def linkedin(self, method, path, q, data, token, raw, host):
        me = who(token)
        if path == "/oauth/v2/accessToken":
            if "wrong" in data.get("code", ""):
                return self.send(400, {"error": "invalid_request", "error_description": "Unable to retrieve access token"})
            return self.send(200, {"access_token": "AQV-%s~%s" % (b64(os.urandom(12)), data.get("code", data.get("refresh_token", "~studio")).split("~")[-1]), "expires_in": 5183999, "scope": "openid,profile,email,w_member_social", "token_type": "Bearer"})
        if path == "/oauth/v2/revoke":
            return self.send(200, {})
        if path == "/v2/userinfo":
            return self.send(200, {"sub": "li" + str(number(me, 900000)), "name": nice(me), "picture": "https://images.unsplash.com/avatar-" + me, "email": me + "@example.com", "email_verified": True})
        if path == "/rest/images":
            iid = "C4D22AQ%s" % next_id()
            return self.send(200, {"value": {"uploadUrlExpiresAt": int(time.time() * 1000) + 86400000, "uploadUrl": "https://www.linkedin.com/dms-uploads/" + iid, "image": "urn:li:image:" + iid}})
        if path.startswith("/dms-uploads/"):
            return self.send(201)
        if path == "/rest/posts" and method == "POST":
            if len(data.get("commentary", "")) > 3000 * 2:
                return self.send(422, {"message": "commentary exceeds the maximum length", "status": 422})
            p = post_new("linkedin", me, data.get("commentary", ""))
            return self.send(201, b"", x_restli_id="urn:li:share:7%015d" % int(p["id"]))
        return self.send(404, {"message": "No virtual resource found", "status": 404})

    # ---- Facebook --------------------------------------------------------------------------------------------------
    def pages(self, me):
        return [{"id": str(number(me + s, 10**9, 10**11)), "name": nice(me) + t, "access_token": "EAAP-%s~%s%s" % (b64(os.urandom(6)), me, s), "category": "Local business", "followers_count": number(me + s, 9000, 200),
                 "picture": {"data": {"url": "https://images.unsplash.com/avatar-" + me + s}}, "tasks": k}
                for s, t, k in (("", "", ["CREATE_CONTENT", "MODERATE", "MESSAGING", "ANALYZE", "MANAGE"]), ("-events", " Events", ["CREATE_CONTENT", "MODERATE", "MESSAGING", "ANALYZE"]), ("-old", " (old page)", ["ANALYZE"]))]

    def facebook(self, method, path, q, data, token, raw, host):
        path = re.sub(r"^/v\d+\.\d+", "", path)
        me = who(token)
        args = {**q, **data}
        page = str(number(me, 10**9, 10**11))
        bad = lambda text, code=100, status=400: self.send(status, {"error": {"message": text, "type": "OAuthException", "code": code, "fbtrace_id": "A" + b64(os.urandom(6))}})
        if path == "/oauth/access_token":
            if "wrong" in args.get("code", ""):
                return bad("This authorization code has been used.")
            n = (args.get("code") or args.get("fb_exchange_token") or "~studio").split("~")[-1]
            return self.send(200, {"access_token": "EAAU-%s~%s" % (b64(os.urandom(6)), n), "token_type": "bearer", "expires_in": 5183944})
        if path == "/debug_token":
            return self.send(200, {"data": {"app_id": "studio", "is_valid": True, "type": "PAGE", "expires_at": 0, "scopes": [
                "pages_show_list", "pages_manage_posts", "pages_read_engagement", "pages_read_user_content", "pages_manage_engagement", "pages_messaging", "pages_manage_metadata", "read_insights", "business_management"]}})
        if path == "/me":
            return self.send(200, {"id": "1" + str(number(me, 10**8)), "name": nice(me)})
        if path == "/me/accounts":
            return self.send(200, {"data": self.pages(me), "paging": {"cursors": {"before": "a", "after": "b"}}})
        if path == "/me/permissions":
            return self.send(200, {"success": True} if method == "DELETE" else {"data": []})
        m = re.fullmatch(r"/([\w-]+)(?:/(\w+))?", path)
        node, edge = (m[1], m[2]) if m else ("", "")
        short = node.split("_")[-1]
        if edge == "subscribed_apps":
            return self.send(200, {"success": True} if method != "GET" else {"data": [{"id": "studio", "name": "Studio", "subscribed_fields": ["feed", "mention", "messages"]}]})
        if edge in ("feed", "photos") and method == "POST":
            if args.get("published") == "false":
                return self.send(200, {"id": str(next_id())})
            p = post_new("facebook", me, args.get("message", args.get("caption", "")), page=node)
            both = "%s_%s" % (node, p["id"])
            return self.send(200, {"id": both} if edge == "feed" else {"id": p["id"], "post_id": both})
        if edge == "feed":
            out = []
            for p in reversed([p for p in DB["posts"].values() if p["net"] == "facebook" and p.get("page") == node]):
                out.append({"id": node + "_" + p["id"], "created_time": p["at"].replace("Z", "+0000"), "permalink_url": "https://www.facebook.com/%s_%s" % (node, p["id"]),
                            "comments": {"data": [{"id": c["id"], "message": c["text"], "from": {"id": c["from"], "name": c["name"]}, "created_time": c["at"].replace("Z", "+0000")} for c in p["comments"][-25:]]}})
                if len(out) >= int(args.get("limit", 25)):
                    break
            return self.send(200, {"data": out})
        if edge == "conversations":
            return self.send(200, {"data": [{"id": k, "updated_time": v[-1]["created_time"]} for k, v in DB["convos"].get(node, {}).items()]})
        if edge == "messages" and method == "GET":
            for c in DB["convos"].values():
                if node in c:
                    return self.send(200, {"data": list(reversed(c[node][-25:]))})
            return self.send(200, {"data": []})
        if edge == "messages":
            return self.send(200, {"recipient_id": (args.get("recipient") or {}).get("id") if isinstance(args.get("recipient"), dict) else "", "message_id": "m_" + str(next_id())})
        if edge == "comments":
            if method == "POST":
                return self.send(200, {"id": "%s_%s" % (short, next_id())})
            p = DB["posts"].get(short)
            return self.send(200, {"data": [{"id": c["id"], "message": c["text"], "from": {"id": c["from"], "name": c["name"]}} for c in (p or {"comments": []})["comments"]]})
        if edge == "insights":
            p = DB["posts"].get(short)
            seen = (p["likes"] * 11 + 40) if p else number(node + iso(now())[:10], 900, 100)
            values = {"post_reactions_by_type_total": {"like": p["likes"], "love": p["likes"] // 3} if p else {}, "page_follows": number(me, 9000, 200), "page_daily_follows_unique": seen % 9}
            out = []
            for metric in args.get("metric", "").split(","):
                out.append({"name": metric, "period": args.get("period", "lifetime"), "values": [{"value": values.get(metric, seen)}], "id": "%s/insights/%s" % (node, metric)})
            return self.send(200, {"data": out})
        if method == "DELETE":
            return self.send(200, {"success": True})
        p = DB["posts"].get(short)
        if p:
            fields = args.get("fields", "")
            if "post_id" in fields.split(","):
                return bad("(#100) Tried accessing nonexisting field (post_id) on node type (Post)")
            return self.send(200, {"id": "%s_%s" % (p.get("page", page), p["id"]), "comments": {"data": [], "summary": {"total_count": len(p["comments"])}}, "shares": {"count": p["shares"]}, "reactions": {"data": [], "summary": {"total_count": p["likes"]}}})
        if node.isdigit() and not edge:
            return self.send(200, {"id": node, "followers_count": number(me, 9000, 200)})
        return bad("Unsupported get request. Object with ID '%s' does not exist" % node)

    # ---- Unsplash, blogs -------------------------------------------------------------------------------------------
    def unsplash(self, method, path, q, data, token, raw, host):
        if path == "/search/photos":
            word = q.get("query", "")
            n = 0 if "zzz" in word else 12
            results = []
            for i in range(n):
                pid = hashlib.sha256((word + str(i)).encode()).hexdigest()[:11]
                fan = FANS[i % len(FANS)]
                results.append({"id": pid, "width": 4000, "height": 3000, "color": "#%06x" % number(pid, 0xFFFFFF), "description": None, "alt_description": "%s, picture %d" % (word, i + 1),
                                "urls": {"small": "https://images.unsplash.com/photo-%s?w=400" % pid, "regular": "https://images.unsplash.com/photo-%s?w=1080" % pid},
                                "user": {"name": fan[1], "links": {"html": "https://unsplash.com/@" + fan[2]}}, "links": {"html": "https://unsplash.com/photos/" + pid, "download_location": "https://api.unsplash.com/photos/%s/download?ixid=x" % pid}})
            return self.send(200, {"total": n * 7, "total_pages": n, "results": results})
        if m := re.fullmatch(r"/photos/(\w+)/download", path):
            return self.send(200, {"url": "https://images.unsplash.com/photo-%s?dl=1" % m[1]})
        return self.send(404, {"errors": ["Couldn't find Photo"]})

    def unsplash_image(self, method, path, q, data, token, raw, host):
        return self.send(200, picture(path), "image/png")

    def blog(self, method, path, q, data, token, raw, host):
        if path.endswith((".xml", "/feed", "/rss")):
            return self.send(200, feed(host), "application/rss+xml; charset=utf-8")
        if path == "/":
            return self.send(200, '<html><head><title>Blog</title><link rel="alternate" type="application/rss+xml" href="https://%s/feed.xml"></head><body>Hello</body></html>' % host, "text/html; charset=utf-8")
        return self.send(404, "not here", "text/plain")


def webhook(body):
    text = json.dumps(body).encode()
    mark = "sha256=" + hmac.new(SECRET.encode(), text, hashlib.sha256).hexdigest()
    req = urllib.request.Request(CALL_BACK + "/webhooks/facebook/", text, {"Content-Type": "application/json", "X-Hub-Signature-256": mark, "X-Forwarded-Proto": "https", "Host": "localhost:20900", "User-Agent": "facebookexternalua"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            print("webhook", r.status, flush=True)
    except Exception as e:
        print("webhook failed", e, flush=True)


def followers():
    """Every few seconds someone out there reacts to something that was posted lately."""
    while True:
        time.sleep(random.uniform(6, 14))
        with LOCK:
            recent = [p for p in list(DB["posts"].values())[-60:] if not p.get("reply_to")]
        if not recent:
            continue
        p, fan, text, at = random.choice(recent), random.choice(FANS), random.choice(SAYINGS), iso(now())
        with LOCK:
            p["likes"] += random.randint(0, 5)
            p["shares"] += random.random() < 0.3
        call = None
        if p["net"] == "mastodon" and random.random() < 0.6:
            kind = random.choice(["mention", "mention", "favourite", "reblog"])
            about = {"id": str(next_id()), "content": "<p>%s</p>" % text, "created_at": at} if kind == "mention" else {"id": p["id"], "content": "<p>%s</p>" % p["text"], "created_at": p["at"]}
            with LOCK:
                DB["notes"].setdefault(p["owner"], []).append({"id": str(next_id()), "type": kind, "created_at": at, "account": {"id": fan[0], "acct": fan[2], "display_name": fan[1]}, "status": about})
                if kind == "mention":
                    p["comments"].append({"id": about["id"], "text": text, "from": fan[0], "name": fan[1], "at": at})
        elif p["net"] == "facebook":
            page = p["page"]
            if random.random() < 0.7:
                cid = "%s_%s" % (p["id"], next_id())
                with LOCK:
                    p["comments"].append({"id": cid, "text": text, "from": fan[0], "name": fan[1], "at": at})
                call = {"object": "page", "entry": [{"id": page, "time": int(time.time()), "changes": [{"field": "feed", "value": {
                    "item": "comment", "verb": "add", "comment_id": cid, "post_id": "%s_%s" % (page, p["id"]), "parent_id": "%s_%s" % (page, p["id"]), "from": {"id": fan[0], "name": fan[1]}, "message": text, "created_time": int(time.time())}}]}]}
            else:
                mid = "m_" + str(next_id())
                with LOCK:
                    DB["convos"].setdefault(page, {}).setdefault("t_" + page[-5:] + fan[0], []).append({"id": mid, "message": text, "from": {"id": fan[0], "name": fan[1]}, "created_time": at.replace("Z", "+0000")})
                call = {"object": "page", "entry": [{"id": page, "time": int(time.time() * 1000), "messaging": [{"sender": {"id": fan[0]}, "recipient": {"id": page}, "timestamp": int(time.time() * 1000), "message": {"mid": mid, "text": text}}]}]}
        save()
        if call and CALL_BACK:
            webhook(call)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


plain = Server(("0.0.0.0", 8080), Handler)
secure = Server(("0.0.0.0", 443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/certs/server.crt", "/certs/server.key")
secure.socket = context.wrap_socket(secure.socket, server_side=True, do_handshake_on_connect=False)
for job in (plain.serve_forever, secure.serve_forever, followers):
    threading.Thread(target=job, daemon=True).start()
print("answering", flush=True)
threading.Event().wait()
