#!/usr/bin/env python3
"""AirPlay, Bluetooth and online.py: the song, remote control of the sender, one volume for sender and speaker, who gets the speaker,
and what the voice asked to play.

The music channel takes one program at a time. Whoever started last gets it; the others are paused.

For AirPlay, shairport-sync writes to PIPE. The sender's own remote control (DACP, plain HTTP in the home network) takes the commands.
Standard library only; assistant.py runs it as a thread.   --selftest
"""
import base64, http.client, os, re, subprocess, sys, threading, time

import bluetooth, online

PIPE = "/tmp/shairport-sync-metadata"
FIRST_MAX = 60                        # a sender that just connected may not make the speaker louder than this (or than it was)
ITEM = re.compile(rb'<item><type>([0-9a-f]{8})</type><code>([0-9a-f]{8})</code><length>\d+</length>'
                  rb'(?:\s*<data encoding="base64">\s*([^<]*)</data>)?\s*</item>')
EMPTY = {"title": "", "artist": "", "album": "", "length": 0, "playing": False, "art": b"", "art_id": 0,
         "ip": "", "port": 0, "token": "", "active": False, "fresh": True}
state = dict(EMPTY)
owner = {"now": "", "held": "", "released": False}        # "airplay", "bluetooth" or "online"; held: who goes on after a question; released: Bluetooth has to take() again
ECHO_S = 2.5                          # a phone answers our volume with the nearest one it knows, e.g. 37.5 for 35: not a wish
told = {}                             # what we sent last to AirPlay (True) and Bluetooth (False), and when
speaker = {}                          # get(), set(percent), busy()
TEXT = {"minm": "title", "asar": "artist", "asal": "album", "clip": "ip", "acre": "token"}
ORDER = re.compile(r"\[\[\s*(song|podcast|pause|resume|next|prev)\b\s*([^\[\]|]*?)\s*(?:\|\s*([^\[\]]*?)\s*)?\]\]")       # see ai.PLAY
COMMANDS = {"prev": "previtem", "toggle": "playpause", "next": "nextitem"}


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), "media:", *a, flush=True)


def percent(airplay):
    """AirPlay sends -30 (quiet) to 0 (loud), or -144 for mute; we take steps of 5."""
    return 0 if airplay < -30 else max(5, round((airplay + 30) / 1.5) * 5)


def wish(new, st):
    """The sender in state st asks for a volume."""
    now = speaker["get"]()
    last, at = told.get(st is state, (0, -99))
    if not st["fresh"] and abs(new - last) <= 5 and time.monotonic() - at < ECHO_S:
        return
    if st["fresh"] and new > max(now, FIRST_MAX):
        log("first volume %d limited" % new)
        new = max(now, FIRST_MAX)
        tell_volume(new)
    st["fresh"] = False
    if new != now:
        speaker["set"](new)
        if st is state:
            tell_bluetooth(new)


def started(who):
    """who has begun to play: the others make room."""
    if owner["now"] == who:
        return
    other, owner["now"] = owner["now"], who
    log(who, "takes over")
    if who != "online":
        online.pause()
    if who != "bluetooth" and bluetooth.state["addr"]:
        bluetooth.release()
        owner["released"] = True
    if who != "airplay" and (state["active"] or other == "airplay" and speaker["busy"]()):
        try:
            remote("pause")
        except Exception as e:
            log("AirPlay not paused:", type(e).__name__, e)
    if who == "bluetooth":
        if other == "airplay":
            free()
        if other or owner["released"]:
            owner["released"] = False
            bluetooth.take()
    elif who == "online":
        free()


def free():
    """Waits until the speaker is free; AirPlay may need force."""
    end = time.time() + 2
    while speaker["busy"]() and time.time() < end:
        time.sleep(.1)
    if speaker["busy"]():
        subprocess.run(["killall", "shairport-sync"])         # boot.sh starts it again
        time.sleep(.5)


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
    if online.state["active"] and (owner["now"] == "online" or not state["active"] and not bt["playing"]):
        return online.now()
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
    source = (now() or {}).get("source")
    if source in ("YouTube Music", "Podcast"):
        if do == "toggle":
            online.pause() or online.resume()
        else:
            online.skip(1 if do == "next" else -1)
    elif source == "藍牙":
        bluetooth.control(do)
    else:
        remote(COMMANDS[do])


def pause():
    """While the assistant listens and talks. AirPlay is only made silent: not every sender can be started again from here."""
    if online.pause():
        owner["held"] = "online"
    elif bluetooth.state["playing"] and not owner["held"]:
        owner["held"] = "bluetooth"
        bluetooth.control("pause")


def resume():
    held, owner["held"] = owner["held"], ""
    if held == "online":
        online.resume()
    elif held and bluetooth.state["addr"]:
        bluetooth.control("play")


def voice(text):
    """The answer of the AI. If it is an order (see ai.PLAY), carries it out and returns what to say instead.
    The sound itself starts in resume(), after that sentence."""
    m = ORDER.search(text)
    if not m:
        return text
    do, what, which = m.groups()
    log("voice:", do)
    try:
        if do in ("song", "podcast"):
            if not what:
                return "想聽什麼呢？請再說一次。"
            said = online.ask_song(what) if do == "song" else online.ask_podcast(what, which or "")
            if not said:
                return "找不到%s，換個說法試試看。" % what
            owner["held"] = "online"
            return said
        n = now()
        if not n:
            return "現在沒有播放的內容。"
        if n["source"] == "AirPlay":
            remote({**COMMANDS, "pause": "pause", "resume": "play"}[do])
        elif n["source"] == "藍牙":
            if do in ("next", "prev"):
                bluetooth.control(do)
            owner["held"] = "" if do == "pause" else "bluetooth"
        else:
            if do in ("next", "prev"):
                online.skip(1 if do == "next" else -1, False)
            owner["held"] = "" if do == "pause" else "online"
        return {"pause": "好，已暫停。", "resume": "好，繼續播放。", "next": "好，下一首。", "prev": "好，上一首。"}[do]
    except Exception as e:
        log("voice:", type(e).__name__, e)
        return "沒有成功，請稍後再試一次。"


def tell_bluetooth(new):
    told[False] = new, time.monotonic()
    bluetooth.tell_volume(new)


def tell_volume(new):
    """Moves the slider on the phone or computer, if it lets us."""
    def run():
        try:
            remote("setproperty?dmcp.device-volume=%.1f" % (-30 + .3 * new if new else -144))
        except Exception as e:
            log("volume not sent back:", type(e).__name__, e)
    if state["token"]:
        told[True] = new, time.monotonic()
        threading.Thread(target=run, daemon=True).start()
    tell_bluetooth(new)


def start(name, tones, **functions):
    speaker.update(functions)
    online.start(started=lambda: started("online"), failed=lambda: tones("end"))
    threading.Thread(target=listen, daemon=True).start()
    bluetooth.start(started=lambda: threading.Thread(target=started, args=("bluetooth",), daemon=True).start(),
                    volume=lambda v: wish(0 if v <= 0 else min(100, max(5, round(v / 5) * 5)), bluetooth.state), level=speaker["get"], name=name, tones=tones)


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
    assert [percent(x) for x in (-144, -30, -29.9, -15, 0)] == [0, 5, 5, 50, 100]
    assert now() is None
    raw = (item("clip", b"127.0.0.1") + item("dapo", str(server.server_port).encode()) + item("acre", b"123") + item("pvol", b"0.00,0,0,0")
           + item("pbeg") + item("minm", "歌<b>".encode()) + item("astm", (193538).to_bytes(4, "big")) + item("PICT", b"\xff\xd8jpg") + item("mper", b"\xff"))
    rest = b""
    for i in range(0, len(raw), 7):                           # arrives in pieces
        rest = feed(rest + raw[i:i + 7])
    assert not rest.strip() and vol == [40, 60], (rest, vol)  # limited the first time only
    n = now()
    assert n["title"] == "歌<b>" and n["length"] == 193 and n["playing"] and n["controls"] and n["art"] == 1
    tell_volume(55)
    feed(item("pvol", b"-12.0,0,0,0"))                        # its answer to 55, not a wish
    assert vol == [40, 60]
    told.clear()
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
    assert voice("今天是晴天") == "今天是晴天" and voice("[[pause]]") == "好，已暫停。" and seen[-1][0] == "/ctrl-int/1/pause"
    songs = [{"kind": "song", "id": "x", "title": t, "artist": "", "length": 9, "cover": ""} for t in "ABC"]
    online.work = lambda turn: started("online")              # no sound
    online.prepare = lambda item: None
    online.ask_song = lambda words: online.load(songs, 0, False) or words
    del sent[:]
    assert voice("好的 [[song 周杰倫 晴天]]") == "周杰倫 晴天" and now()["source"] == "AirPlay"
    resume()
    time.sleep(.2)
    assert owner["now"] == "online" and now()["title"] == "A" and now()["playing"] and sent == ["AVRCP_CT pause aa", "A2DP_SINK stop_play"], sent
    pause(), voice("[[next]]"), resume()
    assert now()["title"] == "B" and now()["playing"]
    pause(), voice("[[pause]]"), resume()
    assert not now()["playing"]
    command("toggle")
    assert now()["playing"]
    feed(item("pend"))
    started("bluetooth")
    assert sent[2:] == ["A2DP_SINK stop_play", "A2DP_SINK start_play"] and not online.state["playing"], sent
    bluetooth.state.update(bluetooth.EMPTY)
    assert now()["title"] == "B"                              # still there to go on
    online.ask_podcast = lambda *a: did.append(a) or ""
    did = []
    assert "找不到" in voice("[[podcast 股癌|第 500 集]]") and did == [("股癌", "第 500 集")]
    online.stop()
    assert now() is None and state["fresh"] and "沒有播放" in voice("[[next]]")
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else sys.exit(__doc__)
