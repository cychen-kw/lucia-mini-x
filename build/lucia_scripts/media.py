#!/usr/bin/env python3
"""AirPlay and Bluetooth: the song, remote control of the sender, one volume for sender and speaker, and who gets the speaker.

The music channel takes one program at a time. Whoever started last gets it; the other is paused.

For AirPlay, shairport-sync writes to PIPE. The sender's own remote control (DACP, plain HTTP in the home network) takes the commands.
Standard library only; assistant.py runs it as a thread.   --selftest
"""
import base64, http.client, os, re, subprocess, sys, threading, time

import bluetooth

PIPE = "/tmp/shairport-sync-metadata"
FIRST_MAX = 60                        # a sender that just connected may not make the speaker louder than this (or than it was)
ITEM = re.compile(rb'<item><type>([0-9a-f]{8})</type><code>([0-9a-f]{8})</code><length>\d+</length>'
                  rb'(?:\s*<data encoding="base64">\s*([^<]*)</data>)?\s*</item>')
EMPTY = {"title": "", "artist": "", "album": "", "length": 0, "playing": False, "art": b"", "art_id": 0,
         "ip": "", "port": 0, "token": "", "active": False, "fresh": True}
state = dict(EMPTY)
owner = {"now": "", "held": False}        # "airplay" or "bluetooth"; held: we paused the phone for a question
speaker = {}                          # get(), set(percent), busy()
TEXT = {"minm": "title", "asar": "artist", "asal": "album", "clip": "ip", "acre": "token"}
COMMANDS = {"prev": "previtem", "toggle": "playpause", "next": "nextitem"}


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), "media:", *a, flush=True)


def percent(airplay):
    """AirPlay sends -30 (quiet) to 0 (loud), or -144 for mute; the amp takes tens."""
    return 0 if airplay < -30 else max(10, round((airplay + 30) / 3) * 10)


def wish(new, st):
    """The sender in state st asks for a volume."""
    now = speaker["get"]()
    if st["fresh"] and new > max(now, FIRST_MAX):
        log("first volume %d limited" % new)
        new = max(now, FIRST_MAX)
        tell_volume(new)
    st["fresh"] = False
    if new != now:
        speaker["set"](new)
        if st is state:
            bluetooth.tell_volume(new)


def started(who):
    """who has begun to play: the other one makes room."""
    if owner["now"] == who:
        return
    other, owner["now"] = owner["now"], who
    if who == "airplay":
        if bluetooth.state["addr"]:
            log("AirPlay takes over")
            bluetooth.release()
    elif other == "airplay" and (state["active"] or speaker["busy"]()):
        log("Bluetooth takes over")
        try:
            remote("pause")
            end = time.time() + 2
            while speaker["busy"]() and time.time() < end:
                time.sleep(.1)
        except Exception as e:
            log("AirPlay not paused:", type(e).__name__, e)
        if speaker["busy"]():
            subprocess.run(["killall", "shairport-sync"])     # boot.sh starts it again
            time.sleep(.5)
        bluetooth.take()


def handle(code, data):
    if code in TEXT:
        state[TEXT[code]] = data.decode("utf-8", "replace")[:200]
    elif code == "astm" and len(data) == 4:                   # milliseconds
        state["length"] = int.from_bytes(data, "big") // 1000
    elif code == "dapo" and data.isdigit():
        state["port"] = int(data)
    elif code == "PICT":
        state.update(art=data, art_id=state["art_id"] + 1)
    elif code in ("pbeg", "prsm"):
        state.update(active=True, playing=True)
        started("airplay")
    elif code in ("pfls", "paus"):
        state["playing"] = False
    elif code == "pend":
        end_airplay()
    elif code == "pvol":
        wish(percent(float(data.split(b",")[0])), state)


def end_airplay():
    state.update(EMPTY)
    if owner["now"] == "airplay":
        owner["now"] = ""


def feed(buf):
    """Handles every complete item and returns the rest."""
    end = 0
    for m in ITEM.finditer(buf):
        end = m.end()
        try:
            handle(bytes.fromhex(m[2].decode()).decode("latin1"), base64.b64decode(m[3] or b""))
        except Exception as e:                                # one odd item must not stop the rest
            log("item:", type(e).__name__, e)
    return buf[end:][-(8 << 20):]


def listen():
    while True:
        try:
            with open(PIPE, "rb", buffering=0) as f:          # waits for shairport-sync
                buf = b""
                while True:
                    data = f.read(65536)
                    if not data:
                        break
                    buf = feed(buf + data)
        except OSError:
            pass
        end_airplay()                                         # shairport-sync ended
        time.sleep(1)


def now():
    """For the settings page; None when nothing is connected."""
    bt = bluetooth.state
    if bt["addr"] and (owner["now"] == "bluetooth" or not state["active"] and (bt["playing"] or bt["title"])):
        return {"source": "藍牙", "controls": True, "art": 0, **{k: bt[k] for k in ("title", "artist", "album", "length", "playing")}}
    if not state["active"]:
        return None
    return {"source": "AirPlay", "controls": bool(state["ip"] and state["port"] and state["token"]),
            **{k: state[k] for k in ("title", "artist", "album", "length", "playing")}, "art": state["art_id"] if state["art"] else 0}


def remote(path):
    if not (state["ip"] and state["port"] and state["token"]):
        raise RuntimeError("no remote control")
    c = http.client.HTTPConnection(state["ip"], state["port"], timeout=3)
    try:
        c.request("GET", "/ctrl-int/1/" + path, headers={"Active-Remote": state["token"]})
        code = c.getresponse().status
    finally:
        c.close()
    if code >= 300:
        raise RuntimeError("sender answered %d" % code)


def command(do):
    if (now() or {}).get("source") == "藍牙":
        bluetooth.control(do)
    else:
        remote(COMMANDS[do])


def pause():
    """While the assistant listens and talks. AirPlay is only made silent: not every sender can be started again from here."""
    if bluetooth.state["playing"] and not owner["held"]:
        owner["held"] = True
        bluetooth.control("pause")


def resume():
    if owner["held"]:
        owner["held"] = False
        if bluetooth.state["addr"]:
            bluetooth.control("play")


def tell_volume(new):
    """Moves the slider on the phone or computer, if it lets us."""
    def run():
        try:
            remote("setproperty?dmcp.device-volume=%.1f" % (-30 + .3 * new if new else -144))
        except Exception as e:
            log("volume not sent back:", type(e).__name__, e)
    if state["token"]:
        threading.Thread(target=run, daemon=True).start()
    bluetooth.tell_volume(new)


def start(name, tones, **functions):
    speaker.update(functions)
    threading.Thread(target=listen, daemon=True).start()
    bluetooth.start(started=lambda: threading.Thread(target=started, args=("bluetooth",), daemon=True).start(),
                    volume=lambda v: wish(0 if v <= 0 else min(100, max(10, round(v / 10) * 10)), bluetooth.state), level=speaker["get"], name=name, tones=tones)


def selftest():
    import http.server
    seen, vol = [], [40]

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers["Active-Remote"]))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def item(code, data=b""):
        return b"<item><type>%s</type><code>%s</code><length>%d</length>" % (b"ssnc".hex().encode(), code.encode().hex().encode(), len(data)) + (
            b'\n<data encoding="base64">\n%s</data>' % base64.b64encode(data) if data else b"") + b"</item>\n"
    speaker.update(get=lambda: vol[-1], set=vol.append, busy=lambda: False)
    sent = []
    bluetooth.send = lambda *a: sent.extend(a)
    assert [percent(x) for x in (-144, -30, -29.9, -15, 0)] == [0, 10, 10, 50, 100]
    assert now() is None
    raw = (item("clip", b"127.0.0.1") + item("dapo", str(server.server_port).encode()) + item("acre", b"123") + item("pvol", b"0.00,0,0,0")
           + item("pbeg") + item("minm", "歌<b>".encode()) + item("astm", (193538).to_bytes(4, "big")) + item("PICT", b"\xff\xd8jpg") + item("mper", b"\xff"))
    rest = b""
    for i in range(0, len(raw), 7):                           # arrives in pieces
        rest = feed(rest + raw[i:i + 7])
    assert not rest.strip() and vol == [40, 60], (rest, vol)  # limited the first time only
    n = now()
    assert n["title"] == "歌<b>" and n["length"] == 193 and n["playing"] and n["controls"] and n["art"] == 1
    feed(item("pvol", b"-6.0,0,0,0") + item("pvol", b"-6.1,0,0,0") + item("pfls"))
    assert vol == [40, 60, 80] and not now()["playing"]
    command("next")
    time.sleep(.1)
    assert ("/ctrl-int/1/nextitem", "123") in seen and ("/ctrl-int/1/setproperty?dmcp.device-volume=-12.0", "123") in seen, seen
    bluetooth.state.update(addr="aa", title="B", playing=True)
    started("bluetooth")
    assert ("/ctrl-int/1/pause", "123") in seen and sent == ["A2DP_SINK stop_play", "A2DP_SINK start_play"] and now()["title"] == "B"
    pause(), pause(), resume(), resume(), command("next")
    assert sent[2:] == ["AVRCP_CT pause aa", "AVRCP_CT play aa", "AVRCP_CT fwd aa"], sent
    feed(item("prsm"))
    assert sent[5:] == ["AVRCP_CT pause aa", "A2DP_SINK stop_play"] and now()["source"] == "AirPlay"
    feed(item("pend"))
    bluetooth.state.update(bluetooth.EMPTY)
    assert now() is None and state["fresh"]
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else sys.exit(__doc__)
