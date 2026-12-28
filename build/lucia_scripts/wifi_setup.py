#!/usr/bin/env python3
"""Wi-Fi setup prototype: opens the "Lucia-Setup-XXXXXX" hotspot (no password) with a captive web page.

Runs in the Alpine chroot as root; assistant.py starts it (voice key held 5 s, or no Wi-Fi saved).
ap0 and wlan0 work side by side, so the page stays up while the new network is being tried.
The old network is only replaced once the new one has an IP address.
  --make-voice  render the spoken prompts (needs internet and a Gemini key)     --selftest
"""
import array, fcntl, hashlib, html, http.server, os, re, secrets, signal, socket, socketserver, subprocess, sys, threading, time, urllib.parse, wave

DIR = "/data/lucia/"
CONF, NEW_CONF, PASS_FILE = DIR + "wpa_supplicant.conf", DIR + "wpa_supplicant.new", DIR + "setup_password"
SERIAL_FILE = "/data/factory/serial.txt"
HOST = "/proc/1/root"                          # Wi-Fi tools live in the stock system
IP, NET = "10.77.0.1", "10.77.0."
NAME_FILE = DIR + "name"                                  # the owner's name for AirPlay and Bluetooth; boot.sh reads it too
TIMEOUT_S = 600                                # give up if a working network is saved
VOICE = {
    "connect": "請用手機連接 Lucia Setup 這個無線網路。",
    "page": "連上後，手機會跳出設定頁面。",
    "ok": "設定完成，已經連上網路。",
    "fail": "沒有連上網路，請在手機上再試一次。",
    "closed": "已離開網路設定。",
    "reset_ask": "要恢復原廠設定嗎？確定的話，請按一下語音鍵。要取消，請按其他按鍵。",
    "reset_done": "好的，正在恢復原廠設定。",
    "reset_cancel": "已取消，設定沒有變更。",
}
state = {"ip": "", "busy": False, "ok": False, "msg": "", "nets": [], "seen": time.time()}
lock = threading.Lock()


def host(*cmd, **kw):
    return subprocess.run(("chroot", HOST) + cmd, capture_output=True, text=True, **kw)


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), "setup:", *a, flush=True)


player = None


def say(*names, wait=False):
    """Plays prompts back to back, cutting off whatever was still talking."""
    global player
    if player:
        player.kill()
        player.wait()
        player = None
    try:
        with wave.open("/tmp/say.wav", "wb") as out:
            for k, name in enumerate(names):
                with wave.open(DIR + "voice/%s.wav" % name) as f:
                    if k == 0:
                        out.setparams(f.getparams())
                    out.writeframes(f.readframes(f.getnframes()))
    except OSError as e:
        return log("no prompt:", e)
    player = subprocess.Popen(["aplay", "-q", "-D", "voice", "/tmp/say.wav"])
    if wait:
        player.wait()


def usable(serial):
    """Digits only: anything else is not a factory number."""
    return serial if re.fullmatch(r"[0-9]{8,20}", serial) else None


def hotspot_name(mac=None):
    """Lucia-Setup- and six characters that tell two speakers apart. They come from the system serial (LCA + Wi-Fi MAC), which is
    on the air anyway. Never from the factory number: six characters would be enough to work out the first password."""
    try:
        if mac is None:
            with open("/sys/class/net/wlan0/address") as f:
                mac = f.read()
        serial = "LCA" + mac.strip().replace(":", "").upper()
        return "Lucia-Setup-" + hashlib.sha256(serial.encode()).hexdigest()[:6].upper()
    except OSError:
        return "Lucia-Setup"


def default_password():
    """First password of the settings page (admin.py): the factory number of this speaker, or a random one kept in PASS_FILE if that will not do."""
    for path in (SERIAL_FILE, PASS_FILE):
        try:
            with open(path) as f:
                pw = usable(f.read().strip())
        except (OSError, UnicodeDecodeError):
            continue
        if pw:
            return pw
    pw = "%08d" % secrets.randbelow(10**8)
    with open(os.open(PASS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(pw)
    return pw


def parse_scan(text):
    """iw scan output -> [(ssid bytes, dBm, 'open' | 'psk' | 'unsupported')], strongest first."""
    best = {}
    for bss in re.split(r"(?m)^BSS ", text)[1:]:
        m = re.search(r"(?m)^\tSSID: (.+)$", bss)
        if not m:
            continue
        ssid = re.sub(rb"\\x([0-9a-f]{2})", lambda x: bytes([int(x[1], 16)]), m[1].encode())
        if not ssid.strip(b"\0"):
            continue
        sig = float(re.search(r"signal: (-?[\d.]+)", bss)[1])
        auth = " ".join(re.findall(r"Authentication suites: (.*)", bss))
        kind = "psk" if "PSK" in auth else "unsupported" if auth or "Privacy" in bss else "open"
        if ssid not in best or sig > best[ssid][1]:
            best[ssid] = (ssid, sig, kind)
    return sorted(best.values(), key=lambda n: -n[1])


def make_conf(ssid, pw):
    """Only hex goes into the file, so no name or password can inject config lines."""
    if not 1 <= len(ssid) <= 32:
        raise ValueError("Wi-Fi 名稱長度不對")
    if pw and not 8 <= len(pw) <= 63:
        raise ValueError("Wi-Fi 密碼應為 8 到 63 個字")
    auth = "psk=%s\n    key_mgmt=WPA-PSK" % hashlib.pbkdf2_hmac("sha1", pw, ssid, 4096, 32).hex() if pw else "key_mgmt=NONE"
    return ("ctrl_interface=/tmp/wpa_supplicant\nupdate_config=1\n\nnetwork={\n    ssid=%s\n    scan_ssid=1\n    %s\n}\n"
            % (ssid.hex(), auth))


def join(conf):
    """Connect wlan0. Returns '' or the reason it failed."""
    host("killall", "wpa_supplicant", "udhcpc")
    time.sleep(1)
    host("ifconfig", "wlan0", "0.0.0.0", "up")
    host("wpa_supplicant", "-B", "-i", "wlan0", "-c", conf, "-D", "nl80211")
    end, wrong = time.time() + 25, False
    while time.time() < end:
        cli = lambda what: host("wpa_cli", "-i", "wlan0", "-p", "/tmp/wpa_supplicant", what).stdout
        if "wpa_state=COMPLETED" in cli("status"):
            break
        if "TEMP-DISABLED" in cli("list_networks"):
            wrong = True
            break
        time.sleep(0.5)
    else:
        return "找不到這個 Wi-Fi，或訊號太弱。"
    if wrong:
        return "連不上，密碼可能不對。"
    host("udhcpc", "-i", "wlan0", "-b", "-p", "/run/udhcpc.wlan0.pid", "-t", "10", timeout=60)
    m = re.search(r"inet (?:addr:)?([\d.]+)", host("ifconfig", "wlan0").stdout)
    if not m:
        return "已連上 Wi-Fi，但路由器沒有分配網路位址。"
    state["ip"] = m[1]
    return ""


def try_network(ssid, pw):
    try:
        with open(os.open(NEW_CONF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(make_conf(ssid, pw))
            f.flush()
            os.fsync(f.fileno())
        err = join(NEW_CONF)
        if not err:
            os.replace(NEW_CONF, CONF)
            state["ok"] = True
        elif os.path.exists(CONF):
            join(CONF)
    except Exception as e:
        log("failed:", type(e).__name__, e)
        err = str(e) if isinstance(e, ValueError) else "發生錯誤，請再試一次。"
    finally:
        if os.path.exists(NEW_CONF):
            os.remove(NEW_CONF)
    log("connected" if state["ok"] else "not connected: " + err)
    state.update(msg=err, busy=False, seen=time.time())
    if err:
        say("fail")


LIGHT = "--bg:#f4f6f9;--card:#fff;--line:#d9dee6;--edge:#78849a;--rail:#cfd6e0;--ink:#1c2430;--soft:#556071;--blue:#1d4ed8;--fill:#1d4ed8;--tint:#e6edfd;--good:#17693a;--goodbg:#e2f3e8;--bad:#b3261e;--badbg:#fce8e6"
DARK = "--bg:#11151b;--card:#1a2029;--line:#2f3844;--edge:#76839a;--rail:#46525f;--ink:#e7ebf1;--soft:#a7b1bf;--blue:#93b4ff;--fill:#2f62dc;--tint:#22304d;--good:#84d3a0;--goodbg:#17301f;--bad:#ffaaa2;--badbg:#3c1e1c"
CSS = (":root{color-scheme:light;" + LIGHT + "}@media(prefers-color-scheme:dark){:root:not([data-theme=light]){color-scheme:dark;" + DARK + "}}"
       ":root[data-theme=dark]{color-scheme:dark;" + DARK + "}" """
*{box-sizing:border-box}[hidden]{display:none!important}::selection{background:var(--fill);color:#fff}
body{margin:0;font:1rem/1.55 system-ui,-apple-system,"PingFang TC","Noto Sans TC",sans-serif;color:var(--ink);background:var(--bg);accent-color:var(--fill);caret-color:var(--blue)}
.solo{max-width:27rem;margin:0 auto;padding:2.5rem 1.25rem}
h1{font-size:1.5rem;line-height:1.3;margin:0 0 1.25rem;text-wrap:balance}h2{font-size:1.0625rem;margin:2rem 0 .625rem}p{margin:.75rem 0}
a{color:var(--blue);text-underline-offset:.2em}small,.soft{color:var(--soft);font-size:.875rem}
label{display:block;margin:1rem 0 .375rem;font-weight:500}
input,select,textarea,button{font:inherit;color:inherit}
input:not([type=radio],[type=checkbox],[type=range]),select,textarea{width:100%;min-height:2.75rem;padding:.5rem .75rem;border:1px solid var(--edge);border-radius:.5rem;background:var(--card)}
select{appearance:none;padding-right:2.5rem;background:var(--card) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%2378849a' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M6 9l6 6 6-6'/%3E%3C/svg%3E") no-repeat right .75rem center/1.125rem}
input::placeholder,textarea::placeholder{color:var(--soft);opacity:1}textarea{display:block;resize:vertical}
button{min-height:2.75rem;padding:.5rem 1.25rem;border:1px solid var(--fill);border-radius:.5rem;background:var(--fill);color:#fff;font-weight:600;cursor:pointer;transition:filter .15s,background-color .15s}
button:hover{filter:brightness(1.12)}button:active{filter:brightness(.92)}button:disabled{opacity:.6;cursor:default;filter:none}
button.plain{background:var(--card);color:var(--ink);border-color:var(--edge)}button.plain:hover{background:var(--tint);filter:none}button.danger{color:var(--bad)}
:focus-visible{outline:3px solid var(--blue);outline-offset:2px}
.ok,.err{padding:.75rem 1rem;border-radius:.5rem;margin:0 0 1.25rem}.ok{background:var(--goodbg);color:var(--good)}.err{background:var(--badbg);color:var(--bad)}
.solo button{width:100%;margin-top:1.5rem}@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}""")


def page(body, refresh="", title="網路設定", head=""):
    """One look for the hotspot pages here and the settings pages in admin.py."""
    return ("<!doctype html><html lang=zh-Hant><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "%s<title>Lucia mini X %s</title><style>%s</style>%s%s" % (
                refresh, title, CSS, head, body if head else "<main class=solo>" + body + "</main>")).encode()


def form():
    opts = "".join("<option value='%s'%s>%s%s</option>" % (
        s.hex(), " disabled" if k == "unsupported" else "", html.escape(s.decode("utf-8", "replace")),
        {"open": "（不需密碼）", "unsupported": "（不支援的加密）"}.get(k, "")) for s, _, k in state["nets"])
    return page("<h1>讓 Lucia mini X 連上 Wi-Fi</h1>%s<form method=post action=/connect>"
                "<label for=s>選擇家裡的 Wi-Fi</label><select id=s name=ssid>%s<option value=''>其他（自行輸入）</option></select>"
                "<label for=o>找不到時，自行輸入名稱</label><input id=o name=other maxlength=32 autocapitalize=none autocorrect=off>"
                "<label for=p>Wi-Fi 密碼</label><input id=p name=pw maxlength=63 autocapitalize=none autocorrect=off autocomplete=off>"
                "<button>連線</button></form><p><a href=/scan>重新搜尋</a>　只支援 2.4 GHz 的 Wi-Fi。</p>"
                "<p>連上後，可用瀏覽器開 <b>http://lucia-mini.local</b> 設定語音助理。"
                % ("<p class=err role=alert>%s</p>" % html.escape(state["msg"]) if state["msg"] else "", opts))


class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):                               # the stock one looks up its own name: slow when offline
        # admin.py has port 80 on every address; the more specific hotspot address wins
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 15

    def reply(self, body, code=200, **headers):
        self.send_response(code)
        for k, v in {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(body)),
                     "Cache-Control": "no-store", **headers}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def go(self, path):
        self.reply(b"", 302, Location="http://%s%s" % (IP, path))

    def do_GET(self):
        if self.headers.get("Host", "").split(":")[0] != IP:
            log("probe from phone:", self.headers.get("Host", "")[:60])
            return self.go("/")                          # phones' "is there internet?" probes land here
        state["seen"] = time.time()
        if state["ok"]:
            return self.reply(page("<h1>設定完成</h1><p>Lucia mini X 已經連上網路。這個設定用的 Wi-Fi 會自動關閉，手機會回到原本的網路。</p>"
                                   "<p>要使用語音助理，請在手機回到家裡的網路後，用瀏覽器開 <b>http://%s</b> 或 <b>http://lucia-mini.local</b>，"
                                   "填入自己的 AI 金鑰。" % html.escape(state["ip"])))
        if state["busy"]:
            return self.reply(page("<h1>連線中…</h1><p>大約需要 10 到 30 秒，請留在這個頁面。",
                                   "<meta http-equiv=refresh content=2>"))
        if self.path == "/scan":
            scan()
            return self.go("/")
        log("page shown")
        self.reply(form())

    def do_POST(self):
        n = self.headers.get("Content-Length", "")
        if self.path != "/connect" or not n.isdigit() or int(n) > 2000:
            return self.reply(b"", 400)
        q = dict(urllib.parse.parse_qsl(self.rfile.read(int(n)).decode("utf-8", "replace")))
        try:
            ssid = bytes.fromhex(q.get("ssid", "")) or q.get("other", "").encode()
            pw = q.get("pw", "").encode()
            make_conf(ssid, pw)
        except ValueError as e:
            state["msg"] = str(e)
            return self.go("/")
        with lock:
            if not state["busy"] and not state["ok"]:
                state.update(busy=True, msg="")
                threading.Thread(target=try_network, args=(ssid, pw), daemon=True).start()
        self.go("/")

    def log_message(self, *a):
        pass


def scan():
    for _ in range(3):
        nets = parse_scan(host("iw", "dev", "wlan0", "scan").stdout)
        if nets:
            state["nets"] = nets
            return
        time.sleep(1)


def firewall(on):
    """The hotspot is open to anybody nearby: let them reach the setup page, not SSH or AirPlay."""
    for tool in ("iptables", "ip6tables"):
        for hook in ("INPUT", "FORWARD"):
            while host(tool, "-D", hook, "-i", "ap0", "-j", "LUCIA").returncode == 0:
                pass
        host(tool, "-F", "LUCIA")
        host(tool, "-X", "LUCIA")
        if not on:
            continue
        rules = [("-N", "LUCIA")]
        if tool == "iptables":
            rules += [("-A", "LUCIA", "-d", IP, "-p", "tcp", "--dport", "80", "-j", "ACCEPT"),
                      ("-A", "LUCIA", "-p", "udp", "--dport", "53", "-j", "ACCEPT"),
                      ("-A", "LUCIA", "-p", "udp", "--dport", "67", "-j", "ACCEPT"),
                      ("-A", "LUCIA", "-p", "tcp", "-j", "REJECT", "--reject-with", "tcp-reset")]   # quick no to https probes
        rules += [("-A", "LUCIA", "-j", "DROP"), ("-I", "INPUT", "-i", "ap0", "-j", "LUCIA"),
                  ("-I", "FORWARD", "-i", "ap0", "-j", "LUCIA")]
        for rule in rules:
            r = host(tool, *rule)
            if r.returncode:
                raise RuntimeError("%s %s: %s" % (tool, " ".join(rule), r.stderr.strip()))


def main():
    guard = open("/tmp/wifi_setup.lock", "w")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("already running")
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    run = HOST + "/run/lucia-setup"
    os.makedirs(run, 0o700, exist_ok=True)
    procs = []
    try:
        host("ifconfig", "wlan0", "up")
        scan()
        log("%d networks found" % len(state["nets"]))
        firewall(True)                                    # raises, so no hotspot without it
        with open("/dev/wmtWifi", "w") as f:              # vendor driver: creates ap0 next to wlan0
            f.write("AP")
        for _ in range(20):
            if os.path.isdir("/sys/class/net/ap0"):
                break
            time.sleep(0.5)
        with open(os.open(run + "/hostapd.conf", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write("interface=ap0\ndriver=nl80211\nssid=%s\nhw_mode=g\nchannel=6\nwmm_enabled=1\nieee80211n=1\nauth_algs=1\n" % hotspot_name())
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        procs.append(subprocess.Popen(["chroot", HOST, "hostapd", "/run/lucia-setup/hostapd.conf"], **quiet))
        time.sleep(2)
        host("ifconfig", "ap0", IP, "netmask", "255.255.255.0", "up")
        procs.append(subprocess.Popen([
            "chroot", HOST, "dnsmasq", "-k", "-C", "/dev/null", "-i", "ap0", "-z", "-I", "lo", "-u", "root", "-R", "-h",
            "-K", "-5",                                   # answer phones at once: no 3 s address probe, refuse old leases
            "-A", "/#/" + IP, "-F", NET + "20," + NET + "99,1h", "-l", "/run/lucia-setup/leases", "-x", "/run/lucia-setup/dns.pid"], **quiet))
        server = Server((IP, 80), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        time.sleep(1)
        if any(p.poll() is not None for p in procs):
            raise RuntimeError("hotspot did not start")
        log("hotspot open")
        say("connect", "page")
        while not state["ok"]:
            time.sleep(0.5)
            if not state["busy"] and os.path.exists(CONF) and time.time() - state["seen"] > TIMEOUT_S:
                log("nobody finished the setup")
                break
        if state["ok"]:
            say("ok")
            time.sleep(8)                                 # let the phone load the "done" page
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for p in procs:
            p.terminate()
        host("ifconfig", "ap0", "0.0.0.0", "down")
        firewall(False)
        if state["busy"] and os.path.exists(CONF):        # interrupted halfway: back to the saved network
            join(CONF)
        if os.path.exists(NEW_CONF):
            os.remove(NEW_CONF)
        log("hotspot closed")
        if not state["ok"]:
            say("closed")


def split_take(pcm, texts):
    """Cut one recording (24 kHz s16) at its longest pauses. None if the pieces do not fit the texts."""
    a = array.array("h", pcm[:len(pcm) & ~1])
    quiet = [sum(v * v for v in a[k:k + 240]) < 240 * 130 ** 2 for k in range(0, len(a) - 239, 240)]    # 10 ms steps
    gaps, start, last = [], None, -99
    for k, q in enumerate(quiet):
        if q:
            if start is None or k - last > 5:              # a click under 50 ms does not end a pause
                if start is not None:
                    gaps.append((last - start, start, last))
                start = k
            last = k
    if start is not None:
        gaps.append((last - start, start, last))
    gaps = [g for g in gaps if g[1] > 0 and g[2] < len(quiet) - 1]
    cuts = sorted(g[1:] for g in sorted(gaps)[-(len(texts) - 1):])
    edges = [0] + [x for g in cuts for x in g] + [len(quiet)]
    parts = [(edges[k], edges[k + 1]) for k in range(0, len(edges), 2)]
    if len(parts) != len(texts):
        return None
    pace = [(e - b) / len(t) for (b, e), t in zip(parts, texts)]
    mid = sorted(pace)[len(pace) // 2]
    if not all(0.6 < p / mid < 1.6 for p in pace):
        return None
    return [a[max(0, b - 5) * 240:(e + 8) * 240].tobytes() for b, e in parts]


def split_prompts(pcm):
    """One recording -> {name: pcm}"""
    parts = split_take(pcm, list(VOICE.values()))
    return parts and dict(zip(VOICE, parts))


def script():
    return " <long pause> \n\n".join(VOICE.values())


def make_voice():
    """All prompts in a single recording: separate requests come back sounding like different people."""
    sys.path.insert(0, DIR)
    import ai
    for _ in range(4):
        parts = split_prompts(b"".join(ai.gemini_say(ai.load()["gemini_key"], script(), "gemini-3.8-flash-tts")))   # steadier voice than Lite
        if parts:
            return save_voice(parts)
        print("pauses unclear, recording again")
    sys.exit("could not split the recording; old prompts kept")


def save_voice(parts):
    sys.path.insert(0, DIR)
    import assistant as a
    os.makedirs(DIR + "voice", exist_ok=True)
    for name, pcm in parts.items():
        lead = bytes(4 * 4800)
        with wave.open(DIR + "voice/%s.wav" % name, "wb") as w:
            w.setnchannels(1); w.setsampwidth(4); w.setframerate(48000)
            w.writeframes(lead + a.upsample(pcm, 0)[0] + lead)
        print(name, "%.1fs" % (len(pcm) / 48000))


def selftest():
    text = ("BSS aa(on wlan0)\n\tcapability: ESS Privacy (0x1)\n\tsignal: -70.00 dBm\n\tSSID: \\xe5\\xae\\xb6 a\\x5cb\n"
            "\tRSN:\t * Version: 1\n\t\t * Authentication suites: PSK\n"
            "BSS bb(on wlan0)\n\tcapability: ESS (0x1)\n\tsignal: -40.00 dBm\n\tSSID: <b>'x\n"
            "BSS cc(on wlan0)\n\tcapability: ESS Privacy (0x1)\n\tsignal: -50.00 dBm\n\tSSID: w3\n\t\t * Authentication suites: SAE\n"
            "BSS dd(on wlan0)\n\tsignal: -50.00 dBm\n\tSSID: \\x00\\x00\nBSS ee(on wlan0)\n\tsignal: -50.00 dBm\n\tSSID: \n")
    assert re.fullmatch("Lucia-Setup-[0-9A-F]{6}", hotspot_name("aa:bb:cc:00:11:22\n")) and hotspot_name("aa:bb:cc:00:11:22") != hotspot_name("aa:bb:cc:00:11:23")
    state["nets"] = nets = parse_scan(text)
    assert nets == [(b"<b>'x", -40.0, "open"), (b"w3", -50.0, "unsupported"), ("家 a\\b".encode(), -70.0, "psk")], nets
    assert b"<b>'x" not in form()
    # IEEE 802.11i test vector
    assert "psk=f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e" in make_conf(b"IEEE", b"password")
    c = make_conf(b'x"\n}\nnetwork={', b'12345678"\n}')
    assert c.count("network={") == 1 and c.count("}") == 1
    for bad in ((b"", b""), (b"x" * 33, b""), (b"x", b"short"), (b"x", b"y" * 64)):
        try:
            make_conf(*bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    tone, hush = lambda n: array.array("h", [3000, -3000] * (12 * n)).tobytes(), lambda n: bytes(48 * n)    # n ms
    take = tone(900) + hush(300) + tone(900) + hush(900) + tone(1000) + hush(450) + tone(1) + hush(450) + tone(2000)
    got = split_take(take, ["x" * 10, "x" * 5, "x" * 10])
    assert all(abs(len(p) / 48000 - want) < 0.2 for p, want in zip(got, (2.1, 1.0, 2.0))), [len(p) / 48000 for p in got]
    assert split_take(take, ["x", "x" * 5, "x" * 10]) is None and split_take(tone(500), ["x", "y"]) is None
    assert usable("123456789") and not usable("1234567") and not usable("LCA12345678") and not usable("")
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else make_voice() if "--make-voice" in sys.argv else main()
