#!/usr/bin/env python3
"""Bluetooth speaker for phones, on top of the stock MediaTek service.

btservice (stock system) does the radio and plays to the ALSA name "main"; btmw-rpc-test, its command line client, takes our
commands and prints what happens. The speaker can only be found while pairing. Phones that connect then are remembered in
KNOWN_FILE; any other is thrown out. OFF_FILE keeps the whole service stopped. Calls (HFP) are off. Standard library only; a thread of assistant.py.   --selftest
"""
import os, pty, re, select, subprocess, sys, threading, time, tty

DIR, HOST = "/data/lucia/", "/proc/1/root"
KNOWN_FILE = DIR + "bluetooth"
OFF_FILE = DIR + "bluetooth_off"
UNIT = "76xx_root_btservice.service"
PAIR_S = 180
TRACE = "/tmp/bluetooth.log"
# btservice opens "main", which on this speaker would be the silent hw:0,0. Same channel and volume control as "music" in asound.conf.
ALSA = """ctl.hw { @args [ CARD ] @args.CARD { type integer default 0 } type hw card $CARD }
pcm.main { type plug slave { rate 44100 pcm { type softvol slave { pcm { type hw card 0 device 6 } } control { name "Music" card 0 } } } }
"""
# The stock library tells phones that we know version 1.3 of the remote control and no volume, so they never send theirs.
# What to change in it, as (old, new) machine code. Each old one must be there exactly once.
LIB = "libbluetooth.default.so"
PATCH = [(bytes.fromhex(a), bytes.fromhex(b)) for a, b in (
    # speaker role: feature flags 0x824a -> 0x824b, "can be controlled", as the sender role has
    ("4a1208e31200a0e3f685feeb0b3101e3", "4b1208e31200a0e3f685feeb0b3101e3"),
    # connections: also take commands (role 1), not only answers; the mask 6 dropped it
    ("7330efe6063003e27330efe623304be5", "7330efe6073003e27330efe623304be5"),
    # events we can report: none -> one, "volume changed"; the list pointer now points at a byte 0x0d elsewhere in the library
    ("0600f0035802000200080000e4c02000fcc02000", "0600f0035802000201080000e4c02000938c2000"),
    # record 0x110c: also for the speaker role, version 0x103 -> 0x104, category 2 (volume)
    ("ba315be10a2101e3020053e11a00001a0030a0e3bc314be1033100e3bc314be10c389fe5033094e7003093e5ba10d3e1",
     "ba315be10a2101e3020053e10000a0e10030a0e3bc314be1043100e3bc314be10c389fe5033094e7003093e50210a0e3"),
    # record 0x110e: version 0x103 -> 0x104, categories 1 and 2
    ("0030a0e3be314be1033100e3be314be1dc319fe5033094e7003093e5b800d3e1",
     "0030a0e3be314be1043100e3be314be1dc319fe5033094e7003093e50300a0e3"))]
EVENT = re.compile(r"addr=([0-9a-fA-F:]*), event=\d+, BT_(\w+)")
VALUE = re.compile(r"<D> (title|artist|album|position|play_status|volume)\((.*)\) *$")
ADDR = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
CONTROL = {"prev": "bwd", "next": "fwd", "play": "play", "pause": "pause"}
EMPTY = {"title": "", "artist": "", "album": "", "length": 0, "playing": False, "addr": "", "fresh": True}
state = dict(EMPTY)
run = {"fd": None, "ready": False, "until": 0, "event": "", "pair": False}     # pair: as soon as it is ready
hooks = {}                            # started(), volume(percent), level(), name(), tones(kind)
write_lock = threading.Lock()


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), "bluetooth:", *a, flush=True)


def trace(line):
    """For finding faults: the last events, without addresses and songs."""
    if "<D>" in line and ("volume(" in line or not VALUE.search(line)) or "RPC_" in line or "<E>" in line:
        old = os.path.exists(TRACE) and os.path.getsize(TRACE) < 200000
        with open(TRACE, "a" if old else "w") as f:
            f.write(time.strftime("%H:%M:%S ") + ADDR.sub("(phone)", line) + "\n")


def send(*lines):
    with write_lock:
        for line in lines:
            if run["fd"] is None:
                return
            os.write(run["fd"], ("MW_RPC_%s\n" % line).encode())
            time.sleep(.15)


def known():
    try:
        with open(KNOWN_FILE) as f:
            return ADDR.findall(f.read())
    except OSError:
        return []


def remember(addr):
    with open(os.open(KNOWN_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write("\n".join([a for a in known() if a != addr] + [addr]) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(KNOWN_FILE + ".tmp", KNOWN_FILE)


def forget():
    """Factory reset."""
    pair(False)
    for addr in known():
        send("A2DP_SINK disconnect " + addr, "GAP unpair " + addr)
    if os.path.exists(KNOWN_FILE):
        os.remove(KNOWN_FILE)


def enabled():
    return not os.path.exists(OFF_FILE)


def switch(on):
    """Stays that way after a restart. loop() and session() notice it within a second."""
    if on == enabled():
        return
    log("switched", "on" if on else "off")
    if on:
        os.remove(OFF_FILE)
    else:
        run["pair"] = False
        open(OFF_FILE, "w").close()
    os.sync()


def pairing():
    """Seconds left."""
    return max(0, int(run["until"] - time.monotonic()))


def pair(on=True):
    if on and not enabled():                      # the long press works while it is off, only some 15 s later
        switch(True)
        run["pair"] = True
        return
    if on and not run["ready"]:
        raise RuntimeError("Bluetooth is not ready")
    if on or run["until"]:
        log("pairing open" if on else "pairing closed")
        run["until"] = time.monotonic() + PAIR_S if on else 0
        send("GAP set_conn_disc 1 %d" % on)
    if on:
        hooks["tones"]("pairing")


def rename():
    # the client splits at spaces and may drop quotes; a no-break space looks the same on the phone
    send("GAP name " + re.sub(r"\s+", "\u00a0", hooks["name"]().replace('"', "”").replace("\\", "/")))


def control(do):
    if not state["addr"]:
        raise RuntimeError("no phone")
    if do == "toggle":
        do = "pause" if state["playing"] else "play"
    send("AVRCP_CT %s %s" % (CONTROL[do], state["addr"]))


def release():
    """Lets go of the speaker, for AirPlay."""
    if state["playing"]:
        control("pause")
    send("A2DP_SINK stop_play")


def take():
    send("A2DP_SINK stop_play", "A2DP_SINK start_play")


def tell_volume(percent):
    """Moves the slider of the phone. Without a phone it is kept: the next one asks for it when it connects."""
    if run["ready"]:
        send("AVRCP_TG update_volume %d" % percent)


def phone():
    """What the connected phone calls itself."""
    try:
        with open(HOST + "/data/misc/bluedroid/bt_config.conf", errors="replace") as f:
            part = f.read().lower().find("[" + state["addr"].lower() + "]")
            f.seek(0)
            m = re.search(r"(?m)^Name = (.+)$", f.read()[part:].split("\n[", 1)[0]) if part >= 0 and state["addr"] else None
            return m[1].strip()[:60] if m else ""
    except OSError:
        return ""


def calls_off(addr):
    """A phone that connected for calls anyway: music instead."""
    if pairing() or addr in map(str.lower, known()):
        log("phone connected for calls, asking for music")
        send("HFCLIENT disconnect " + addr)
        if not state["addr"]:
            send("A2DP_SINK connect " + addr)


def handle(line):
    m = re.search(r"<D> state=3, .*bt_addr=(%s)" % ADDR.pattern, line)      # HFCLIENT: connected
    if m:
        return calls_off(m[1].lower())
    m = EVENT.search(line)
    if m:
        addr, event = m[1].lower(), m[2]
        run["event"] = event
        if event == "A2DP_EVENT_CONNECTED":
            if not pairing() and addr not in map(str.lower, known()):
                log("unknown device refused")
                send("A2DP_SINK disconnect " + addr, "GAP unpair " + addr)
                return
            state.update(EMPTY, addr=addr)
            log("phone connected")
            if pairing():
                remember(addr)
                pair(False)
                hooks["tones"]("connected")
        elif event == "A2DP_EVENT_DISCONNECTED" and addr == state["addr"]:
            state.update(EMPTY)
            log("phone disconnected")
            tell_volume(hooks["level"]())
        elif addr != state["addr"] or not addr:
            return
        elif event == "A2DP_EVENT_STREAM_START":
            state["playing"] = True
            hooks["started"]()
        elif event == "A2DP_EVENT_STREAM_SUSPEND":
            state["playing"] = False
        return
    m = VALUE.search(line)
    if not m or not state["addr"]:
        return
    what, value = m.groups()
    if what in ("title", "artist", "album"):
        state[what] = value.strip()[:200]
    elif what == "position" and run["event"] == "AVRCP_EVENT_TRACK_CHANGE" and value.isdigit():
        state["length"] = int(value) // 1000                  # the client's wrong name for the length
    elif what == "play_status":
        was, state["playing"] = state["playing"], value == "1"
        if state["playing"] and not was:
            hooks["started"]()
    elif what == "volume" and run["event"] == "AVRCP_EVENT_SET_VOLUME_REQ" and value.isdigit():
        hooks["volume"](int(value))


def lines(fd):
    """Complete lines as they come; None every half second."""
    buf = b""
    while True:
        if run["until"] and not pairing():
            pair(False)
        if not select.select([fd], [], [], .5)[0]:
            yield None
            continue
        data = os.read(fd, 65536)                             # OSError when the client has ended
        if not data:
            return
        *done, buf = re.split(rb"[\r\n]+", buf + data)
        for line in done:
            yield re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line.decode("utf-8", "replace"))


def set_up():
    """The client starts as a sender. Without off and on again, phones are told that we can only make calls."""
    for line in ("HFCLIENT disable", "A2DP_SRC active_src 0", "A2DP_SINK active_sink 0", "A2DP_SINK active_sink 1", "GAP set_conn_disc 1 0"):
        send(line)
        time.sleep(1)
    rename()
    send("AVRCP_TG update_volume %d" % hooks["level"]())
    log("ready")
    if run["pair"]:
        run["pair"] = False
        pair()


def patched(lib):
    """The library that takes the phone's volume; unknown firmware stays as it is."""
    if any(lib.count(old) != 1 for old, _ in PATCH):
        log("unknown Bluetooth library, the phone cannot set the volume")
        return lib
    for old, new in PATCH:
        lib = lib.replace(old, new)
    return lib


def session():
    drop = HOST + "/run/systemd/system/%s.d" % UNIT               # in memory only, the system partition is left alone
    os.makedirs(drop, exist_ok=True)
    with open(HOST + "/run/lucia-bt-asound.conf", "w") as f:
        f.write(ALSA)
    os.makedirs(HOST + "/run/lucia-bt", exist_ok=True)
    with open(HOST + "/usr/lib/" + LIB, "rb") as f:
        lib = patched(f.read())
    with open(HOST + "/run/lucia-bt/new", "wb") as f:
        f.write(lib)
    os.replace(HOST + "/run/lucia-bt/new", HOST + "/run/lucia-bt/" + LIB)        # the running service may still use the old file
    with open(drop + "/lucia.conf", "w") as f:
        f.write("[Service]\nEnvironment=ALSA_CONFIG_PATH=/run/lucia-bt-asound.conf LD_LIBRARY_PATH=/run/lucia-bt\n")
    subprocess.run(["chroot", HOST, "killall", "btmw-rpc-test"], stderr=subprocess.DEVNULL)
    subprocess.run(["chroot", HOST, "systemctl", "daemon-reload"], check=True)
    subprocess.run(["chroot", HOST, "systemctl", "reset-failed", UNIT], stderr=subprocess.DEVNULL)
    subprocess.run(["chroot", HOST, "systemctl", "restart", UNIT], check=True)      # it does not survive a change of clients
    time.sleep(3)
    service = subprocess.run(["pidof", "btservice"], capture_output=True, text=True).stdout.split()
    if not service:
        raise RuntimeError("btservice did not start")
    master, slave = pty.openpty()                             # through a pipe the news would come late
    tty.setraw(slave)
    p = subprocess.Popen(["chroot", HOST, "/usr/bin/btmw-rpc-test"], stdin=slave, stdout=slave, stderr=slave, env=dict(os.environ, HOME="/tmp"))
    os.close(slave)
    begin = time.monotonic()                                  # time.time() leaps when the clock is set after a start
    try:
        for line in lines(master):
            if run["ready"]:
                if line is None:
                    if not enabled() or p.poll() is not None or not os.path.exists("/proc/" + service[0]):
                        return
                elif "RPC Failure" in line:
                    log(line)
                    return
                else:
                    trace(line)
                    try:
                        handle(line)
                    except Exception as e:                    # one odd line must not cut the music
                        log("line:", type(e).__name__, e)
            elif line and "running." in line:                 # commands before this crash the service
                run.update(fd=master, ready=True)
                threading.Thread(target=set_up, daemon=True).start()          # goes on reading meanwhile
            elif time.monotonic() - begin > 20:
                raise RuntimeError("the client did not start")
    except OSError:
        pass
    finally:
        run.update(fd=None, ready=False, until=0)
        state.update(EMPTY)
        p.kill()
        p.wait()
        os.close(master)


def loop():
    while True:
        if not enabled():
            subprocess.run(["chroot", HOST, "systemctl", "stop", UNIT], stderr=subprocess.DEVNULL)      # it starts by itself at boot
            while not enabled():
                time.sleep(1)
        try:
            session()
        except Exception as e:
            log(type(e).__name__, e)
        if enabled():
            log("service ended, starting it again")
            time.sleep(5)


def start(**callbacks):
    hooks.update(callbacks)
    threading.Thread(target=loop, daemon=True).start()


def selftest():
    global send, KNOWN_FILE, OFF_FILE
    import tempfile
    sent, did = [], []
    old, new = (b"-".join(p[i] for p in PATCH) for i in (0, 1))
    assert len(old) == len(new) and patched(old) == new and patched(old[4:]) == old[4:]
    send = lambda *a: sent.extend(a)
    hooks.update(started=lambda: did.append("start"), volume=did.append, level=lambda: 40, name=lambda: 'A "b"  c', tones=did.append)
    a, b = "aa:bb:cc:00:11:22", "aa:bb:cc:00:11:33"
    with tempfile.TemporaryDirectory() as d:
        KNOWN_FILE, OFF_FILE = d + "/bluetooth", d + "/bluetooth_off"
        handle("<D> addr=%s, event=0, BT_A2DP_EVENT_CONNECTED " % b)
        assert not state["addr"] and sent == ["A2DP_SINK disconnect " + b, "GAP unpair " + b]       # a stranger
        try:
            pair()
            raise AssertionError("paired without a service")
        except RuntimeError:
            run["ready"] = True
        pair()
        assert 0 < pairing() <= PAIR_S and sent[-1] == "GAP set_conn_disc 1 1"
        handle("btmw_test_cli> <D> addr=%s, event=0, BT_A2DP_EVENT_CONNECTED " % a.upper())
        assert known() == [a] and not pairing() and sent[-1] == "GAP set_conn_disc 1 0" and did == ["pairing", "connected"]
        for line in ("<D> addr=%s, event=2, BT_AVRCP_EVENT_TRACK_CHANGE " % a, "<D> title(花 (Live)) ", "<D> artist(甲) ", "<D> position(193538) ",
                     "<D> addr=%s, event=7, BT_AVRCP_EVENT_PLAY_STATUS_CHANGE " % a, "<D> play_status(1) ",
                     "<D> addr=%s, event=9, BT_AVRCP_EVENT_SET_VOLUME_REQ " % a, "<D> volume(64) ", "<D> addr=%s, event=1, BT_A2DP_EVENT_DISCONNECTED " % b):
            handle(line)
        assert state["title"] == "花 (Live)" and state["length"] == 193 and state["playing"] and did[2:] == ["start", 64], (state, did)
        control("toggle"), control("next"), rename()
        assert sent[-3:] == ["AVRCP_CT pause " + a, "AVRCP_CT fwd " + a, "GAP name A\u00a0”b”\u00a0c"], sent[-3:]
        sent.clear()
        handle("<D> state=3, peer_feat=4079, chld_feat=43, bt_addr=%s " % a), handle("<D> state=3, peer_feat=1, chld_feat=1, bt_addr=%s " % b)
        assert sent == ["HFCLIENT disconnect " + a], sent
        run["until"] = 1
        assert not pairing()
        handle("<D> addr=%s, event=1, BT_A2DP_EVENT_DISCONNECTED " % a)
        assert not state["addr"] and not state["title"] and sent[-1] == "AVRCP_TG update_volume 40"
        switch(False), switch(False)
        assert not enabled()
        pair()
        assert enabled() and run["pair"] and not pairing()                    # on first, pairing when it is ready
        pair(), pair(False)
        forget()
        assert not known() and "GAP unpair " + a in sent
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else sys.exit(__doc__)
