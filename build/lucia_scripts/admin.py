#!/usr/bin/env python3
"""Settings page at http://lucia-mini.local for the owner's own Gemini key. assistant.py runs it as a thread.

The first password is default_password() from wifi_setup.py (the factory number). Plain HTTP: home network only.
  --selftest
"""
import hashlib, hmac, html, http.cookies, json, os, re, secrets, socket, sys, tempfile, threading, time
import urllib.error, urllib.parse, urllib.request

from wifi_setup import DIR, Handler as Base, Server, default_password, log, page

KEY_FILE, HASH_FILE = DIR + "ai.env", DIR + "admin_password"      # both removed by the factory reset
MODELS = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
SESSION_S = 3600
sessions, slow = {}, threading.Lock()                             # cookie -> expiry


def save(path, text):
    """Write + rename: safe if the plug is pulled. Readable by root only."""
    with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)


def digest(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 50000).hex()


def right(pw):
    try:
        with open(HASH_FILE) as f:
            salt, want = f.read().split()
    except FileNotFoundError:
        return hmac.compare_digest(pw.encode(), default_password().encode())
    return hmac.compare_digest(digest(pw, salt), want)


def set_password(pw):
    salt = secrets.token_hex(16)
    save(HASH_FILE, salt + " " + digest(pw, salt))


def key_problem(key):
    """Asks Google whether the key works. '' if it does."""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{20,200}", key):
        return "金鑰格式不對，請整串重新複製貼上。"
    try:
        urllib.request.urlopen(urllib.request.Request(MODELS, headers={"x-goog-api-key": key}), timeout=15).close()
    except urllib.error.HTTPError as e:
        return "Google 不接受這組金鑰，沒有儲存。" if e.code in (400, 401, 403) else "Google 暫時無法檢查金鑰，請稍後再試。"
    except OSError:
        return "連不上 Google，沒有儲存。請確認網路後再試。"
    return ""


def login_page(msg=""):
    return page("<h1>Lucia mini X 設定後台</h1>%s<form method=post action=/login><label for=p>密碼</label>"
                "<input id=p name=pw type=password autocomplete=current-password autofocus><button>登入</button></form>"
                "<p>初始密碼是這台音箱的工廠編號，位置：<code>/data/factory/serial.txt</code>。" % msg, title="設定後台")


def home_page(msg=""):
    has = os.path.exists(KEY_FILE)
    return page(
        "<h1>Lucia mini X 設定後台</h1>%s%s<h2>Gemini 金鑰</h2><p>目前：%s</p>"
        "<form method=post action=/key><label for=k>%s</label>"
        "<input id=k name=key type=password maxlength=200 autocomplete=off required><button>檢查並儲存</button></form>"
        "<p>可到 <a href=https://aistudio.google.com/apikey target=_blank rel=noreferrer>Google AI Studio</a> 申請。"
        "使用費用由金鑰的帳號負擔。</p>%s"
        "<h2>變更後台密碼</h2><form method=post action=/password><label for=o>目前的密碼</label>"
        "<input id=o name=old type=password autocomplete=current-password required><label for=n>新密碼（至少 8 個字）</label>"
        "<input id=n name=new type=password minlength=8 maxlength=100 autocomplete=new-password required>"
        "<button>變更密碼</button></form><form method=post action=/logout><button class=plain>登出</button></form>" % (
            msg, "" if os.path.exists(HASH_FILE) else "<p class=err>你還在使用預設密碼，建議在下方變更。</p>",
            "已設定" if has else "尚未設定，語音助理還不能回答", "換成新的金鑰" if has else "貼上金鑰",
            "<form method=post action=/forget><button class=plain>移除金鑰</button></form>" if has else ""), title="設定後台")


def note(text, bad=False):
    return "<p class=%s role=alert>%s</p>" % ("err" if bad else "ok", html.escape(text))


class Handler(Base):
    def token(self):
        try:
            t = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))["s"].value
        except (KeyError, http.cookies.CookieError):
            return None
        return t if sessions.get(t, 0) > time.time() else None

    def go(self, cookie=None):
        self.reply(b"", 303, Location="/", **({"Set-Cookie": cookie} if cookie else {}))

    def do_GET(self):
        if self.path != "/":
            return self.reply(b"", 404)
        self.reply(home_page() if self.token() else login_page())

    def do_POST(self):
        n = self.headers.get("Content-Length", "")
        if not n.isdigit() or int(n) > 4000:
            return self.reply(b"", 400)
        q = dict(urllib.parse.parse_qsl(self.rfile.read(int(n)).decode("utf-8", "replace")))
        token = self.token()
        if self.path == "/login":
            if not self.check(q.get("pw", "")):
                return self.reply(login_page(note("密碼不對，請再試一次。", True)), 403)
            now = time.time()
            for old in [t for t, end in list(sessions.items()) if end < now]:
                sessions.pop(old, None)
            token = secrets.token_urlsafe(32)
            sessions[token] = now + SESSION_S
            return self.go("s=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d" % (token, SESSION_S))
        if not token:                                             # SameSite=Strict also stops other sites' forms here
            return self.reply(login_page(note("請先登入。", True)), 403)
        if self.path == "/key":
            key = q.get("key", "").strip()
            err = key_problem(key)
            if not err:
                save(KEY_FILE, "GEMINI_API_KEY=%s\n" % key)
                log("admin: key saved")
            return self.reply(home_page(note(err or "金鑰可以使用，已儲存。按語音鍵就能開始對話。", bool(err))))
        if self.path == "/forget":
            if os.path.exists(KEY_FILE):
                os.remove(KEY_FILE)
            log("admin: key removed")
            return self.reply(home_page(note("金鑰已移除。")))
        if self.path == "/password":
            new = q.get("new", "")
            if not 8 <= len(new) <= 100:
                return self.reply(home_page(note("新密碼應為 8 到 100 個字。", True)))
            if not self.check(q.get("old", "")):
                return self.reply(home_page(note("目前的密碼不對，沒有變更。", True)))
            set_password(new)
            sessions.clear()
            sessions[token] = time.time() + SESSION_S
            log("admin: password changed")
            return self.reply(home_page(note("密碼已變更，其他裝置需要重新登入。")))
        if self.path == "/logout":
            sessions.pop(token, None)
            return self.go("s=; Path=/; Max-Age=0")
        self.reply(b"", 404)

    def check(self, pw):
        with slow:                                                # one guess per second for everybody together
            ok = right(pw)
            if not ok:
                time.sleep(1)
                log("admin: wrong password")
            return ok


def start(address=("", 80)):
    server = Server(address, Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def selftest():
    global KEY_FILE, HASH_FILE, default_password, key_problem, log
    log = lambda *a: None
    assert key_problem("x\nEVIL=1" + "a" * 20) and key_problem("short")
    with tempfile.TemporaryDirectory() as d:
        KEY_FILE, HASH_FILE, default_password = d + "/ai.env", d + "/admin_password", lambda: "123456789"
        key_problem = lambda key: "" if key == "good" * 6 else "bad"
        server = start(("127.0.0.1", 0))
        jar = {}

        def ask(path, cookie=True, **form):
            r = b"" if not form else urllib.parse.urlencode(form).encode()
            s = socket.create_connection(server.server_address)
            s.sendall(("%s %s HTTP/1.0\r\nCookie: s=%s\r\nContent-Length: %d\r\n\r\n" % (
                "POST" if form else "GET", path, jar.get("s", "") if cookie else "", len(r))).encode() + r)
            out = b"".join(iter(lambda: s.recv(65536), b"")).decode()
            m = re.search(r"Set-Cookie: s=([^;]+);", out)
            if m:
                jar["s"] = m[1]
            return int(out.split()[1]), out
        assert "name=key" not in ask("/")[1]
        assert ask("/key", key="good" * 6)[0] == 403 and not os.path.exists(KEY_FILE)      # not logged in
        assert ask("/login", pw="wrong")[0] == 403 and "s" not in jar
        assert ask("/login", pw="123456789")[0] == 303 and "預設密碼" in ask("/")[1]
        ask("/key", key="nope" * 6)
        assert not os.path.exists(KEY_FILE)
        ask("/key", key=" " + "good" * 6 + " ")
        assert open(KEY_FILE).read() == "GEMINI_API_KEY=" + "good" * 6 + "\n" and os.stat(KEY_FILE).st_mode & 0o777 == 0o600
        assert "good" * 6 not in ask("/")[1] and "已設定" in ask("/")[1]                    # never shown again
        ask("/password", old="wrong", new="new password")
        assert right("123456789")
        ask("/password", old="123456789", new="new password")
        assert right("new password") and not right("123456789") and "new password" not in open(HASH_FILE).read()
        assert "name=key" in ask("/")[1] and "name=key" not in ask("/", cookie=False)[1]
        ask("/forget", x="1")
        assert not os.path.exists(KEY_FILE)
        old = jar["s"]
        ask("/logout", x="1")
        jar["s"] = old
        assert "name=key" not in ask("/")[1]
        server.shutdown()
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else sys.exit(__doc__)
