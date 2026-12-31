#!/usr/bin/env python3
"""The three AI steps of the assistant: hear (speech to text), think (answer), say (text to speech).

Each step runs on Gemini, OpenAI, or any server with the OpenAI-compatible API (Ollama, LM Studio, LocalAI, ...).
Settings are in CONF, written by admin.py, which offers Gemini and OpenAI; other servers: set mode "custom" there by hand. Standard library only.   --selftest
"""
import array, base64, datetime, json, os, re, secrets, struct, sys, threading, time, urllib.error, urllib.parse, urllib.request, wave

DIR = "/data/lucia/"
CONF, OLD_KEY_FILE = DIR + "ai.json", DIR + "ai.env"        # ai.env: Gemini key only, read until ai.json exists
STEPS = ("hear", "think", "say")
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/"
GEMINI_CHAT, GEMINI_TTS = "gemini-3.5-flash-lite", "gemini-3.8-flash-lite-tts"
GEMINI_VOICE = "Kore"
STYLE = "warm, gentle and relaxed, like chatting with a friend"   # then redo the prompts: wifi_setup.py --make-voice
OPENAI = "https://api.openai.com/v1"
# gpt-audio-1.5 reads the answer aloud: OpenAI shuts down every /audio/speech model on 2027-01-06
OPENAI_MODELS = {"hear": "gpt-transcribe", "think": "gpt-6-luna", "say": "gpt-audio-1.5"}
OPENAI_VOICE = "alloy"
UNCLEAR = "我沒聽清楚，請再說一次。"
PROMPT = ("你是智慧音箱 Lucia mini X 的語音助理，名字叫 Lucia。用台灣繁體中文口語回答，簡短自然，通常一到三句。"
          "回答會被直接唸出來，不要用 Markdown、條列、表情符號或網址。%s你不能控制其他裝置，遇到時請直說。"
          "如果錄音聽不清楚或沒有人說話，就說沒聽清楚，請對方再說一次。使用者沒說地點時，預設在%s。%s現在時間：%s")
# media.voice() carries these out. Plain text, so that it works with every service
PLAY = ("使用者想聽音樂、podcast，或要控制播放時，只輸出下面其中一行指令，不要加任何其他文字："
        "[[song 歌手 歌名]]、[[podcast 節目名稱]]（最新一集）、[[podcast 節目名稱|單集關鍵字或集數]]、[[pause]]、[[resume]]、[[next]]、[[prev]]。"
        "集數用阿拉伯數字。只說想聽某種音樂時，自己選一首合適的歌。只是問歌曲或節目的問題時，照常回答，不要輸出指令。")
# From the second turn on, when nobody pressed the key for it
END = "[[end]]"
FOLLOW = ("這段錄音是你回答完後自動錄的，不一定是在跟你說話。如果使用者表示不用了、謝謝或再見，或者只是旁人聊天、電視聲、雜音，"
          "就只輸出 " + END + "，不要加任何其他文字，也不要說沒聽清楚。")
SEARCH = "天氣、新聞等即時資訊請用 Google 搜尋查證後再回答。"
NO_SEARCH = "你不能上網，天氣、新聞、股價等即時資訊請直接說查不到，不要猜。"


# ---- settings

def defaults():
    step = {"by": "gemini", "url": "", "model": "", "key": ""}
    return {"mode": "gemini", "gemini_key": "", "openai_key": "", "place": "台北市", "persona": "", "again": False,
            "hear": dict(step), "think": dict(step), "say": dict(step, voice="")}


def load():
    cfg = defaults()
    try:
        with open(CONF) as f:
            saved = json.load(f)
    except FileNotFoundError:
        try:
            with open(OLD_KEY_FILE) as f:
                cfg["gemini_key"] = next((l.split("=", 1)[1].strip() for l in f if l.startswith("GEMINI_API_KEY=")), "")
        except FileNotFoundError:
            pass
        return cfg
    for k, v in saved.items():
        if k in STEPS:
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def write(path, text):
    """Write + rename: safe if the plug is pulled. Readable by root only."""
    with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)


def save(cfg):
    write(CONF, json.dumps(cfg, ensure_ascii=False, indent=1))
    if os.path.exists(OLD_KEY_FILE):
        os.remove(OLD_KEY_FILE)


def step(cfg, name):
    """What runs this step: {by, url, model, key, voice}"""
    by = cfg[name]["by"] if cfg["mode"] == "custom" else cfg["mode"]
    if by == "gemini":
        return {"by": by, "key": cfg["gemini_key"]}
    if by == "openai":
        return {"by": by, "url": OPENAI, "key": cfg["openai_key"], "model": OPENAI_MODELS[name], "voice": OPENAI_VOICE}
    return cfg[name]


def missing(cfg):
    """'' or what still has to be filled in."""
    for name, label in zip(STEPS, ("聽", "想", "說")):
        s = step(cfg, name)
        if s["by"] == "custom":
            if not s["url"] or not s["model"]:
                return "「%s」還沒填網址或模型。" % label
        elif not s["key"]:
            return "請填入 %s 金鑰。" % {"gemini": "Gemini", "openai": "OpenAI"}[s["by"]]
    return ""


# ---- requests

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):                          # a redirect would carry the key to another server
        return None


opener = urllib.request.build_opener(NoRedirect)


def gemini(key, model, method, body):
    return opener.open(urllib.request.Request(GEMINI + model + ":" + method, json.dumps(body).encode(),
                                              {"x-goog-api-key": key, "Content-Type": "application/json"}), timeout=20)


def compatible(s, path, body=None, kind="application/json", timeout=None):
    head = {"Authorization": "Bearer " + s["key"]} if s["key"] else {}
    if body is not None:
        head["Content-Type"] = kind
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
    # a home computer may first have to load the model
    return opener.open(urllib.request.Request(s["url"] + path, body, head), timeout=timeout or (90 if s["by"] == "custom" else 30))


def explain(e):
    """An exception as one sentence for the settings page."""
    if isinstance(e, urllib.error.HTTPError):
        try:
            m = json.loads(e.read(20000))
            m = m[0] if isinstance(m, list) else m
            m = m.get("error", m)
            detail = str(m.get("message", "") if isinstance(m, dict) else m)[:160]
        except Exception:
            detail = ""
        why = ("金鑰不對或沒有權限" if e.code in (401, 403) or "API key not valid" in detail else "找不到這個模型或路徑" if e.code == 404
               else "超過用量限制，或帳號沒有額度" if e.code == 429 else "網址被轉到別處，請填最後的網址" if 300 <= e.code < 400
               else "伺服器回報錯誤 %d" % e.code)
        return why + ("（%s）" % detail if detail else "")
    if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
        return "太久沒有回應"
    if isinstance(e, OSError):
        return "連不上，請確認音箱的網路正常，稍後再試"
    if isinstance(e, RuntimeError):
        return str(e)
    return "回應的格式不對，可能不是相容的服務"


# ---- hear

def hear(s, wav):
    if s["by"] == "gemini":
        with gemini(s["key"], GEMINI_CHAT, "generateContent", {"contents": [{"role": "user", "parts": [
                wav_part(wav), {"text": "逐字寫下錄音裡說的話，只輸出那些文字，中文用台灣繁體。沒有人說話就輸出 NONE。"}]}]}) as r:
            text = gemini_text(json.load(r))
        text = re.sub(r"(?<=[\u3000-\u9fff\uff00-\uffef]) +(?=[\u3000-\u9fff\uff00-\uffef])", "", text)      # it likes to space characters out
        return "" if text.strip(" .。") == "NONE" else text
    edge = secrets.token_hex(16)
    body = ("--%s\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n%s\r\n--%s\r\nContent-Disposition: form-data; "
            "name=\"file\"; filename=\"speech.wav\"\r\nContent-Type: audio/wav\r\n\r\n" % (edge, s["model"], edge)).encode()
    with compatible(s, "/audio/transcriptions", body + wav + ("\r\n--%s--\r\n" % edge).encode(),
                    "multipart/form-data; boundary=" + edge) as r:
        return json.loads(r.read(1 << 20))["text"].strip()


# ---- think

def wav_part(wav):
    return {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav).decode()}}


def gemini_text(reply):
    parts = reply["candidates"][0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


def system(cfg, search):
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    persona = "使用者希望你的個性：" + cfg["persona"] + "。" if cfg["persona"] else ""
    return PROMPT % (SEARCH if search else NO_SEARCH, cfg["place"], persona,
                     now.strftime("%Y-%m-%d %H:%M 星期") + "一二三四五六日"[now.weekday()]) + "\n" + PLAY + (FOLLOW if cfg.get("follow") else "")


def think(cfg, history, user):
    """history: [(user, answer)]; a user turn is text, or WAV bytes when Gemini listens by itself."""
    s = step(cfg, "think")
    if s["by"] == "gemini":
        part = lambda u: wav_part(u) if isinstance(u, bytes) else {"text": u}
        turns = [t for u, a in history for t in ({"role": "user", "parts": [part(u)]}, {"role": "model", "parts": [{"text": a}]})]
        with gemini(s["key"], GEMINI_CHAT, "generateContent", {
                "systemInstruction": {"parts": [{"text": system(cfg, True)}]},
                "contents": turns + [{"role": "user", "parts": [part(user)]}],
                "tools": [{"google_search": {}}], "generationConfig": {"maxOutputTokens": 1024}}) as r:
            text = gemini_text(json.load(r))
    else:
        turns = [t for u, a in history if isinstance(u, str) for t in ({"role": "user", "content": u}, {"role": "assistant", "content": a})]
        body = {"model": s["model"], "messages": [{"role": "system", "content": system(cfg, False)}] + turns + [{"role": "user", "content": user}]}
        if s["by"] == "openai":
            body["reasoning_effort"] = "none"                # quicker; other servers may not know the field
        with compatible(s, "/chat/completions", body) as r:
            text = json.loads(r.read(4 << 20))["choices"][0]["message"]["content"] or ""
        text = re.sub(r"(?s)^.*</think>", "", text).strip()  # some local models think aloud
    if not text:
        raise RuntimeError("沒有給出回答")
    return text


def answer(cfg, history, wav):
    """-> (user turn for the history or None, answer)"""
    if step(cfg, "hear")["by"] == step(cfg, "think")["by"] == "gemini":
        return wav, think(cfg, history, wav)                 # one request, and it hears the tone too
    text = hear(step(cfg, "hear"), wav)
    return (text, think(cfg, history, text)) if text else (None, UNCLEAR)


# ---- say: all of these yield 24 kHz s16 mono

def audio_only(pcm):
    """Google may append a C2PA signature (not sound) to the samples; played, it is a loud noise."""
    i = pcm.find(b"jumdc2pa")
    return pcm if i < 0 else pcm[:max(0, i - 20)]            # "C2PA" size, size "jumb", size


def sse(r):
    for line in r:
        if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
            yield json.loads(line[5:])


def gemini_say(key, text, model=GEMINI_TTS):
    with gemini(key, model, "streamGenerateContent?alt=sse", {
            "contents": [{"parts": [{"text": text, "speechMetadata": {"style": STYLE}}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": GEMINI_VOICE}}}}}) as r:
        for event in sse(r):
            for c in event.get("candidates", []):
                for part in c.get("content", {}).get("parts", []):
                    if "inlineData" in part:
                        raw = base64.b64decode(part["inlineData"]["data"])
                        yield audio_only(raw)
                        if b"jumdc2pa" in raw:
                            return


def openai_say(s, text):
    with compatible(s, "/chat/completions", {
            "model": s["model"], "modalities": ["text", "audio"], "audio": {"voice": s["voice"], "format": "pcm16"}, "stream": True,
            "messages": [{"role": "system", "content": "你是朗讀工具。用溫柔親切的台灣國語，把使用者給的文字一字不差唸出來。"
                                                       "不要回答、不要增加或省略任何字。"}, {"role": "user", "content": text}]}) as r:
        for event in sse(r):
            for c in event.get("choices", []):
                data = (c.get("delta", {}).get("audio") or {}).get("data")
                if data:
                    yield base64.b64decode(data)


def read_wav(r):
    """WAV stream of any sample rate -> 24 kHz s16 mono. Sizes in streamed headers are often dummies."""
    def take(n):
        d = r.read(n)
        if len(d) < n:
            raise RuntimeError("伺服器沒有回傳完整的 WAV")
        return d
    head = r.read(12)
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise RuntimeError("伺服器沒有回傳 WAV 格式的聲音")
    fmt = None
    while True:
        name, size = struct.unpack("<4sI", take(8))
        if name == b"data":
            break
        body = take(size + size % 2)
        if name == b"fmt ":
            fmt = struct.unpack("<HHIIHH", body[:16])
    if not fmt or fmt[0] not in (1, 0xFFFE) or fmt[5] != 16 or not fmt[1] or not 8000 <= fmt[2] <= 192000:
        raise RuntimeError("只支援 16-bit PCM 的 WAV")
    channels, rate = fmt[1], fmt[2]
    left = size if 0 < size < 0x7FFFF000 else 1 << 62
    left = min(left, 180 * rate * channels * 2)              # never talk for more than 3 minutes
    frame, rest, prev, pos = 2 * channels, b"", 0, 0.0
    # ponytail: linear interpolation; a low-pass filter first if servers above 24 kHz sound harsh
    while left > 0:
        d = r.read(min(9600, left))
        if not d:
            break
        left -= len(d)
        d = rest + d
        cut = len(d) - len(d) % frame
        rest = d[cut:]
        a = array.array("h", d[:cut])[::channels]
        if rate == 24000:
            yield a.tobytes()
        elif a:
            a.insert(0, prev)                                # a[0] is the last sample of the chunk before
            out, step_, end = array.array("h"), rate / 24000, len(a) - 1
            while pos < end:
                k = int(pos)
                out.append(int(a[k] + (a[k + 1] - a[k]) * (pos - k)))
                pos += step_
            pos -= end
            prev = a[-1]
            yield out.tobytes()


def say(cfg, text):
    s = step(cfg, "say")
    if s["by"] == "gemini":
        return gemini_say(s["key"], text)
    if s["by"] == "openai":
        return openai_say(s, text)

    def custom():
        body = {"model": s["model"], "input": text, "response_format": "wav"}
        if s.get("voice"):
            body["voice"] = s["voice"]
        with compatible(s, "/audio/speech", body) as r:
            yield from read_wav(r)
    return custom()


# ---- check all three before saving

def sample():
    """A sentence we know, as the microphone would record it: 16 kHz s16."""
    import io
    with wave.open(DIR + "voice/ok.wav") as f:               # 48 kHz s32
        a = array.array("i", f.readframes(f.getnframes()))[::3]
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(array.array("h", [v >> 16 for v in a]).tobytes())
    return out.getvalue()


def check(cfg):
    """{step: (worked, message)}"""
    def try_hear():
        text = hear(step(cfg, "hear"), sample())
        if not text:
            raise RuntimeError("沒有聽出內容")
        return "聽到「%s」" % text[:60]

    def try_think():
        return "回答「%s」" % think(cfg, [], "請用一句話跟我打招呼。")[:60]

    def try_say():
        n = sum(map(len, say(cfg, "你好，我是 Lucia。")))
        if n < 4800:
            raise RuntimeError("沒有產生聲音")
        return "產生了 %.1f 秒的聲音" % (n / 48000)
    out = {}

    def run(name, job):
        t = time.time()
        try:
            out[name] = True, "%s，花了 %.1f 秒" % (job(), time.time() - t)
        except Exception as e:
            out[name] = False, explain(e)
    jobs = [threading.Thread(target=run, args=j) for j in zip(STEPS, (try_hear, try_think, try_say))]
    for j in jobs:
        j.start()
    for j in jobs:
        j.join()
    return out


def fake_server(seen):
    """A small OpenAI-compatible server for the self-test."""
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body, code=200, **head):
            self.send_response(code)
            for k, v in head.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization"), b""))
            if self.path.startswith("/moved"):
                return self.send(b"", 302, Location="/v1/models")
            self.send(b"{}")

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization"), body))
            if b"broken" in body:
                return self.send(b'{"error":{"message":"no such <model>"}}', 404)
            if self.path == "/v1/audio/transcriptions":
                self.send(json.dumps({"text": " 今天好嗎 "}).encode())
            elif self.path == "/v1/chat/completions":
                self.send(json.dumps({"choices": [{"message": {"content": "<think>嗯</think>\n很好。"}}]}).encode())
            else:                                            # 1 s, 16 kHz stereo, dummy sizes as when streaming
                pcm = struct.pack("<hh", 1000, -9) * 16000
                self.send(b"RIFF\xff\xff\xff\xffWAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, 16000, 64000, 4, 16)
                          + b"LIST\x03\0\0\0abc\0data\xff\xff\xff\xff" + pcm)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d" % server.server_address[1]


def selftest():
    global CONF, OLD_KEY_FILE, sample
    import tempfile
    assert audio_only(b"ab" * 9 + b"C2PA\x1c\x1e\0\0\0\0\x1e\x1cjumb\0\0\0\x1ejumdc2pa rest") == b"ab" * 9 and audio_only(b"abcd") == b"abcd"
    seen = []
    server, base = fake_server(seen)
    cfg = defaults()
    assert missing(cfg) and step(cfg, "hear")["by"] == "gemini"
    cfg["mode"] = "custom"
    for k in STEPS:
        cfg[k].update(by="custom", url=base + "/v1", model="m", key="" if k == "say" else "k-" + k)
    assert not missing(cfg)
    turn, text = answer(cfg, [(b"old recording", "x"), ("早", "早安")], b"RIFFwav")
    assert (turn, text) == ("今天好嗎", "很好。"), (turn, text)
    msgs = json.loads(seen[1][2])["messages"]
    assert [m["content"] for m in msgs[1:]] == ["早", "早安", "今天好嗎"] and "不能上網" in msgs[0]["content"]
    pcm = array.array("h", b"".join(say(cfg, "嗨")))
    assert abs(len(pcm) - 24000) < 5 and set(pcm[5:]) == {1000}, (len(pcm), set(pcm))
    assert [a for _, a, _ in seen] == ["Bearer k-hear", "Bearer k-think", None]
    try:
        compatible({"by": "custom", "url": base, "key": "secret"}, "/moved")
        raise AssertionError("followed a redirect")
    except urllib.error.HTTPError as e:
        assert "轉到別處" in explain(e)
    sample = lambda: b"RIFFwav"
    cfg["think"]["model"] = "broken"
    got = check(cfg)
    assert [got[k][0] for k in STEPS] == [True, False, True] and "找不到這個模型" in got["think"][1], got
    server.shutdown()
    server.server_close()
    assert "連不上" in check(cfg)["hear"][1]
    with tempfile.TemporaryDirectory() as d:
        CONF, OLD_KEY_FILE = d + "/ai.json", d + "/ai.env"
        with open(OLD_KEY_FILE, "w") as f:
            f.write("GEMINI_API_KEY=abc\n")
        old = load()
        assert old["gemini_key"] == "abc" and not missing(old)
        save(cfg)
        assert load() == cfg and not os.path.exists(OLD_KEY_FILE) and os.stat(CONF).st_mode & 0o777 == 0o600
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else sys.exit(__doc__)
