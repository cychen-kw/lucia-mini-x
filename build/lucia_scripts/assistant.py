#!/usr/bin/env python3
"""Lucia Mini buttons + Gemini voice assistant. Stdlib only; runs in the Alpine chroot.

Audio leaves the device only after the voice key is pressed, never while muted.
"""
import array, base64, datetime, fcntl, io, json, math, os, select, struct
import subprocess, sys, threading, time, urllib.request, wave

CHAT_MODEL = "gemini-3.5-flash-lite"
TTS_MODEL = "gemini-3.8-flash-lite-tts"
VOICE = "Kore"
STYLE = "warm, gentle and relaxed, like chatting with a friend"   # then redo the prompts: wifi_setup.py --make-voice
LOCATION = "台北市"                   # default place for weather etc.; edit to yours
PROMPT = ("你是智慧音箱 Lucia mini X 的語音助理，名字叫 Lucia。用台灣繁體中文口語回答，簡短自然，通常一到三句。"
          "回答會被直接唸出來，不要用 Markdown、條列、表情符號或網址。"
          "天氣、新聞等即時資訊請用 Google 搜尋查證後再回答。你不能控制其他裝置，遇到時請直說。"
          "如果錄音聽不清楚或沒有人說話，就說沒聽清楚，請對方再說一次。"
          "使用者沒說地點時，預設在" + LOCATION + "。現在時間：")
API = "https://generativelanguage.googleapis.com/v1beta/models/"
KEY_FILE = "/data/lucia/ai.env"
MUTE_FILE = "/data/lucia/mic_muted"
VOL_FILE = "/data/lucia/volume"         # boot.sh restores it
GPIO = "/sys/devices/platform/soc/1000b000.pinctrl/mt_gpio"
SPK_STATUS = "/proc/asound/card0/pcm6p/sub0/status"
VOL_CTL = "TAS5782M DAC Master Volume"
# amp register -> control value; the driver mutes on anything but multiples of 10
VOL_REG = {239: 0, 154: 10, 133: 20, 115: 30, 103: 40, 98: 50, 90: 60, 82: 70, 77: 80, 69: 90, 59: 100}

RATE, BLOCK = 16000, 800              # 50 ms blocks
# Tuning knobs for the room / microphones
SPEECH_MARGIN_DB = 9                  # louder than background by this = speech
QUIET_FLOOR_DB = -62                  # assumed background until 1.5 s were heard
END_SILENCE_S, START_TIMEOUT_S, MAX_S = 1.0, 6, 15

OFF, RED, GREEN, BLUE, ORANGE = 0x00, 0x01, 0x04, 0x10, 0x05
HOLD_S = 5                            # voice key held this long = Wi-Fi setup
RESET_S, CONFIRM_S = 10, 20           # voice + mute held this long = factory reset; time to confirm
# Everything the owner put in. Programs and SSH access stay; the settings page is back to its first password.
USER_FILES = ("wpa_supplicant.conf", "wpa_supplicant.new", "volume", "volume.tmp", "mic_muted", "ai.env", "ai.env.tmp",
              "admin_password", "admin_password.tmp")
KEY_VOICE, KEY_MUTE, KEY_DOWN, KEY_UP = 30, 50, 114, 115


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), *a, flush=True)


def led(color):
    try:
        fd = os.open("/dev/i2c-1", os.O_RDWR)
        try:
            fcntl.ioctl(fd, 0x0706, 0x30)             # I2C_SLAVE_FORCE, KTD2037
            for reg, val in ((0, 0x18), (6, 0x4F), (7, 0x4F), (8, 0x4F), (4, color)):
                os.write(fd, bytes((reg, val)))
        finally:
            os.close(fd)
    except OSError as e:
        log("led:", e)


def muted():
    return os.path.exists(MUTE_FILE)


def apply_mute():
    # Mirrors the stock firmware, but measured: GPIO 7 does NOT silence the mics.
    # The real mute is main() refusing to record while MUTE_FILE exists.
    for cmd in ("mode 7 0", "dir 7 1", "out 7 %d" % muted()):
        with open(GPIO, "w") as f:
            f.write(cmd + "\n")


def change_volume(step):
    out = subprocess.run(["amixer", "cget", "name=" + VOL_CTL], capture_output=True, text=True).stdout
    reg = int(out.rsplit("values=", 1)[1].split()[0])
    new = max(0, min(100, VOL_REG.get(reg, 50) + step))
    subprocess.run(["amixer", "-q", "cset", "name=" + VOL_CTL, str(new)], check=True)
    log("volume", new)
    try:
        with open(VOL_FILE + ".tmp", "w") as f:       # write + rename: safe if the plug is pulled
            f.write("%d\n" % new)
            f.flush()
            os.fsync(f.fileno())
        os.replace(VOL_FILE + ".tmp", VOL_FILE)
    except OSError as e:
        log("volume not saved:", e)


class Endpointer:
    """Decides from block levels when the speaker started and finished."""
    def __init__(self):
        self.levels, self.started, self.last = [], False, 0

    def feed(self, db):
        """Returns None to go on, 'done', or 'nothing'."""
        self.levels.append(db)
        n = len(self.levels)
        floor = min(self.levels)
        if n < 30:
            floor = min(floor, QUIET_FLOOR_DB)
        gate = floor + SPEECH_MARGIN_DB
        if db > gate:
            self.last = n
        if not self.started and sum(v > gate for v in self.levels[-6:]) >= 3:
            self.started = True
        t = BLOCK / RATE
        if self.started and ((n - self.last) * t >= END_SILENCE_S or n * t >= MAX_S):
            return "done"
        if not self.started and n * t >= START_TIMEOUT_S:
            return "nothing"


def to_wav(samples):
    """24-bit-ish mono samples -> normalised 16-bit WAV bytes."""
    gain = min(0.7 * 2**31 / max(1, max(map(abs, samples))), 100) / 65536
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes(array.array("h", [int(v * gain) for v in samples]).tobytes())
    return buf.getvalue()


def upsample(pcm, prev):
    """24 kHz s16 -> 48 kHz s32 (what the amp is known to accept)."""
    out = array.array("i")
    for v in array.array("h", pcm):
        out.append((prev + v) * 32768)
        out.append(v * 65536)
        prev = v
    return out.tobytes(), prev


def api(model, method, body):
    with open(KEY_FILE) as f:
        key = next(l.split("=", 1)[1].strip() for l in f if l.startswith("GEMINI_API_KEY="))
    return urllib.request.urlopen(urllib.request.Request(
        API + model + ":" + method, json.dumps(body).encode(),
        {"x-goog-api-key": key, "Content-Type": "application/json"}), timeout=20)


def audio_only(pcm):
    """Google may append a C2PA signature (not sound) to the samples; played, it is a loud noise."""
    i = pcm.find(b"jumdc2pa")
    return pcm if i < 0 else pcm[:max(0, i - 20)]      # "C2PA" size, size "jumb", size


def tts(text, model=TTS_MODEL):
    """Yields 24 kHz s16 chunks as they are generated."""
    with api(model, "streamGenerateContent?alt=sse", {
            "contents": [{"parts": [{"text": text, "speechMetadata": {"style": STYLE}}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": VOICE}}}}}) as r:
        for line in r:
            if line.startswith(b"data:"):
                for c in json.loads(line[5:]).get("candidates", []):
                    for part in c.get("content", {}).get("parts", []):
                        if "inlineData" in part:
                            raw = base64.b64decode(part["inlineData"]["data"])
                            yield audio_only(raw)
                            if b"jumdc2pa" in raw:
                                return


class Session(threading.Thread):
    history = []                      # [(time, user content, model content)]

    def __init__(self):
        super().__init__(daemon=True)
        self.cancelled, self.procs = False, []

    def cancel(self):
        self.cancelled = True
        for p in self.procs:
            if p.poll() is None:
                p.kill()

    def spawn(self, *cmd, **kw):
        p = subprocess.Popen(cmd, **kw)
        self.procs.append(p)
        if self.cancelled:
            p.kill()
        return p

    def run(self):
        try:
            self.converse()
        except Exception as e:
            if not self.cancelled:
                log("error:", type(e).__name__, e)
                for _ in range(3):
                    led(RED); time.sleep(0.2); led(OFF); time.sleep(0.2)
        finally:
            self.cancel()

    def converse(self):
        led(BLUE)
        self.stop_airplay()
        wav = self.record()
        if not wav or self.cancelled:
            return
        led(ORANGE)
        t = time.time()
        reply = self.ask(wav)
        log("answer after %.1fs, %d chars" % (time.time() - t, len(reply)))
        if not self.cancelled:
            self.speak(reply, t)

    def stop_airplay(self):
        def busy():
            with open(SPK_STATUS) as f:
                return not f.read().startswith("closed")
        if busy():
            log("stopping AirPlay")   # boot.sh restarts shairport-sync
            subprocess.run(["killall", "shairport-sync"])
            end = time.time() + 3
            while busy() and time.time() < end:
                time.sleep(0.05)

    def record(self):
        p = self.spawn("arecord", "-q", "-D", "hw:0,1", "-t", "raw", "-f", "S32_LE", "-r", str(RATE),
                       "-c", "6", "--period-size=800", "--buffer-size=12800", stdout=subprocess.PIPE)
        ep, samples, px, py, skip = Endpointer(), [], 0, 0.0, 3
        while True:
            raw = p.stdout.read(BLOCK * 24)
            if self.cancelled:
                return None
            if len(raw) < BLOCK * 24:
                raise RuntimeError("microphone stopped")
            a, block = array.array("i", raw), []
            for w, x, y, z in zip(a[0::6], a[1::6], a[2::6], a[3::6]):   # channels 0-3 are mics
                v = (w + x + y + z) / 4
                py = v - px + 0.97 * py                                  # high-pass: DC, rumble
                px = v
                block.append(py)
            if skip:                                                     # key click, filter settling
                skip -= 1
                continue
            samples += block
            rms = math.sqrt(sum(v * v for v in block) / BLOCK)
            state = ep.feed(20 * math.log10(max(rms, 1) / 2**31))
            if state:
                p.kill()
                log("recorded %.1fs %s, level %.0f..%.0f dB" % (
                    len(samples) / RATE, state, min(ep.levels), max(ep.levels)))
                return to_wav(samples) if state == "done" else None

    def ask(self, wav):
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
        user = {"role": "user", "parts": [{"inlineData": {
            "mimeType": "audio/wav", "data": base64.b64encode(wav).decode()}}]}
        Session.history = [h for h in self.history if time.time() - h[0] < 180][-3:]
        with api(CHAT_MODEL, "generateContent", {
                "systemInstruction": {"parts": [{"text": PROMPT + now.strftime("%Y-%m-%d %H:%M 星期") + "一二三四五六日"[now.weekday()]}]},
                "contents": [c for h in self.history for c in h[1:]] + [user],
                "tools": [{"google_search": {}}],
                "generationConfig": {"maxOutputTokens": 1024}}) as r:
            content = json.load(r)["candidates"][0]["content"]
        text = "".join(p.get("text", "") for p in content["parts"] if not p.get("thought")).strip()
        if not text:
            raise RuntimeError("empty answer")
        self.history.append((time.time(), user, {"role": "model", "parts": [{"text": text}]}))
        return text

    def speak(self, text, t0):
        p, prev, rest = None, 0, b""
        for data in tts(text):
            if self.cancelled:
                return
            if p is None:
                log("speaking after %.1fs" % (time.time() - t0))
                led(GREEN)
                p = self.spawn("aplay", "-q", "-D", "plughw:0,6", "-t", "raw", "-f", "S32_LE",
                               "-r", "48000", "-c", "1", stdin=subprocess.PIPE)
                p.stdin.write(bytes(4 * 4800))               # let the amp wake up
            pcm = rest + data
            cut = len(pcm) & ~1
            rest = pcm[cut:]
            out, prev = upsample(pcm[:cut], prev)
            p.stdin.write(out)
        if p is None:
            raise RuntimeError("no speech audio")
        p.stdin.close()
        if p.wait() and not self.cancelled:
            raise RuntimeError("playback failed")


class Buttons:
    """Turns key presses and releases into actions; no hardware, so selftest() can drive it."""
    def __init__(self):
        self.held, self.combo, self.confirm_until = {}, False, 0

    def press(self, code, t):
        if self.confirm_until:
            self.confirm_until = 0
            return "reset" if code == KEY_VOICE else "reset_cancel"
        self.held[code] = t
        if KEY_VOICE in self.held and KEY_MUTE in self.held:
            self.combo = True
            return "mute" if code == KEY_VOICE else "cancel"      # undo what the first key did
        return {KEY_UP: "up", KEY_DOWN: "down", KEY_MUTE: "mute", KEY_VOICE: "voice"}.get(code)

    def release(self, code):
        self.held.pop(code, None)
        if self.combo:                                # the key still down must not count as a long press
            self.combo = False
            self.held.clear()

    def tick(self, t):
        if self.confirm_until and t > self.confirm_until:
            self.confirm_until = 0
            return "reset_cancel"
        if self.combo:
            if t - max(self.held[KEY_VOICE], self.held[KEY_MUTE]) >= RESET_S:
                self.combo, self.confirm_until = False, t + CONFIRM_S
                self.held.clear()
                return "reset_ask"
        elif t - self.held.get(KEY_VOICE, t) >= HOLD_S:
            self.held.clear()
            return "setup"


def factory_reset():
    import admin
    log("factory reset")
    subprocess.run(["chroot", "/proc/1/root", "killall", "wpa_supplicant", "udhcpc"])
    subprocess.run(["chroot", "/proc/1/root", "ifconfig", "wlan0", "0.0.0.0"])
    for name in USER_FILES:
        if os.path.exists("/data/lucia/" + name):
            os.remove("/data/lucia/" + name)
    os.sync()
    Session.history = []
    admin.sessions.clear()
    subprocess.run(["amixer", "-q", "cset", "name=" + VOL_CTL, "50"])
    apply_mute()


def main():
    sys.dont_write_bytecode = True
    from wifi_setup import say
    try:
        import admin
        admin.start()
    except Exception as e:                            # buttons must work without the settings page
        log("settings page:", type(e).__name__, e)
    apply_mute()
    fds = [os.open("/dev/input/event%d" % n, os.O_RDONLY) for n in (2, 3)]   # event3: volume down
    fmt = "llHHi"
    size, buttons = struct.calcsize(fmt), Buttons()
    session = setup = None

    def quiet():
        if session:
            session.cancel()
        Session.stop_airplay(None)

    def start_setup():
        log("Wi-Fi setup")
        quiet()
        return subprocess.Popen(["python3", "/data/lucia/wifi_setup.py"])

    log("ready, muted" if muted() else "ready")
    if not os.path.exists("/data/lucia/wpa_supplicant.conf"):
        setup = start_setup()
    while True:
        in_setup = setup and setup.poll() is None
        active = session and session.is_alive()
        blink = int(time.time() * 2) % 2
        if buttons.combo or buttons.confirm_until:
            led(RED if blink else OFF)
        elif in_setup:
            led(BLUE if blink else OFF)
        elif not active:
            led(RED if muted() else OFF)
        actions = []
        for fd in select.select(fds, [], [], 0.5)[0]:
            for _, _, typ, code, value in struct.iter_unpack(fmt, os.read(fd, size * 64)):
                if typ == 1 and value == 1:
                    actions.append(buttons.press(code, time.time()))
                elif typ == 1 and value == 0:
                    buttons.release(code)
        actions.append(buttons.tick(time.time()))
        for act in filter(None, actions):
            in_setup = setup and setup.poll() is None
            active = session and session.is_alive()
            try:
                if act in ("up", "down"):
                    change_volume(10 if act == "up" else -10)
                elif act == "mute":
                    if muted():
                        os.remove(MUTE_FILE)
                    else:
                        open(MUTE_FILE, "w").close()
                        if active:
                            session.cancel()
                    apply_mute()
                    log("muted" if muted() else "unmuted")
                elif act == "cancel":
                    if active:
                        session.cancel()
                elif act == "voice":
                    if in_setup:                      # short press leaves the setup
                        buttons.held.clear()
                        setup.terminate()
                    elif active:
                        log("interrupted")
                        session.cancel()
                    elif muted():
                        log("voice key ignored: muted")
                    else:
                        session = Session()
                        session.start()
                elif act == "setup" and not in_setup:
                    setup = start_setup()
                elif act == "reset_ask":
                    log("factory reset?")
                    if in_setup:
                        setup.terminate()
                        setup.wait()
                    quiet()
                    say(act)
                elif act == "reset_cancel":
                    log("factory reset cancelled")
                    say(act)
                elif act == "reset":
                    say("reset_done", wait=True)
                    factory_reset()
                    setup = start_setup()
            except Exception as e:
                log("%s failed:" % act, type(e).__name__, e)


def selftest():
    def run(levels):
        ep = Endpointer()
        for i, v in enumerate(levels):
            r = ep.feed(v)
            if r:
                return r, i + 1
        return None, len(levels)
    quiet, talk = [-64, -63, -65, -62] * 100, [-49, -45, -58, -48] * 10
    assert run(quiet) == ("nothing", 120)
    r, n = run(quiet[:20] + talk + quiet)
    assert r == "done" and 75 <= n <= 82, (r, n)
    r, n = run(talk + quiet)                          # talking from the first block
    assert r == "done" and 55 <= n <= 62, (r, n)
    r, n = run(quiet[:8] + talk + quiet[:12] + talk + quiet)  # 0.6 s pause must not cut
    assert r == "done" and n > 98, (r, n)
    assert run(quiet[:20] + [-30] + quiet)[0] == "nothing"    # a single click
    assert run([-50, -40] * 400) == ("done", 300)     # never quiet: capped
    out, prev = upsample(struct.pack("<hh", 100, -32768), 0)
    assert struct.unpack("<4i", out) == (100 * 32768, 100 * 65536, -32668 * 32768, -2**31) and prev == -32768
    assert to_wav([2.0**24, -2.0**20] * 10)[:4] == b"RIFF"
    assert audio_only(b"ab" * 9 + b"C2PA\x1c\x1e\0\0\0\0\x1e\x1cjumb\0\0\0\x1ejumdc2pa rest") == b"ab" * 9 and audio_only(b"abcd") == b"abcd"
    V, M, U = KEY_VOICE, KEY_MUTE, KEY_UP
    def keys(*steps):                                 # (time, key) press, (time, -key) release
        b, got, steps, t = Buttons(), [], list(steps), 0
        while t <= 60:
            while steps and steps[0][0] <= t:
                k = steps.pop(0)[1]
                got.append(b.press(k, t)) if k > 0 else b.release(-k)
            got.append(b.tick(t))
            t += 0.5
        return [g for g in got if g]
    assert keys((1, V), (2, -V)) == ["voice"]
    assert keys((1, V), (8, -V)) == ["voice", "setup"]
    assert keys((1, M), (9, -M)) == ["mute"]
    assert keys((1, M), (1, V), (6, -M), (20, -V)) == ["mute", "mute"]              # let go early: nothing
    assert keys((1, V), (3, M), (6, -M), (20, -V)) == ["voice", "cancel"]
    ask = [(1, V), (1, M), (13, -M), (13, -V)]
    assert keys(*ask) == ["voice", "cancel", "reset_ask", "reset_cancel"]           # no answer
    assert keys(*ask, (15, V), (16, -V)) == ["voice", "cancel", "reset_ask", "reset"]
    assert keys(*ask, (15, U), (16, -U)) == ["voice", "cancel", "reset_ask", "reset_cancel"]
    assert keys((1, V), (1, M), (40, -M), (40, -V)) == ["voice", "cancel", "reset_ask", "reset_cancel"]
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
