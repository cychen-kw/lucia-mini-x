#!/usr/bin/env python3
"""YouTube Music and podcasts, played by the speaker itself: search, queue, playback.

Songs: the search of music.youtube.com (no account), yt-dlp for the address of the sound. YouTube changes often; when an address
cannot be found, yt-dlp updates itself, at most once a day. Podcasts: Apple's directory, then the RSS feed of the show.
ffmpeg decodes, aplay plays to "music". A pause ends both, so AirPlay and Bluetooth find the speaker free.
Needs in Alpine: apk add ffmpeg py3-pip; pip install --break-system-packages yt-dlp
Used by media.py and admin.py.   --selftest   --try WORDS (searches only)
"""
import email.utils, fcntl, gzip, hashlib, json, os, re, select as wait, struct, subprocess, sys, termios, threading, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

YT = "https://music.youtube.com/"
ITUNES = "https://itunes.apple.com/"
SONGS_ONLY = "EgWKAQIIAWoKEAkQBRAKEAMQBA=="       # the "songs" filter of the search page
ADDRESS_S = 2 * 3600                              # YouTube's addresses work for about 6 hours
UPDATE_S = 24 * 3600
FEED_MAX = 30 << 20
FEED_S = 20
BYTES_S = 44100 * 8                               # what aplay takes in a second
AHEAD = 4 << 20                                   # decoded sound waiting in the pipe, against gaps on slow Wi-Fi: 12 s
# YouTube's direct addresses (140) are refused with 403 about every third time (2026-12); those of HLS (234, 233) work
FORMAT = "234/233/ba[ext=m4a]/ba"
EMPTY = {"active": False, "kind": "", "title": "", "artist": "", "length": 0, "cover": "", "pos": 0, "playing": False, "loading": False, "error": ""}
state = dict(EMPTY)                               # playing: also while it is being prepared
queue = []                                        # songs and episodes: {kind, id, title, artist, length, cover, url}
run = {"at": 0, "turn": 0, "procs": [], "updated": None, "feed": ("", 0, [])}
hooks = {"started": lambda: None, "failed": lambda: None}
lock, finding = threading.RLock(), threading.Lock()


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), "online:", *a, flush=True)


# ---- search

def fetch(url, body=None):
    if not re.match(r"https?://", url):           # feeds come from strangers
        raise ValueError("not a web address")
    head = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"}      # some feeds refuse Python; long ones shrink to a sixth
    if body is not None:
        head.update({"Content-Type": "application/json", "Origin": YT.rstrip("/")})
        body = json.dumps(body).encode()
    r = urllib.request.urlopen(urllib.request.Request(url, body, head), timeout=15)
    return gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r


def youtube(what, **body):
    client = {"clientName": "WEB_REMIX", "clientVersion": time.strftime("1.%Y%m01.01.00"), "hl": "zh-TW", "gl": "TW"}
    with fetch(YT + "youtubei/v1/%s?prettyPrint=false" % what, {"context": {"client": client}, **body}) as r:
        return json.load(r)


def find(tree, key):
    """Every value under this key, however deep: YouTube moves things around."""
    if isinstance(tree, dict):
        for k, v in tree.items():
            if k == key:
                yield v
            else:
                yield from find(v, key)
    elif isinstance(tree, list):
        for v in tree:
            yield from find(v, key)


def seconds(text):
    """'4:30', '1:02:03' or '3723'"""
    n = 0
    for part in (text or "").strip().split(":"):
        if not re.fullmatch(r"\d+(\.\d+)?", part):
            return 0
        n = n * 60 + int(float(part))
    return n


def cover(tree):
    pics = next(find(tree, "thumbnails"), None) or [{}]
    return web_only(next((p for p in pics if p.get("width", 0) >= 120), pics[-1]).get("url", ""))


def web_only(url):
    return url if (url or "").startswith("https://") else ""


def song(vid, title, by, length, tree):
    return {"kind": "song", "id": vid, "title": title, "artist": by.split(" • ")[0], "length": seconds(length), "cover": cover(tree)}


def text(tree):
    return "".join(r.get("text", "") for r in (tree or {}).get("runs", []))


def songs(words):
    out = []
    for row in find(youtube("search", query=words, params=SONGS_ONLY), "musicResponsiveListItemRenderer"):
        cols = [text(c.get("text")) for c in find(row, "musicResponsiveListItemFlexColumnRenderer")]
        vid = next(find(row, "videoId"), None)
        if vid and len(cols) > 1:
            out.append(song(vid, cols[0], cols[1], cols[1].split(" • ")[-1], row.get("thumbnail")))
    return out


def radio(vid):
    """The song itself, then similar ones."""
    out = []
    for row in find(youtube("next", videoId=vid, playlistId="RDAMVM" + vid), "playlistPanelVideoRenderer"):
        if row.get("videoId") and row["videoId"] not in [s["id"] for s in out]:
            out.append(song(row["videoId"], text(row.get("title")), text(row.get("longBylineText")), text(row.get("lengthText")), row.get("thumbnail")))
    return out


def itunes(what, **query):
    with fetch(ITUNES + what + "?" + urllib.parse.urlencode(query)) as r:
        return [{"kind": "show", "id": str(p["collectionId"]), "title": p.get("collectionName", ""), "artist": p.get("artistName", ""),
                 "cover": web_only(p.get("artworkUrl100", "")), "feed": p["feedUrl"]} for p in json.load(r)["results"] if p.get("feedUrl")]


def shows(words):
    return itunes("search", media="podcast", country="TW", limit=20, term=words)


class Limited:
    """A feed without end must not fill the memory."""
    def __init__(self, r):
        self.r, self.left = r, FEED_MAX

    def read(self, n=65536):
        data = self.r.read(min(n, self.left))
        self.left -= len(data)
        return data


def read_feed(r, show, words=None):
    """words: stops when that episode was found ("": the newest). Some feeds have 10 MB, two minutes on slow Wi-Fi, so after FEED_S
    the older ones are left out. Both only while the feed goes from new to old."""
    out, pic, falling, found, end = [], show["cover"], True, 10 * (words == ""), time.monotonic() + FEED_S
    itunes_ns = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    try:
        for _, e in ET.iterparse(Limited(r)):
            if e.tag != "item":
                continue
            sound, image = e.find("enclosure"), e.find(itunes_ns + "image")
            url = sound.get("url", "").strip() if sound is not None else ""
            if re.match(r"https?://", url):
                try:
                    day = email.utils.parsedate_to_datetime(e.findtext("pubDate", "")).timestamp()
                except (TypeError, ValueError, OverflowError):
                    day = 0
                out.append({"kind": "episode", "id": hashlib.sha1(url.encode()).hexdigest()[:12], "title": " ".join(e.findtext("title", "").split())[:200],
                            "artist": show["title"], "length": seconds(e.findtext(itunes_ns + "duration")), "day": day, "url": url,
                            "cover": web_only(image.get("href") if image is not None else "") or pic})
            e.clear()
            falling = falling and (len(out) < 2 or out[-2]["day"] >= out[-1]["day"])
            if words and not found and pick(out[-1:], words) is not None:
                found = len(out) + 10             # some more, to play on
            if falling and len(out) >= 20 and (0 < found <= len(out) or time.monotonic() > end):
                break
    except (ET.ParseError, EOFError) as e:                    # cut off or broken: what came before is still good
        if not out:
            raise
        log("feed:", e)
    return sorted(out, key=lambda i: -i["day"])   # newest first


def episodes(show_id, words=None):
    known, until, eps = run["feed"]               # the page asks for the list, then for one of it
    if known == show_id and time.monotonic() < until:
        return list(eps)
    show = itunes("lookup", id=int(show_id), country="TW")
    if not show:
        return []
    with fetch(show[0]["feed"]) as r:
        eps = read_feed(r, show[0], words)
    if words is None:
        run["feed"] = show_id, time.monotonic() + 600, eps
    return list(eps)


def pick(eps, words):
    """Index of the episode that was asked for by number or words of its title, or None."""
    numbers, plain = re.findall(r"\d+", words), lambda s: re.sub(r"\W", "", s).casefold()
    for i, e in enumerate(eps):
        if all(re.search(r"(?<!\d)0*%s(?!\d)" % n, e["title"]) for n in numbers) if numbers else plain(words) in plain(e["title"]):
            return i


# ---- playback

def update():
    """A newer yt-dlp, at most once a day. Returns whether it is worth another try."""
    if run["updated"] is not None and time.monotonic() - run["updated"] < UPDATE_S:
        return False
    run["updated"] = time.monotonic()
    log("updating yt-dlp")
    r = subprocess.run(["pip", "install", "-q", "--break-system-packages", "--root-user-action=ignore", "-U", "yt-dlp"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    if r.returncode:
        log("update:", r.stderr.strip()[-200:])
    return not r.returncode


def look_up(vid):
    r = subprocess.run(["yt-dlp", "--no-warnings", "--no-playlist", "-f", FORMAT, "--print", "url", "--", YT + "watch?v=" + vid],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    url = r.stdout.strip()
    if r.returncode or not url.startswith("https://"):
        raise RuntimeError(r.stderr.strip()[-200:] or "no address")
    return url


def address(item):
    if item["kind"] == "episode":
        return item["url"]
    with finding:                                 # one at a time: it is hard work for this CPU
        url, until = item.get("found", ("", 0))
        if time.monotonic() > until:
            try:
                url = look_up(item["id"])
            except RuntimeError as e:
                log("yt-dlp:", e)
                if not update():
                    raise
                url = look_up(item["id"])
            item["found"] = url, time.monotonic() + ADDRESS_S
        return url


def commands(url, pos):
    """The whitelist keeps feeds away from local files. HLS reconnects by itself and does not know the other options.
    fastseek: a jump within an MP3 would otherwise load everything before it."""
    direct = [] if ".m3u8" in url else ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10", "-rw_timeout", "20000000"]
    return (["ffmpeg", "-nostdin", "-v", "error", "-progress", "pipe:2", "-protocol_whitelist", "http,https,tcp,tls,crypto",
             "-user_agent", "Mozilla/5.0", *direct, "-fflags", "+fastseek", "-ss", str(pos), "-i", url, "-vn", "-ac", "2", "-ar", "44100", "-f", "s32le", "pipe:1"],
            ["aplay", "-q", "-D", "music", "-t", "raw", "-f", "S32_LE", "-r", "44100", "-c", "2"])


def stream(turn, url, pos):
    """Plays to the end. False if somebody else had their turn meanwhile."""
    decode, play = commands(url, pos)
    out, into = os.pipe()
    try:
        for size in (AHEAD, 1 << 20):             # beyond 1 MB is for root only
            try:
                fcntl.fcntl(into, 1031, size)     # F_SETPIPE_SZ
                break
            except OSError:
                pass
        with lock:
            if run["turn"] != turn:
                return False
            d = subprocess.Popen(decode, stdin=subprocess.DEVNULL, stdout=into, stderr=subprocess.PIPE)
            run["procs"] = [d]
            os.close(into)                        # only ffmpeg may hold it, or aplay never sees the end
            into = None
            p = subprocess.Popen(play, stdin=out)
            run["procs"].append(p)
        rest = b""
        while p.poll() is None:                   # aplay ends last, or first if the speaker is taken
            if not wait.select([d.stderr], [], [], .5)[0]:
                continue
            data = os.read(d.stderr.fileno(), 65536)
            if not data:                          # all decoded; the rest is in the pipe
                p.wait()
                break
            *lines, rest = (rest + data).split(b"\n")
            for line in lines:
                line = line.decode("utf-8", "replace").strip()
                m = re.fullmatch(r"(\w+)=\s*(\S*)", line)
                if not m:
                    log("ffmpeg:", re.sub(r"https?://\S+", "(address)", line)[:200])
                elif m[1] == "out_time_us" and m[2].isdigit() and int(m[2]):
                    waiting = struct.unpack("i", fcntl.ioctl(out, termios.FIONREAD, bytes(4)))[0] / BYTES_S
                    with lock:
                        if run["turn"] == turn:
                            state.update(pos=pos + max(0, int(int(m[2]) / 1000000 - waiting)), loading=False)
    finally:
        for fd in (out, into):
            if fd is not None:
                os.close(fd)
    if p.returncode:
        d.kill()
    codes = d.wait(), p.returncode
    d.stderr.close()
    if run["turn"] != turn:
        return False
    if any(codes):
        raise RuntimeError("playback ended with %d, %d" % codes)
    return True


def show(at, pos, playing):
    run["at"] = at
    state.update(EMPTY, active=True, pos=pos, playing=playing, loading=playing, **{k: queue[at][k] for k in ("kind", "title", "artist", "length", "cover")})


def prepare(item):
    try:
        address(item)
    except Exception as e:                        # it will be tried again when it is due
        log("not prepared:", type(e).__name__, e)


def work(turn):
    failed = tries = 0
    hooks["started"]()
    while True:
        with lock:
            if run["turn"] != turn:
                return
            at, pos, item = run["at"], state["pos"], queue[run["at"]]
            following = queue[at + 1] if at + 1 < len(queue) else None
        try:
            url = address(item)
            if following and not tries:
                threading.Timer(15, prepare, (following,)).start()
            if not stream(turn, url, pos):
                return
            failed = tries = 0
        except Exception as e:
            if run["turn"] != turn:
                return
            log("failed:", type(e).__name__, e)
            item.pop("found", None)
            failed, tries = failed + 1, tries + 1
            if failed >= 4 or (tries >= 2 and not following):
                with lock:
                    if run["turn"] == turn:
                        state.update(playing=False, loading=False, error="沒有播放成功，請稍後再試，或換一首。")
                        hooks["failed"]()
                return
            if tries < 2:
                time.sleep(1)
                continue                          # once more, with a new address, from where it stopped
            tries = 0
        with lock:
            if run["turn"] != turn:
                return
            if not following:
                return stop()
            show(at + 1, 0, True)


def halt():
    """Ends the sound and makes room in the speaker. Threads of an earlier turn give up."""
    with lock:
        run["turn"] += 1
        for p in run["procs"]:
            p.kill()
        for p in run["procs"]:
            p.wait()
        run["procs"] = []


def select(at, pos=0, play=True):
    with lock:
        if not 0 <= at < len(queue):
            return stop()
        halt()
        show(at, max(0, pos), play)
        job = (work, (run["turn"],)) if play else (prepare, (queue[at],))
    threading.Thread(target=job[0], args=job[1], daemon=True).start()


def load(items, at=0, play=True):
    with lock:
        halt()
        queue[:] = items
        select(at, 0, play)


def stop():
    with lock:
        halt()
        queue.clear()
        state.update(EMPTY)


def pause():
    """Whether there was something to pause."""
    with lock:
        if not state["playing"]:
            return False
        halt()
        state.update(playing=False, loading=False)
        return True


def resume():
    with lock:
        if queue and not state["playing"]:
            select(run["at"], state["pos"])


def skip(by, play=True):
    with lock:
        if by < 0 and (state["pos"] > 10 or not run["at"]):
            by = 0                                # back to the beginning first, as everywhere
        select(run["at"] + by, 0, play)


def seek(pos):
    with lock:
        if queue:
            select(run["at"], pos, state["playing"])


def now():
    with lock:
        at = run["at"]
        return {**{k: state[k] for k in ("title", "artist", "length", "cover", "pos", "playing", "loading", "error")}, "album": "", "art": 0, "controls": True,
                "source": "YouTube Music" if state["kind"] == "song" else "Podcast",
                "next": [{"at": i, "title": queue[i]["title"], "artist": queue[i]["artist"]} for i in range(at + 1, min(at + 11, len(queue)))]}


# ---- what the voice and the page ask for

def play_song(vid, play=True):
    if not re.fullmatch(r"[\w-]{11}", vid):
        raise ValueError("not a song")
    items = radio(vid)
    if not items:
        raise RuntimeError("YouTube did not know this song")
    load(items, 0, play)


def play_episode(show_id, episode_id):
    eps = episodes(show_id)
    load(eps, next(i for i, e in enumerate(eps) if e["id"] == episode_id))


def ask_song(words):
    """Gets it ready without a sound, and returns the sentence to say."""
    got = songs(words)
    if not got:
        return ""
    play_song(got[0]["id"], False)
    return "好，播放%s的%s。" % (got[0]["artist"], got[0]["title"])


def ask_podcast(name, which=""):
    for show_ in shows(name)[:3]:                 # some shows have no episodes left
        eps = episodes(show_["id"], which)
        if eps:
            at = pick(eps, which) if which else 0
            load(eps, at or 0, False)
            return "%s播放%s，%s。" % ("好，" if at is not None else "找不到那一集，改為", show_["title"], eps[at or 0]["title"])
    return ""


def start(**functions):
    hooks.update(functions)
    subprocess.run(["killall", "ffmpeg"], stderr=subprocess.DEVNULL)       # left over if assistant.py was restarted


def selftest():
    import io
    global look_up, update, commands, youtube
    assert [seconds(s) for s in ("4:30", "1:02:03", "3723", "x", None, "")] == [270, 3723, 3723, 0, 0, 0]
    run_ = lambda *t: {"runs": [{"text": x} for x in t]}
    pic = {"thumbnails": [{"url": "https://a/60", "width": 60}, {"url": "https://a/120", "width": 120}]}
    col = lambda *t: {"musicResponsiveListItemFlexColumnRenderer": {"text": run_(*t)}}
    youtube = lambda what, **b: [{"musicResponsiveListItemRenderer": {"thumbnail": pic, "x": {"videoId": "abcdefghijk"}, "flexColumns": [
        col("晴天"), col("周杰倫", " • ", "葉惠美", " • ", "4:30")]}}] if what == "search" else [{"playlistPanelVideoRenderer": {
            "videoId": v, "title": run_(v), "longBylineText": run_("周杰倫", " • ", "x"), "lengthText": run_("3:00"), "thumbnail": pic}} for v in ("abcdefghijk", "b" * 11, "b" * 11)]
    assert songs("x") == [{"kind": "song", "id": "abcdefghijk", "title": "晴天", "artist": "周杰倫", "length": 270, "cover": "https://a/120"}], songs("x")
    assert [s["id"] for s in radio("abcdefghijk")] == ["abcdefghijk", "b" * 11]
    feed = "<rss xmlns:itunes='http://www.itunes.com/dtds/podcast-1.0.dtd'><channel>" + "".join(
        "<item><title>EP%s</title><pubDate>%s</pubDate><itunes:duration>1:00</itunes:duration><enclosure url='%s'/></item>" % i for i in (
            ("50 老", "Mon, 01 Jan 2024 00:00:00 GMT", "https://a/1"), ("500 新&lt;b&gt;", "Wed, 01 Jan 2025 00:00:00 +0800", "https://a/2"),
            ("9", "", "file:///etc/passwd")))
    eps = read_feed(io.BytesIO(feed.encode()), {"title": "節目", "cover": ""})                  # cut off in the middle
    assert [e["title"] for e in eps] == ["EP500 新<b>", "EP50 老"] and eps[0]["length"] == 60
    assert [pick(eps, w) for w in ("第50集", "500", "新 b", "51", "沒有")] == [1, 0, 0, None, None]
    many = "<rss><channel>" + "".join("<item><title>%d</title><pubDate>%s</pubDate><enclosure url='https://a/%d'/></item>" % (
        i, email.utils.formatdate(1e9 + i * 86400), i) for i in range(60, 0, -1)) + "</channel></rss>"
    turned = re.sub("<pubDate>.*?</pubDate>", "", many, count=1)              # the first one without a date: read it all
    got = [read_feed(gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(f.encode()))), {"title": "", "cover": ""}, w) for f, w in (
        (many, ""), (turned, ""), (many, "30"), (many, "99"), (many, None))]
    assert [len(g) for g in got] == [20, 60, 41, 60, 60] and got[0][0]["title"] == "60"
    for bad in ("file:///etc/passwd", "ftp://a/b"):
        try:
            fetch(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    did, broken = [], set()

    def look_up(vid):
        did.append(vid)
        if vid in broken:
            raise RuntimeError("gone")
        return "https://" + vid
    update = lambda: False
    commands = lambda url, pos: (["sh", "-c", "echo out_time_us=2000000 >&2; exec sleep .6"], ["cat"])
    hooks.update(started=lambda: did.append("started"), failed=lambda: did.append("failed"))
    until = lambda f: next((True for _ in range(100) if f() or time.sleep(.05)), False)
    assert ask_song("晴天") == "好，播放周杰倫的晴天。" and state["active"] and not state["playing"] and "started" not in did
    resume()
    assert until(lambda: state["pos"] == 2) and not state["loading"] and now()["next"][0]["at"] == 1
    assert pause() and not pause() and not run["procs"] and state["pos"] == 2
    resume()
    assert until(lambda: run["at"] == 1) and until(lambda: not state["active"]), state      # plays on, then ends
    play_song("abcdefghijk")
    seek(90)
    assert until(lambda: state["pos"] == 92), state
    skip(-1)
    assert run["at"] == 0 and state["pos"] == 0
    skip(1)
    assert state["title"] == "b" * 11
    skip(1)
    assert not state["active"]
    broken.update(("abcdefghijk", "b" * 11))
    did.clear()
    play_song("abcdefghijk")
    assert until(lambda: state["error"]) and not state["playing"] and did[-1] == "failed" and did.count("b" * 11) == 2, did
    stop()
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--try" in sys.argv:
        words = sys.argv[-1]
        for got in (songs(words), shows(words)):
            print(*("%s  %s  %s  %d" % (i["id"], i["title"], i["artist"], i.get("length", 0)) for i in got[:5]), sep="\n")
    else:
        sys.exit(__doc__)
