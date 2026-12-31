#!/usr/bin/env python3
"""Lucia Mini buttons + voice assistant (the AI services are in ai.py). Stdlib only; runs in the Alpine chroot.

Audio leaves the device only after the voice key is pressed, never while muted.
"""
import array, fcntl, io, math, os, queue, re, select, socket, struct
import subprocess, sys, tempfile, threading, time, wave

import ai, bluetooth, media, online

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

TURNS = 10                            # at most, when it listens again after an answer (ai.json: "again")

OFF, RED, GREEN, BLUE, ORANGE, WHITE = 0x00, 0x01, 0x04, 0x10, 0x05, 0x15
HOLD_BACK_S = 12                      # slow Wi-Fi: speak after this long even if gaps are likely
OFFLINE_S = 10                        # without Wi-Fi this long = orange flashes
HOLD_S = 5                            # voice key held this long = Wi-Fi setup
MUTE_S = 1                            # mute key held this long = microphone off or on; shorter = play or pause
TWICE_S = .4                          # a second press of a volume key within this = next or previous song
RESET_S, CONFIRM_S = 10, 20           # voice + mute held this long = factory reset; time to confirm
# Everything the owner put in. Programs and SSH access stay; the settings page is back to its first password.
USER_FILES = ("wpa_supplicant.conf", "wpa_supplicant.new", "volume", "volume.tmp", "mic_muted", "name", "name.tmp", "bluetooth", "bluetooth.tmp", "bluetooth_off",
              "ai.env", "ai.json", "ai.json.tmp",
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


def set_mute(on):
    if on:
        open(MUTE_FILE, "w").close()
    elif muted():
        os.remove(MUTE_FILE)
    apply_mute()
    log("muted" if on else "unmuted")


def trim(volume):
    """The amp only knows tens. For a value that ends in 5 it stands at the next ten, and the software volume (0.2 dB a step) takes
    half of that amp step (0.5 dB per register unit) away. At most 6 dB: from 0 to 10 is a jump of 42 dB."""
    if volume % 10 != 5:
        return 255
    reg = {v: r for r, v in VOL_REG.items()}
    return 255 - min(30, round((reg[volume - 5] - reg[volume + 5]) * .25 / .2))


def softvol(name, value):
    """Music or Voice, see asound.conf. Such a control exists only after its channel was opened once: then open it for a moment."""
    cmd = ["amixer", "-q", "cset", "name=" + name, str(value)]
    if subprocess.run(cmd, stderr=subprocess.DEVNULL).returncode:
        subprocess.run(["aplay", "-q", "-D", name.lower(), "-t", "raw", "-f", "S32_LE", "-r", "44100", "-c", "2", "-s", "4410", "/dev/zero"], timeout=5)
        subprocess.run(cmd)


def music(on):
    """AirPlay and Bluetooth keep running, only silently: closing their channel would drop the connection."""
    softvol("Music", trim(get_volume()) if on else 0)
    log("music on" if on else "music silent")


def speaker_busy():
    """AirPlay, Bluetooth or online.py is playing."""
    with open(SPK_STATUS) as f:
        return not f.read().startswith("closed")


def get_volume():
    out = subprocess.run(["amixer", "cget", "name=" + VOL_CTL], capture_output=True, text=True).stdout
    amp = VOL_REG.get(int(out.rsplit("values=", 1)[1].split()[0]), 50)
    try:
        with open(VOL_FILE) as f:
            return amp - 5 if int(f.read()) == amp - 5 else amp      # see trim()
    except (OSError, ValueError):
        return amp


def tone(hz=880, ms=70, level=.25):
    """48 kHz, 32-bit, mono, faded at both ends so that it does not click."""
    n = 48 * ms
    return struct.pack("<%di" % n, *(int(2**31 * level * math.sin(2 * math.pi * hz * i / 48000) * min(1, i / 480, (n - i) / 480)) for i in range(n)))


TONE = bytes(4 * 4800) + tone()                       # let the amp wake up first


TONES = {"pairing": TONE + tone(660, 120) + tone(990, 160), "connected": TONE[:19200] + tone(990, 120) + tone(1320, 200),
         "end": TONE[:19200] + tone(330, 60, .125) + bytes(4 * 2880) + tone(330, 60, .125)}     # low and soft: it plays at full volume


def beep(data=TONE, last=[None]):
    """One tone per volume step, also over music."""
    try:
        if last[0] and last[0].poll() is None:            # the next step came quickly
            last[0].kill()
            last[0].wait()
        last[0] = subprocess.Popen(["aplay", "-q", "-D", "voice", "-t", "raw", "-f", "S32_LE", "-r", "48000", "-c", "1"], stdin=subprocess.PIPE)
        last[0].stdin.write(data)
        last[0].stdin.close()
    except OSError as e:
        log("beep:", e)


def set_volume(new, quiet=False):
    """quiet: the sender changed it, so no tone and nothing to send back."""
    new = max(0, min(100, round(new / 5) * 5))
    subprocess.run(["amixer", "-q", "cset", "name=" + VOL_CTL, str((new + 5) // 10 * 10)], check=True)
    softvol("Voice", trim(new))
    if not Session.talking:                           # else the music is silent now, and music(True) will do it
        softvol("Music", trim(new))
    log("volume", new)
    if not quiet:
        beep()
        media.tell_volume(new)
    try:
        with open(VOL_FILE + ".tmp", "w") as f:       # write + rename: safe if the plug is pulled
            f.write("%d\n" % new)
            f.flush()
            os.fsync(f.fileno())
        os.replace(VOL_FILE + ".tmp", VOL_FILE)
    except OSError as e:
        log("volume not saved:", e)


def step_volume(up, light):
    """One key press. At either end: a dull double tone (not heard at 0) and a white flash."""
    now = get_volume()
    if now != (100 if up else 0):
        return set_volume(now + (5 if up else -5))
    beep(TONES["end"])
    if light:                                         # during an answer the light belongs to the session
        led(WHITE)
        time.sleep(.15)


def wifi_up():
    try:
        with open("/sys/class/net/wlan0/carrier") as f, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            fcntl.ioctl(s, 0x8915, struct.pack("256s", b"wlan0"))          # SIOCGIFADDR: fails without an address
            return f.read().strip() == "1"
    except OSError:
        return False


def idle_light(is_muted, offline, t):
    """Mute is steady red. No Wi-Fi: a short orange flash every 2 s, over either; steady orange means thinking."""
    if offline and int(t * 2) % 4 == 0:
        return ORANGE
    return RED if is_muted else OFF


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


def steady(chunks, seconds):
    """Passes speech (24 kHz s16) on without gaps. A thread fetches all of it at once; on slow Wi-Fi we hold it back until
    the rest should arrive before it is needed. seconds: how long it will be, roughly."""
    q = queue.Queue()

    def fetch():
        try:
            for data in chunks:
                q.put(data)
            q.put(None)
        except Exception as e:
            q.put(e)
    threading.Thread(target=fetch, daemon=True).start()
    held, got, begin = [], 0, 0
    while True:
        data = q.get()
        if isinstance(data, Exception):
            raise data
        if data is None:
            break
        if held is None:
            yield data
            continue
        begin = begin or time.monotonic()
        held.append(data)
        got += len(data) / 48000
        waited = time.monotonic() - begin
        if got >= .3 and (seconds - got) * waited / got <= got or waited > HOLD_BACK_S:
            if waited > 1:
                log("slow network: held back %.1fs" % waited)
            yield b"".join(held)
            held = None
    if held:
        yield b"".join(held)


class Session(threading.Thread):
    history = []                      # [(time, user turn, answer)]
    talking = None                    # who made the music silent last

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
            self.done()

    def converse(self):
        self.cfg = ai.load()
        if ai.missing(self.cfg):
            raise RuntimeError("AI is not set up yet")
        led(BLUE)                                            # at once, before the music is silent
        self.hush()
        for _ in range(TURNS):
            led(BLUE)                                        # on whenever it records
            wav = self.record()
            if not wav or self.cancelled:
                return
            led(ORANGE)
            t = time.time()
            text = self.ask(wav)
            if self.cancelled:
                return
            if ai.END in text:                               # nobody was talking to it
                return log("conversation over")
            reply = media.voice(text)                        # may be an order to play something
            log("answer after %.1fs, %d chars" % (time.time() - t, len(reply)))
            if self.cancelled:
                return
            self.speak(reply, t)
            if reply != text or self.cancelled or muted() or not ai.load()["again"]:
                return
            self.cfg = {**self.cfg, "follow": True}
            time.sleep(.3)                                   # its own last word must fade away

    def hush(self):
        Session.talking = self
        if speaker_busy():
            music(False)
            with open(SPK_STATUS) as f:                      # what is already on its way to the speaker
                left = re.search(r"delay +: (\d+)", f.read())
            time.sleep(min(int(left[1]) / 44100, 1) if left else 0)
        else:
            music(False)                                     # it may start meanwhile
        media.pause()

    def done(self):
        if Session.talking is self:                          # not when the next one has begun
            Session.talking = None
            music(True)
            media.resume()

    def stop_airplay(self):
        if speaker_busy():
            log("stopping AirPlay")   # boot.sh restarts shairport-sync
            subprocess.run(["killall", "shairport-sync"])
            end = time.time() + 3
            while speaker_busy() and time.time() < end:
                time.sleep(0.05)

    def record(self):
        p = self.spawn("arecord", "-q", "-D", "hw:0,1", "-t", "raw", "-f", "S32_LE", "-r", str(RATE),
                       "-c", "6", "--period-size=800", "--buffer-size=12800", stdout=subprocess.PIPE)
        ep, samples, px, py, skip = Endpointer(), [], 0, 0.0, 3
        while True:
            raw = p.stdout.read(BLOCK * 24)
            if self.cancelled or muted():                                # muted on the settings page meanwhile
                p.kill()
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
        Session.history = [h for h in self.history if time.time() - h[0] < 180][-3:]
        user, text = ai.answer(self.cfg, [h[1:] for h in self.history], wav)
        if user and not self.cancelled and ai.END not in text:
            self.history.append((time.time(), user, text))
        return text

    def speak(self, text, t0):
        p, prev, rest = None, 0, b""
        for data in steady(ai.say(self.cfg, text), len(text) * .25):
            if self.cancelled:
                return
            if p is None:
                log("speaking after %.1fs" % (time.time() - t0))
                led(GREEN)
                p = self.spawn("aplay", "-q", "-D", "voice", "-t", "raw", "-f", "S32_LE",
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
        self.last, self.twice, self.owed = (0, 0, 0), None, None      # (key, time, presses in a row); second press that waits; volume step to catch up on
        self.playing = lambda: False                                  # only then two presses change the song

    def waiting(self):
        """Whether tick() has to be called more often."""
        return self.twice or KEY_MUTE in self.held

    def press(self, code, t):
        if self.confirm_until:
            self.confirm_until = 0
            return "reset" if code == KEY_VOICE else "reset_cancel"
        self.held[code] = t
        if KEY_VOICE in self.held and KEY_MUTE in self.held:
            self.combo = True
            return None if code == KEY_VOICE else "cancel"        # undo what the first key did
        act = {KEY_UP: "up", KEY_DOWN: "down", KEY_VOICE: "voice"}.get(code)
        if act in ("up", "down"):
            key, before, n = self.last
            n = n + 1 if key == code and t - before <= TWICE_S else 1
            self.last = code, t, n
            if n == 2 and self.playing():             # the song, or the volume if a third one follows
                self.twice = code, t
                return None
            if n == 3 and self.twice:
                self.twice, self.owed = None, act
        return act

    def release(self, code):
        short = self.held.pop(code, None) is not None and code == KEY_MUTE and not self.combo
        if self.combo:                                # the key still down must not count as a long press
            self.combo = False
            self.held.clear()
        return "play" if short else None

    def tick(self, t):
        if self.owed:
            act, self.owed = self.owed, None
            return act
        if self.twice and t - self.twice[1] > TWICE_S:
            code, self.twice, self.last = self.twice[0], None, (0, 0, 0)
            return "next" if code == KEY_UP else "prev"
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
        elif t - self.held.get(KEY_UP, t) >= HOLD_S:
            self.held.clear()
            return "pair"
        elif t - self.held.get(KEY_MUTE, t) >= MUTE_S:
            self.held.pop(KEY_MUTE)
            return "mute"


def remote(do):
    """Play, pause, next, previous on whatever plays. A dull tone if that is not possible."""
    def run():
        try:
            media.command(do)
        except Exception as e:
            log(do, "failed:", type(e).__name__, e)
            beep(TONES["end"])
    threading.Thread(target=run, daemon=True).start()


def factory_reset():
    import admin
    log("factory reset")
    online.stop()
    bluetooth.forget()
    subprocess.run(["chroot", "/proc/1/root", "killall", "wpa_supplicant", "udhcpc"])
    subprocess.run(["chroot", "/proc/1/root", "ifconfig", "wlan0", "0.0.0.0"])
    for name in USER_FILES:
        if os.path.exists("/data/lucia/" + name):
            os.remove("/data/lucia/" + name)
    os.sync()
    subprocess.run(["killall", "shairport-sync"])     # comes back with the first name
    Session.history = []
    admin.sessions.clear()
    admin.drafts.clear()
    set_volume(50, True)
    apply_mute()


def main():
    sys.dont_write_bytecode = True
    from wifi_setup import say
    try:
        import admin
        admin.start()
        media.start(admin.get_name, lambda kind: beep(TONES[kind]), get=get_volume, set=lambda new: set_volume(new, True), busy=speaker_busy)
    except Exception as e:                            # buttons must work without the settings page
        log("settings page:", type(e).__name__, e)
    apply_mute()
    fds = [os.open("/dev/input/event%d" % n, os.O_RDONLY) for n in (2, 3)]   # event3: volume down
    fmt = "llHHi"
    size, buttons = struct.calcsize(fmt), Buttons()
    buttons.playing = lambda: (lambda n: bool(n and n["playing"] and n["controls"]))(media.now())
    session = setup = None
    online, offline = time.monotonic(), False
    before = 0                                        # volume before the key that may become a long press

    def quiet():
        if session:
            session.cancel()
        media.pause()
        Session.stop_airplay(None)

    def start_setup():
        log("Wi-Fi setup")
        quiet()
        return subprocess.Popen(["python3", "/data/lucia/wifi_setup.py"])

    softvol("Voice", trim(get_volume()))
    music(True)                                              # after a crash in the middle of an answer
    log("ready, muted" if muted() else "ready")
    if not os.path.exists("/data/lucia/wpa_supplicant.conf"):
        setup = start_setup()
    while True:
        in_setup = setup and setup.poll() is None
        active = session and session.is_alive() and not session.cancelled
        blink = int(time.time() * 2) % 2
        if wifi_up():
            online = time.monotonic()
        if offline != (time.monotonic() - online > OFFLINE_S):
            offline = not offline
            log("Wi-Fi lost" if offline else "Wi-Fi is back")
        if buttons.combo or buttons.confirm_until:
            led(RED if blink else OFF)
        elif in_setup:
            led(BLUE if blink else OFF)
        elif bluetooth.pairing() and not active:
            led(BLUE if blink else RED)
        elif not active:
            led(idle_light(muted(), offline, time.monotonic()))
        actions = []
        for fd in select.select(fds, [], [], .05 if buttons.waiting() else .5)[0]:
            for sec, usec, typ, code, value in struct.iter_unpack(fmt, os.read(fd, size * 64)):
                late = time.time() - sec - usec / 1e6         # a volume step takes a while; the next press waited meanwhile
                if typ == 1 and value == 1:
                    actions.append(buttons.press(code, time.monotonic() - (late if 0 < late < 3 else 0)))
                elif typ == 1 and value == 0:
                    actions.append(buttons.release(code))
        actions.append(buttons.tick(time.monotonic()))
        for act in filter(None, actions):
            in_setup = setup and setup.poll() is None
            active = session and session.is_alive() and not session.cancelled
            try:
                if act in ("up", "down"):
                    before = get_volume()
                    step_volume(act == "up", not active)
                elif act == "pair":
                    set_volume(before, True)          # the press also counted as one step up
                    media.tell_volume(before)
                    bluetooth.pair()
                elif act in ("next", "prev"):
                    set_volume(before, True)          # the first press was a volume step
                    media.tell_volume(before)
                    remote(act)
                elif act == "play":
                    if active:                        # stops the answer; what played before goes on
                        session.cancel()
                    else:
                        remote("toggle")
                elif act == "mute":
                    set_mute(not muted())
                    if muted() and active:
                        session.cancel()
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
    global music, speaker_busy
    did, music, speaker_busy = [], lambda on: did.append(on), lambda: False
    one, two = Session(), Session()
    one.hush(), two.hush(), one.done()
    assert did == [False, False]                      # an interrupted answer must not turn the music on in the next question
    two.done()
    assert did[-1] is True and Session.talking is None
    kept = ai.load, ai.missing, ai.answer, media.voice, globals()["muted"], globals()["led"]
    lights, replies, again, silent = [], [], [True], [False]
    globals().update(muted=lambda: silent[0], led=lights.append)
    ai.load, ai.missing = lambda: {"again": again[0]}, lambda cfg: ""
    media.voice = lambda text: "好，播放。" if text.startswith("[[song") else text

    def talk_to(*answers):
        said, follow, answers = [], [], list(answers)
        s = Session()
        s.hush, s.record = lambda: None, lambda: b"wav" if answers else None
        ai.answer = lambda cfg, history, wav: (follow.append(cfg.get("follow", False)), ("x", answers.pop(0)))[1]
        s.speak = lambda text, t: said.append(text)
        s.converse()
        return said, follow
    assert talk_to("一", "二", ai.END, "三") == (["一", "二"], [False, True, True]) and len(Session.history) == 2
    assert talk_to("一", "[[song x]]", "三")[0] == ["一", "好，播放。"]                    # it plays, so it does not listen
    assert len(talk_to(*"一" * 30)[0]) == TURNS and talk_to("一")[0] == ["一"]             # never ending; silence
    silent[0] = True
    assert talk_to("一", "二")[0] == ["一"]
    silent[0], again[0] = False, False
    assert talk_to("一", "二")[0] == ["一"] and lights.count(BLUE) >= lights.count(ORANGE)
    ai.load, ai.missing, ai.answer, media.voice = kept[:4]
    globals().update(muted=kept[4], led=kept[5])
    Session.history = []
    t = struct.unpack("<3360i", tone())
    assert t[0] == 0 and 2**28 < max(t) <= 2**29 and abs(t[-1]) < 2**24
    out, prev = upsample(struct.pack("<hh", 100, -32768), 0)
    assert struct.unpack("<4i", out) == (100 * 32768, 100 * 65536, -32668 * 32768, -2**31) and prev == -32768
    assert to_wav([2.0**24, -2.0**20] * 10)[:4] == b"RIFF"
    V, M, U = KEY_VOICE, KEY_MUTE, KEY_UP
    def keys(*steps, playing=False):                  # (time, key) press, (time, -key) release
        b, got, steps, t = Buttons(), [], list(steps), 0
        b.playing = lambda: playing
        while t <= 60:
            while steps and steps[0][0] <= t:
                k = steps.pop(0)[1]
                got.append(b.press(k, t) if k > 0 else b.release(-k))
            got.append(b.tick(t))
            t = round(t + .1, 1)
        return [g for g in got if g]
    assert keys((1, V), (2, -V)) == ["voice"]
    assert keys((1, V), (8, -V)) == ["voice", "setup"]
    assert keys((1, M), (9, -M)) == ["mute"] and keys((1, M), (1.3, -M)) == ["play"]
    D = KEY_DOWN
    press = lambda k, *at: [s for t in at for s in ((t, k), (t + .1, -k))]
    assert keys(*press(U, 1, 1.3), playing=True) == ["up", "next"] and keys(*press(D, 1, 1.3), playing=True) == ["down", "prev"]
    assert keys(*press(U, 1, 1.3)) == ["up", "up"]                                  # nothing plays: volume
    assert keys(*press(U, 1, 1.3, 1.6, 1.9), playing=True) == ["up"] * 4             # many: volume
    assert keys(*press(U, 1, 1.6), playing=True) == ["up", "up"]                    # slow: volume
    assert keys(*press(U, 1), *press(D, 1.3), playing=True) == ["up", "down"]
    assert keys(*press(U, 1, 1.3, 3, 3.3), playing=True) == ["up", "next"] * 2
    assert keys((1, U), (8, -U)) == ["up", "pair"] and keys((1, U), (3, -U)) == ["up"]
    assert keys((1, M), (1, V), (6, -M), (20, -V)) == []                            # let go early: nothing
    assert keys((1, V), (3, M), (6, -M), (20, -V)) == ["voice", "cancel"]
    ask = [(1, V), (1, M), (13, -M), (13, -V)]
    assert keys(*ask) == ["voice", "cancel", "reset_ask", "reset_cancel"]           # no answer
    assert keys(*ask, (15, V), (16, -V)) == ["voice", "cancel", "reset_ask", "reset"]
    assert keys(*ask, (15, U), (16, -U)) == ["voice", "cancel", "reset_ask", "reset_cancel"]
    assert keys((1, M), (1, V), (13, -M), (13, -V)) == ["reset_ask", "reset_cancel"]
    assert keys(*ask, (15, M), (15.2, -M)) == ["voice", "cancel", "reset_ask", "reset_cancel"]      # its release does nothing more
    assert keys((1, V), (1, M), (40, -M), (40, -V)) == ["voice", "cancel", "reset_ask", "reset_cancel"]
    assert [trim(v) for v in (0, 5, 10, 45, 50, 55, 95, 100)] == [255, 225, 255, 249, 255, 245, 243, 255]
    global get_volume, set_volume, beep, led, VOL_FILE
    kept, ran, amp = (subprocess.run, VOL_FILE), {}, {v: r for r, v in VOL_REG.items()}

    def run(cmd, **k):                                # the mixer
        if cmd[1] == "cget":
            return subprocess.CompletedProcess(cmd, 0, "; type=x,values=1\n  : values=%d\n" % amp[ran[VOL_CTL]])
        ran[cmd[3][5:]] = int(cmd[4])
        return subprocess.CompletedProcess(cmd, 0)
    with tempfile.TemporaryDirectory() as d:
        subprocess.run, VOL_FILE = run, d + "/volume"
        for v in range(0, 101, 5):
            set_volume(v, True)
            assert get_volume() == v and ran == {VOL_CTL: v + v % 10, "Voice": trim(v), "Music": trim(v)}, (v, ran)
        Session.talking, ran["Music"] = 1, 0
        set_volume(35, True)
        assert ran == {VOL_CTL: 40, "Voice": trim(35), "Music": 0}       # no music into an answer
        Session.talking, ran[VOL_CTL] = None, 50
        assert get_volume() == 50                     # boot.sh took less than what was saved
    subprocess.run, VOL_FILE = kept
    kept, did, level = (get_volume, set_volume, beep, led), [], [95]
    get_volume, set_volume, beep, led = lambda: level[0], lambda v: level.__setitem__(0, v), did.append, did.append
    step_volume(True, True)
    assert level == [100] and not did
    step_volume(True, True), step_volume(True, False)
    assert level == [100] and did == [TONES["end"], WHITE, TONES["end"]]
    level[0] = 0
    step_volume(False, True)
    assert level == [0] and did[-1] == WHITE
    get_volume, set_volume, beep, led = kept
    assert [idle_light(False, True, t / 2) for t in range(5)] == [ORANGE, OFF, OFF, OFF, ORANGE]
    assert idle_light(True, True, .5) == RED and idle_light(True, False, 0) == RED and idle_light(False, False, 0) == OFF
    def arrive(n, wait):
        for i in range(n):
            time.sleep(wait)
            yield bytes([i]) * 4800                       # 0.1 s of sound
    t = time.monotonic()
    out = steady(arrive(20, .001), 2)
    assert len(next(out)) < 48000 and time.monotonic() - t < .5         # fast: speaks at once
    t = time.monotonic()
    out = steady(arrive(10, .2), 1)                       # half as fast as needed: about half of it first
    first = next(out)
    assert 4 <= len(first) / 4800 <= 9 and first + b"".join(out) == b"".join(arrive(10, 0)), len(first) / 4800

    def broken():
        yield bytes(4800)
        raise RuntimeError("cut")
    try:
        list(steady(broken(), 1))
        raise AssertionError("error lost")
    except RuntimeError:
        pass
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
