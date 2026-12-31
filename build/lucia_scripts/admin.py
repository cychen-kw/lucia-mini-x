#!/usr/bin/env python3
"""Settings page at http://lucia-mini.local to see and adjust the speaker and choose the AI services. assistant.py runs it as a thread.

The first password is FIRST_PASSWORD on every speaker; each page asks for a new one until it is changed. Plain HTTP: home network only.
  --selftest
"""
import copy, fcntl, glob, hashlib, hmac, html, http.cookies, json, os, re, secrets, shutil, socket, sys, tempfile, threading, time, urllib.parse, urllib.request

import ai, bluetooth, media, online
import assistant as speaker
import wifi_setup
from wifi_setup import DIR, NAME_FILE, Handler as Base, Server, host, log, page

FIRST_PASSWORD = "00000000"
HASH_FILE = DIR + "admin_password"                               # removed by the factory reset, like ai.CONF
SESSION_S = 3600
DEFAULT_NAME = "Lucia mini X"                                     # as in boot.sh
sessions, slow = {}, threading.Lock()                             # cookie -> expiry
drafts, testing = {}, threading.Lock()                            # cookie -> settings that failed the test, keys included


def digest(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 50000).hex()


def right(pw):
    try:
        with open(HASH_FILE) as f:
            salt, want = f.read().split()
    except FileNotFoundError:
        return hmac.compare_digest(pw.encode(), FIRST_PASSWORD.encode())
    return hmac.compare_digest(digest(pw, salt), want)


def set_password(pw):
    salt = secrets.token_hex(16)
    ai.write(HASH_FILE, salt + " " + digest(pw, salt))


def from_form(q, old):
    """The submitted AI settings on top of the old ones. An empty key field keeps the key."""
    cfg = copy.deepcopy(old)

    def key(name, was):
        new = q.get(name, "").strip()
        if new and not re.fullmatch(r"[\x21-\x7e]{1,300}", new):
            raise ValueError("金鑰格式不對，請整串重新複製貼上。")
        return new or was
    if q.get("mode") not in ("gemini", "openai"):
        raise ValueError("請選擇 AI 服務。")
    cfg["mode"] = q["mode"]
    for k in ("gemini_key", "openai_key"):
        cfg[k] = key(k, cfg[k])
    if ai.missing(cfg):
        raise ValueError(ai.missing(cfg))
    return cfg


def cpu_times():
    with open("/proc/stat") as f:
        t = [int(x) for x in f.readline().split()[1:9]]
    return sum(t), t[3] + t[4]                                    # all, idle + waiting for the disk


def cpu_percent(old, new):
    """The kernel switches cores off and on, which can turn the counters back; None then."""
    total, idle = new[0] - old[0], new[1] - old[1]
    return round(100 * (total - idle) / total) if total > 0 and 0 <= idle <= total else None


def status():
    """What the speaker does right now; None where it cannot be read."""
    out = dict.fromkeys(("wifi", "signal", "ip", "airplay", "playing", "volume", "muted", "cpu", "temp", "mem", "disk", "up"))

    def wifi():
        info = dict(l.split("=", 1) for l in host("wpa_cli", "-i", "wlan0", "-p", "/tmp/wpa_supplicant", "status").stdout.splitlines() if "=" in l)
        name = re.sub(rb"\\x([0-9a-f]{2})", lambda m: bytes([int(m[1], 16)]), info.get("ssid", "").encode())
        out.update(wifi=name.decode("utf-8", "replace") or None, ip=info.get("ip_address"))

    def signal():
        m = re.search(r"signal: (-?\d+)", host("iw", "dev", "wlan0", "link").stdout)
        out["signal"] = m and ("強" if int(m[1]) >= -60 else "中等" if int(m[1]) >= -72 else "弱")

    def airplay():
        with open("/proc/net/tcp") as f:
            out["airplay"] = ":1388 00000000:0000 0A" in f.read()          # port 5000, listening

    def cpu():
        old = cpu_times()
        time.sleep(.2)
        out["cpu"] = cpu_percent(old, cpu_times())

    def temp():
        for zone in glob.glob("/sys/class/thermal/thermal_zone*/"):
            with open(zone + "type") as f, open(zone + "temp") as t:
                if f.read().strip() == "mtktscpu":
                    out["temp"] = round(int(t.read()) / 1000)

    def memory():
        with open("/proc/meminfo") as f:
            m = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in f}
        out["mem"] = m["MemTotal"] - m["MemAvailable"], m["MemTotal"]

    def disk():
        d = shutil.disk_usage(DIR)
        out["disk"] = d.used, d.total

    def up():
        with open("/proc/uptime") as f:
            out["up"] = int(float(f.read().split()[0]))
    for probe in (cpu, temp, memory, disk, up, wifi, signal, airplay, lambda: out.update(playing=speaker.speaker_busy()),
                  lambda: out.update(volume=speaker.get_volume()), lambda: out.update(muted=speaker.muted())):
        try:                                                      # one that fails must not hide the others
            probe()
        except Exception as e:
            log("admin: status:", type(e).__name__, e)
    out["bluetooth"] = bluetooth.run["ready"]
    out["assistant"] = "還沒設定 AI" if ai.missing(ai.load()) else "麥克風已靜音" if out["muted"] else "可以使用"
    return out


ICONS = {
    "/": "<rect x=6 y=3 width=12 height=18 rx=3 /><circle cx=12 cy=14.5 r=3 /><path d='M12 7h.01'/>",
    "/listen": "<path d='M9 18V5l11-2v13'/><circle cx=6 cy=18 r=3 /><circle cx=17 cy=16 r=3 />",
    "/ai": "<path d='M4 5h16v11H11l-5 4v-4H4z'/><path d='M8.5 10.5h.01M12 10.5h.01M15.5 10.5h.01'/>",
    "/personal": "<circle cx=12 cy=8 r=4 /><path d='M4 21c0-4 3.5-6.5 8-6.5s8 2.500 8 6.500'/>",
    "/password": "<rect x=5 y=11 width=14 height=10 rx=2 /><path d='M8 11V8a4 4 0 0 1 8 0v3'/>",
    "prev": "<path d='M18 6v12l-9-6zM6 6v12'/>", "next": "<path d='M6 6v12l9-6zM18 6v12'/>",
    "toggle": "<path class=go d='M8 5v14l11-7z'/><path class=stop d='M8 5v14M16 5v14'/>",
    "yes": "<path d='M5 12.5l4.500 4.500L19 7.500'/>", "no": "<path d='M6.500 6.500l11 11M17.500 6.500l-11 11'/>"}
VIEWS = {"/": "音箱", "/listen": "點播", "/ai": "AI 服務", "/personal": "個人化", "/password": "密碼"}


def icon(name):
    return ("<svg viewBox='0 0 24 24' width=20 height=20 fill=none stroke=currentColor stroke-width=1.8 stroke-linecap=round "
            "stroke-linejoin=round aria-hidden=true>%s</svg>" % ICONS[name])


HEAD = """<link rel=manifest href=/app.webmanifest><link rel=apple-touch-icon href=/app.png><link rel=icon href=/app.png><meta name=theme-color content=#f4f6f9 media="(prefers-color-scheme:light)"><meta name=theme-color content=#11151b media="(prefers-color-scheme:dark)"><meta name=apple-mobile-web-app-capable content=yes>
<meta name=mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content=Lucia><script>try{const t=localStorage.theme;if(t)document.documentElement.dataset.theme=t}catch(e){}</script><style>
.shell{display:grid;grid-template-columns:14.5rem minmax(0,1fr);min-height:100vh}
.side{position:sticky;top:0;height:100vh;display:flex;flex-direction:column;padding:1.75rem 1rem 1.25rem;background:var(--card);border-right:1px solid var(--line)}
.brand{font-weight:700;font-size:1.125rem;margin:0 .75rem 1.25rem}
nav{display:grid;gap:.125rem}nav a{display:flex;align-items:center;gap:.625rem;min-height:2.75rem;padding:0 .75rem;border-radius:.5rem;color:var(--ink);text-decoration:none}
nav a:hover{background:var(--bg)}nav a[aria-current]{background:var(--tint);color:var(--blue);font-weight:600}
.tools{margin-top:auto;display:grid;gap:.75rem;padding:0 .25rem}.tools label{margin:0 0 .25rem;font-weight:400;font-size:.875rem;color:var(--soft)}.tools button{width:100%}
main{padding:2.25rem 2.5rem 4rem;width:100%;max-width:49rem}main>h1:not(:first-child){margin-top:0}
.group{background:var(--card);border:1px solid var(--line);border-radius:.625rem;margin:0 0 1.25rem}.group>*{padding:.875rem 1.125rem;margin:0}.group>*+*{border-top:1px solid var(--line)}
.row{display:flex;align-items:center;justify-content:space-between;gap:.5rem 1.5rem;min-height:3.5rem}.row>:first-child{flex:none}.row>:last-child{text-align:right;overflow-wrap:anywhere;min-width:0}
.row label,.row b,.name{font-weight:600;margin:0}.row small{display:block;font-weight:400}.row>div{text-align:left}.row>div:first-child{flex:1}
dl dt{font-weight:600}dl dd{margin:0;display:flex;gap:.5rem;align-items:center}dd:before{content:"";flex:none;width:1.125rem;height:1.125rem;background:var(--good);-webkit-mask:var(--i);mask:var(--i)}
dd.yes{--i:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23000' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M5 12.5l4.5 4.5L19 7.5'/%3E%3C/svg%3E")}dd.no{color:var(--bad);font-weight:600;--i:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23000' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M6.5 6.5l11 11M17.5 6.5l-11 11'/%3E%3C/svg%3E")}dd.no:before{background:var(--bad)}dd.num{font-variant-numeric:tabular-nums}dd.num:before{content:none}dd.off{--i:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23000' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M5 12h14'/%3E%3C/svg%3E")}dd.off:before{background:var(--soft)}
input:disabled{opacity:.5;cursor:default}
.song{display:flex;flex-wrap:wrap;gap:.875rem;align-items:center}.song>div:not(.keys){flex:1 1 12rem}.song img{border-radius:.375rem;object-fit:cover;flex:none}.song div{min-width:0;overflow-wrap:anywhere}.song small{display:block}
.group>.line{display:grid;grid-template-columns:minmax(2.75rem,auto) minmax(0,1fr) minmax(2.75rem,auto);gap:.875rem;align-items:center;padding-block:.375rem}.line input[type=range]{grid-column:auto}
.line label,.line output{margin:0;font-weight:600}.line small,.line output{font-variant-numeric:tabular-nums}.line>:last-child{text-align:right}.find{display:grid;grid-template-columns:1fr auto;gap:.75rem;margin:0 0 1.25rem}.kinds{grid-column:1/-1;justify-self:start;display:flex;border:1px solid var(--edge);border-radius:.5rem;background:var(--card)}
.kinds label{position:relative;display:grid;place-items:center;min-width:6.5rem;min-height:2.75rem;margin:0;padding:0 1rem;border-radius:.4375rem;font-weight:600;cursor:pointer}.kinds label:hover{background:var(--bg)}
.kinds input{appearance:none;position:absolute;inset:0;margin:0;border-radius:inherit;cursor:pointer}.kinds label:has(:checked){background:var(--tint);color:var(--blue)}
.list{list-style:none;padding:0}.list:empty{display:none}.list li{padding:0}.list button{display:flex;gap:.875rem;align-items:center;width:100%;min-height:3.5rem;padding:.625rem 1.125rem;border:0;border-radius:.6rem;background:none;color:var(--ink);text-align:left;font-weight:600}
.list button:hover{background:var(--bg);filter:none}.list img{width:3rem;height:3rem;border-radius:.375rem;object-fit:cover;flex:none}.list svg{flex:none;color:var(--soft)}.list span{flex:1;min-width:0;overflow-wrap:anywhere}.list small{display:block;font-weight:400}
.keys{display:grid;grid-template-columns:repeat(3,minmax(3.5rem,1fr));gap:.625rem}.keys button{display:grid;place-items:center;padding:.5rem}#now.on .go,#now:not(.on) .stop{display:none}
.vol{display:grid;grid-template-columns:1fr auto;gap:.25rem 1rem;align-items:center}.vol label{margin:0;font-weight:600}.vol output{font-size:1.5rem;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.2}
input[type=range]{appearance:none;grid-column:1/-1;width:100%;height:2.75rem;margin:0;cursor:pointer;background:none;border-radius:.5rem}
input[type=range]::-webkit-slider-runnable-track{height:.5rem;border-radius:.25rem;background:linear-gradient(var(--fill),var(--fill)) 0/calc(var(--v)*1%) no-repeat var(--rail)}
input[type=range]::-webkit-slider-thumb{appearance:none;width:1.75rem;height:1.75rem;margin-top:-.625rem;border:2px solid var(--fill);border-radius:50%;background:#fff}
input[type=range]::-moz-range-track{height:.5rem;border-radius:.25rem;background:var(--rail)}input[type=range]::-moz-range-progress{height:.5rem;border-radius:.25rem;background:var(--fill)}
input[type=range]::-moz-range-thumb{box-sizing:border-box;width:1.75rem;height:1.75rem;border:2px solid var(--fill);border-radius:50%;background:#fff}
.switch{appearance:none;flex:none;width:3.25rem;height:2rem;margin:0;border:1px solid var(--edge);border-radius:1rem;background:var(--bg);cursor:pointer;position:relative;transition:background-color .15s}
.switch:before{content:"";position:absolute;inset:.25rem auto .25rem .25rem;width:1.375rem;border-radius:50%;background:var(--edge);transition:transform .15s,background-color .15s}
.switch:checked{background:var(--fill);border-color:var(--fill)}.switch:checked:before{transform:translateX(1.25rem);background:#fff}
.pick{display:flex;gap:.75rem;align-items:flex-start;cursor:pointer;font-weight:600}.pick:hover{background:var(--bg)}.pick:first-child{border-radius:.6rem .6rem 0 0}.pick:last-child{border-radius:0 0 .6rem .6rem}.pick:has(:checked){background:var(--tint)}
.pick input{width:1.125rem;height:1.125rem;margin:.22rem 0 0;flex:none}.pick small{display:block;font-weight:400}
#wform label{margin-top:1rem}#wform>label:first-child{margin-top:0}#wform .actions{margin:1.25rem 0 0}fieldset{border:0;padding:0;margin:0;min-width:0}legend{font-size:1.0625rem;font-weight:700;padding:0;margin:0 0 .625rem}legend+.soft{margin-top:0}#keys{margin-top:.75rem}.fields label{margin-top:0}.fields small{display:block;margin-top:.375rem}.group>[hidden]:first-child+*{border-top:0}
@media(display-mode:standalone){.browser{display:none}}
.row small,.soft{text-wrap:pretty}.tip{background:var(--tint);padding:.75rem 1rem;border-radius:.5rem;margin:0 0 1.25rem}

.actions{display:flex;flex-wrap:wrap;gap:.75rem;margin:1.5rem 0}.after{margin-top:2.5rem}
.err ul,.ok ul{list-style:none;margin:.625rem 0 0;padding:0;display:grid;gap:.5rem}.err li,.ok li{display:grid;grid-template-columns:1.25rem 1fr;gap:.5rem;overflow-wrap:anywhere}.err svg,.ok svg{margin-top:.12rem}.err li.yes{color:var(--ink)}
@media(max-width:47.99rem){.shell{display:block}.side{position:static;height:auto;display:grid;grid-template-columns:1fr auto;align-items:center;gap:.75rem;padding:.75rem 1rem 0;border-right:0;border-bottom:1px solid var(--line)}
.brand{margin:0}.tools{grid-row:1;grid-column:2;margin:0;padding:0;display:flex}.tools label{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}.tools select{width:auto}.tools button{width:auto;white-space:nowrap;padding:.5rem .75rem}
nav{grid-column:1/-1;grid-template-columns:repeat(5,1fr);gap:0;margin:0 -.25rem}nav a{justify-content:center;border-radius:0;border-bottom:3px solid transparent;padding:0;font-size:.9375rem}nav svg{display:none}nav a[aria-current]{background:none;border-color:var(--blue)}
main{padding:1.5rem 1rem 3rem}.actions button{flex:1}}
@media(max-width:35.99rem){.keys{flex:1 0 100%}.kinds{justify-self:stretch}.kinds label{flex:1}}
</style>"""
THEME = """<script>{const s=document.getElementById('theme'),r=document.documentElement;s.value=r.dataset.theme||'';
s.onchange=()=>{if(s.value)r.dataset.theme=s.value;else delete r.dataset.theme;try{s.value?localStorage.theme=s.value:delete localStorage.theme}catch(e){}}}</script>"""
# Both pages with a player: extra(s) and LAST come from the page
PLAYER = ("<p id=said role=alert class=err hidden></p><section id=now class=group hidden aria-label=正在播放><div class=song><img id=art alt='' width=56 height=56 referrerpolicy=no-referrer hidden>"
          "<div><b id=title></b><small id=by></small><small id=from></small></div><div class=keys>%s</div></div>"
          "<div id=bar class=line hidden><small id=time></small><input id=seek type=range min=0 step=1 aria-label=播放位置><small id=total></small></div>MORE</section>" % "".join(
              "<button type=button class=plain data-do=%s aria-label=%s>%s</button>" % (d, t, icon(d)) for d, t in (("prev", "上一首"), ("toggle", "播放或暫停"), ("next", "下一首"))))
PLAYER_JS = """<script>{
const $=i=>document.getElementById(i),said=$('said'),seek=$('seek');let busy=0,moving=0;
async function send(path,data){busy++;try{const r=await fetch(path,{method:'POST',body:new URLSearchParams(data)});if(r.status==403)location.reload();return await r.json()}
catch(e){return{error:'連不上音箱，請確認手機或電腦在同一個 Wi-Fi。'}}finally{busy--}}
let last=LAST,drag=0,lost=0,offline='連不上音箱，正在重試…';const vol=$('volume');
const level=()=>{$('level').value=vol.disabled?'讀不到':vol.value;vol.style.setProperty('--v',vol.value)};
vol.oninput=()=>{drag=1;level()};vol.onchange=()=>act('/volume',{v:vol.value});
const t=x=>(x>=3600?Math.floor(x/3600)+':'+String(Math.floor(x/60)%60).padStart(2,'0'):Math.floor(x/60))+':'+String(x%60).padStart(2,'0');
function place(){seek.style.setProperty('--v',100*seek.value/seek.max);$('time').textContent=t(+seek.value);$('total').textContent=t(+seek.max);seek.setAttribute('aria-valuetext',t(+seek.value))}
function fail(text){said.textContent=text;said.hidden=false;lost=0}
function show(s){last=s;
  const n=s.now,c=$('now');c.hidden=!n;if(n){c.classList.toggle('on',n.playing);
    $('title').textContent=n.title||'未知的歌曲';$('by').textContent=[n.artist,n.album].filter(Boolean).join('，');
    const own=n.pos!==undefined;
    $('from').textContent=n.error||n.source+(n.loading?' 準備中，請稍候':n.playing?' 播放中':' 已暫停')+(n.length&&!own?'，長度 '+t(n.length):'');
    const pic=n.cover||(n.art?'/cover?'+n.art:'');if($('art').dataset.n!=pic){$('art').dataset.n=pic;$('art').hidden=!pic;if(pic)$('art').src=pic}
    $('bar').hidden=!(own&&n.length);if(own&&n.length&&!moving){seek.max=Math.max(n.length,n.pos);seek.value=n.pos;place()}
    for(const b of c.querySelectorAll('button'))b.disabled=!n.controls}
  vol.disabled=s.volume===null;if(!drag)vol.value=s.volume||0;level();
  extra(s)}
setInterval(()=>{const n=last.now;if(n&&n.playing&&!n.loading&&n.pos!==undefined&&!moving&&!document.hidden&&+seek.value<+seek.max){seek.value++;place()}},1000);
$('art').onerror=()=>$('art').hidden=true;
seek.oninput=()=>{moving=1;place()};seek.onchange=async()=>{await act('/seek',{t:seek.value});moving=0};
async function act(path,data){said.hidden=true;const r=await send(path,data);if(path=='/volume')drag=0;if(r.error)fail(r.error);show(r.error?last:r);return !r.error}
for(const b of document.querySelectorAll('.keys button'))b.onclick=()=>act('/media',{do:b.dataset.do});
setInterval(async()=>{if(document.hidden||busy)return;try{const r=await fetch('/status');if(r.status==403)location.reload();const s=await r.json();if(busy)return;
  if(lost)said.hidden=true;lost=0;show(s)}catch(e){if(!busy&&(said.hidden||lost)){fail(offline);lost=1}}},5000);
"""
HOME_JS = PLAYER_JS + """let joining=0;const wf=$('wform'),wnet=$('wnet');
function wide(on){wf.hidden=!on;$('wopen').setAttribute('aria-expanded',on);$('wopen').hidden=on}
function kind(){const k=wnet.selectedOptions[0]?.dataset.kind;$('wother').hidden=!!wnet.value;$('wname').required=!wnet.value;$('wpass').hidden=k=='open';$('wpw').required=k=='psk';if(k=='open')$('wpw').value=''}
wnet.onchange=kind;$('wno').onclick=()=>{wide(false);$('wpw').value='';$('wopen').focus()};
$('wopen').onclick=async()=>{const b=$('wopen');b.disabled=true;b.textContent='搜尋中…';let r;try{const a=await fetch('/networks');if(a.status==403)location.reload();r=await a.json()}catch(e){r={error:'連不上音箱，請再試一次。'}}
  b.disabled=false;b.textContent='更換';if(r.error){$('wnote').textContent=r.error;return}
  wnet.replaceChildren(...r.items.map(n=>{const o=new Option(n.name+({open:'（不需密碼）',unsupported:'（不支援的加密）'}[n.kind]||''),n.id);o.disabled=n.kind=='unsupported';o.dataset.kind=n.kind;return o}),new Option('其他（自行輸入）',''));
  wnet.selectedIndex=[...wnet.options].findIndex(o=>!o.disabled);kind();wide(true);wnet.focus()};
wf.onsubmit=async e=>{e.preventDefault();$('wgo').disabled=true;const r=await send('/wifi',new FormData(wf));$('wgo').disabled=false;if(r.error){$('wnote').textContent=r.error;return}
  joining=1;$('wpw').value='';wide(false);$('wopen').disabled=true;$('wnote').textContent='正在連線，最久約 1 分鐘…';offline='音箱正在換 Wi-Fi。超過 1 分鐘還沒恢復，請把這台裝置連到同一個 Wi-Fi，再開 http://lucia-mini.local'};
const mic=$('mic'),play=$('play');
function extra(s){
  for(const k in s.state){$(k).textContent=s[k];$(k).className=s.state[k]}
  if(joining&&!s.joining){joining=0;offline='連不上音箱，正在重試…';$('wopen').disabled=false;wide(!!s.joinfail);$('wnote').textContent=s.joinfail?s.joinfail+'已換回原本的 Wi-Fi。':'已連上 '+s.wifi+'。'}
  $('bt').checked=s.bton;$('pair').disabled=s.state.bluetooth!='yes'||s.pairing>0;$('pair').textContent=s.pairing?'配對中':'開始';
  mic.disabled=s.muted===null;mic.checked=s.muted===false;$('micnote').textContent=s.micnote;$('again').checked=s.again}
mic.onchange=()=>act('/mute',{on:mic.checked?0:1});
$('again').onchange=()=>act('/again',{on:$('again').checked?1:0});
$('bt').onchange=()=>act('/bluetooth',{on:$('bt').checked?1:0});
$('pair').onclick=()=>act('/pair',{x:1});
play.onclick=async()=>{play.disabled=true;play.textContent='播放中…';await act('/sample',{x:1});play.disabled=false;play.textContent='播放'};
const tests=document.querySelectorAll('[data-speed]');
for(const b of tests)b.onclick=async()=>{const o=b.previousElementSibling.lastElementChild;for(const x of tests)x.disabled=true;o.textContent='測速中，約 10 秒…';
  const r=await send('/speed',{by:b.dataset.speed});o.textContent=r.error||r.speed;for(const x of tests)x.disabled=false};
show(last);
}</script>"""
LISTEN_JS = PLAYER_JS + """const f=$('find'),out=$('found'),info=$('info'),back=$('back'),hint=info.textContent;let turn=0,shows=null;
const words={song:'歌名或歌手',show:'節目名稱'},mark=n=>{const v=document.createElementNS('http://www.w3.org/2000/svg','svg');for(const[k,x]of Object.entries({viewBox:'0 0 24 24',width:20,height:20,fill:'none',stroke:'currentColor','stroke-width':1.8,'stroke-linecap':'round','stroke-linejoin':'round','aria-hidden':'true'}))v.setAttribute(k,x);
  const p=document.createElementNS(v.namespaceURI,'path');p.setAttribute('d',n=='show'?'M9 6l6 6-6 6':'M8 5v14l11-7z');v.append(p);return v};
function row(i,click){const li=document.createElement('li'),b=document.createElement('button'),s=document.createElement('span'),d=document.createElement('small');
  if(i.cover){const p=new Image(48,48);p.alt='';p.loading='lazy';p.referrerPolicy='no-referrer';p.onerror=()=>p.remove();p.src=i.cover;b.append(p)}
  s.textContent=i.title;d.textContent=[i.artist,i.date,i.length?t(i.length):''].filter(Boolean).join('，');s.append(d);b.append(s,mark(i.kind));b.type='button';b.onclick=()=>click(b);li.append(b);return li}
async function start(b,data){b.disabled=true;info.textContent='正在準備，約需 10 秒…';const ok=await act('/play',data);b.disabled=false;info.textContent='';if(ok)scrollTo({top:0})}
async function get(path){const mine=++turn;out.replaceChildren();info.textContent='搜尋中…';back.hidden=true;let r;
  try{const a=await fetch(path);if(a.status==403)location.reload();r=await a.json()}catch(e){r={error:'連不上音箱，請確認手機或電腦在同一個 Wi-Fi。'}}
  if(mine!=turn)return null;info.textContent=r.error||(r.items.length?'':'沒有找到，換個關鍵字試試看。');return r.items||null}
function list(items){out.replaceChildren(...items.map(i=>row(i,i.kind=='show'?()=>open(i):b=>start(b,{song:i.id}))))}
async function open(i){const e=await get('/episodes?id='+i.id);if(e===null&&!info.textContent)return;back.hidden=false;if(e)out.replaceChildren(...e.map(x=>row(x,b=>start(b,{show:i.id,episode:x.id}))));back.focus()}
back.onclick=()=>{turn++;back.hidden=true;info.textContent='';list(shows)};
const clear=()=>{turn++;shows=null;out.replaceChildren();back.hidden=true;info.textContent=hint};
f.elements.kind.forEach(k=>k.onchange=()=>{f.elements.q.placeholder=words[k.value];if(f.elements.q.value.trim())f.requestSubmit();else clear()});
f.elements.q.oninput=()=>{if(!f.elements.q.value)clear()};f.elements.q.placeholder=words[f.elements.kind.value];
f.onsubmit=async e=>{e.preventDefault();const i=await get('/find?'+new URLSearchParams(new FormData(f)));if(i){shows=i;list(i)}};
let had='';function extra(s){const n=s.now&&s.now.next||[],k=JSON.stringify(n);$('later').hidden=!n.length;if(k==had)return;had=k;
  $('queue').replaceChildren(...n.map(i=>row(i,b=>start(b,{at:i.at}))))}
show(last);
}</script>"""
AI_JS = """<script>{
const f=document.getElementById('ai');
function show(){for(const x of['gemini','openai'])document.getElementById(x).hidden=f.elements.mode.value!=x}
f.addEventListener('change',show);
f.addEventListener('submit',()=>{const b=document.getElementById('go');b.disabled=true;b.textContent='測試中，最久約 90 秒…'});
addEventListener('pageshow',e=>{if(e.persisted)location.reload()});
show();
}</script>"""
# The page as an app on the home screen. No service worker: browsers allow it with HTTPS only.
APP = {"name": "Lucia mini X", "short_name": "Lucia", "lang": "zh-Hant", "id": "/listen", "start_url": "/listen", "scope": "/", "display": "standalone",
       "background_color": "#f4f6f9", "theme_color": "#1d4ed8", "icons": [{"src": "/app.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
LABELS = {"hear": "聽", "think": "想", "say": "說"}


def esc(text):
    return html.escape(text, quote=True)


def login_page(msg=""):
    return page("<h1>Lucia mini X 設定後台</h1>%s<form method=post action=/login><label for=p>密碼</label>"
                "<input id=p name=pw type=password autocomplete=current-password required autofocus><button>登入</button></form>"
                "<p class=soft>%s</p>" % (msg, "忘記密碼時，可以按住音箱的語音鍵和靜音鍵 10 秒，恢復原廠設定。" if os.path.exists(HASH_FILE)
                                          else "第一次使用請輸入 %s，登入後請換成自己的密碼。" % FIRST_PASSWORD), title="設定後台",
                refresh=HEAD.split("<style>")[0])


def shell(view, body, msg=""):
    if not os.path.exists(HASH_FILE):
        msg += "<p class=tip>你還在使用初始密碼，同一個 Wi-Fi 的人都能進來修改設定。%s</p>" % (
            "請換成自己的密碼。" if view == "/password" else "<a href=/password>變更密碼</a>")
    links = "".join("<a href=%s%s>%s%s</a>" % (p, " aria-current=page" if p == view else "", icon(p), t) for p, t in VIEWS.items())
    return page("<div class=shell><header class=side><p class=brand>Lucia mini X</p><nav aria-label=設定>%s</nav><div class=tools><div>"
                "<label for=theme>外觀</label><select id=theme><option value=''>跟隨系統<option value=light>淺色<option value=dark>深色</select></div>"
                "<form method=post action=/logout><button class=plain>登出</button></form></div></header><main><h1>%s</h1>%s%s</main></div>%s"
                % (links, VIEWS[view], msg, body, THEME), title=VIEWS[view], head=HEAD)


def hardware(s):
    def used(pair, unit, name, digits):
        return pair and "%d%% (%.*f / %.*f %s)" % (round(100 * pair[0] / pair[1]), digits, pair[0] / unit, digits, pair[1] / unit, name)
    day, hour, minute = (s["up"] or 0) // 86400, (s["up"] or 0) // 3600 % 24, (s["up"] or 0) // 60 % 60
    return {"cpu": None if s["cpu"] is None else "%d%%" % s["cpu"], "temp": None if s["temp"] is None else "%d°C" % s["temp"],
            "mem": used(s["mem"], 1 << 20, "MB", 0), "disk": used(s["disk"], 1 << 30, "GB", 1),
            "up": None if s["up"] is None else "%d 天 %d 小時" % (day, hour) if day else "%d 小時 %d 分" % (hour, minute) if hour else "%d 分" % minute}


def live(s):
    """status() as the words on the page, and yes, no or off for each row; also what the page's script receives."""
    bt = ("已關閉", "off") if not bluetooth.enabled() else ("啟動中，約需 15 秒", "no") if not s["bluetooth"] else ("配對中，請在手機上選「%s」" % get_name(), "yes") if bluetooth.pairing() else (
        ("已連線" + ("，" + bluetooth.phone()).rstrip("，"), "yes") if bluetooth.state["addr"] else ("可以連線", "yes"))
    air, muted, hard = s["airplay"], s["muted"], hardware(s)
    return {**{k: v or "讀不到" for k, v in hard.items()},
            "wifi": s["wifi"] + ("，訊號" + s["signal"] if s["signal"] else "") if s["wifi"] else "讀不到", "ip": s["ip"] or "讀不到",
            "airplay": "讀不到" if air is None else "沒有回應，稍等幾秒會自動重啟" if not air else "播放中" if s["playing"] and media.state["active"] else "可以連線",
            "bluetooth": bt[0], "bton": bluetooth.enabled(), "pairing": bluetooth.pairing(), "joining": wifi_setup.state["busy"], "joinfail": wifi_setup.state["msg"],
            "assistant": s["assistant"], "volume": s["volume"], "muted": muted, "again": ai.load()["again"], "now": media.now(),
            "micnote": "讀不到麥克風的狀態" if muted is None else "已靜音，按語音鍵也不會錄音" if muted else "開啟中，按語音鍵才會錄音",
            "state": {**{k: "num" if v else "no" for k, v in hard.items()}, "wifi": "yes" if s["wifi"] else "no", "ip": "yes" if s["ip"] else "no", "airplay": "yes" if air else "no", "bluetooth": bt[1],
                      "assistant": {"可以使用": "yes", "麥克風已靜音": "off"}.get(s["assistant"], "no")}}


def speaker_page(msg=""):
    s = live(status())
    rows = lambda *names: "".join("<div class=row><dt>%s</dt><dd id=%s class=%s>%s</dd></div>" % (t, k, s["state"][k], esc(s[k])) for k, t in names)
    missing, vol, muted = ai.missing(ai.load()), s["volume"], s["muted"]
    return shell("/", (
        "<p class=tip>還沒設定 AI，語音助理不能回答。<a href=/ai>前往設定</a></p>" if missing else "") + (
        "%s<div class=group><div class=vol><label for=volume>音量</label><output id=level for=volume>%s</output>"
        "<input id=volume type=range min=0 max=100 step=10 value=%s style=--v:%s%s></div>"
        "<div class=row><div><label for=mic>麥克風</label><small id=micnote>%s</small></div><input id=mic type=checkbox role=switch class=switch%s></div>"
        "<div class=row><div><label for=again>連續對話</label><small>回答完會亮藍燈，再聽 6 秒，不用按鍵。旁人的聲音也可能被錄到</small></div><input id=again type=checkbox role=switch class=switch%s></div>"
        "<div class=row><div><b>試聽聲音</b><small>用目前設定的聲音唸一句話</small></div><button id=play class=plain%s>播放</button></div></div>"
        "<div class=group><div class=row><div><label for=bt>藍牙</label><small>關閉後手機連不上，配對會保留</small></div><input id=bt type=checkbox role=switch class=switch%s></div>"
        "<div class=row><div><b>配對新手機</b><small>第一次才需要，開放 3 分鐘</small></div><button id=pair class=plain%s>開始</button></div></div>"
        "<div class=group><div class=row><div><b>更換 Wi-Fi</b><small id=wnote role=status>只支援 2.4 GHz，連不上會自動換回來</small></div><button id=wopen type=button class=plain aria-expanded=false aria-controls=wform>更換</button></div>"
        "<form id=wform class=fields hidden><label for=wnet>選擇 Wi-Fi</label><select id=wnet name=ssid></select>"
        "<div id=wother hidden><label for=wname>Wi-Fi 名稱</label><input id=wname name=other maxlength=32 autocapitalize=none autocorrect=off autocomplete=off></div>"
        "<div id=wpass><label for=wpw>Wi-Fi 密碼</label><input id=wpw name=pw type=password maxlength=63 autocomplete=off></div>"
        "<div class=actions><button id=wgo>連線</button><button id=wno type=button class=plain>取消</button></div></form></div>"
        "<h2>目前狀態</h2><dl class=group>%s</dl>"
        "<h2>測速</h2><p class=soft>測音箱自己的網路，每次約 10 秒，最多用掉約 50 MB。播放中會測得偏低。</p><div class=group>%s</div>"
        "<h2>硬體</h2><dl class=group>%s</dl><div class=browser><h2>裝成 App</h2><p class=soft>iPhone：用 Safari 開這一頁，按「分享」再選「加入主畫面」。"
        "Mac：Safari 選單「檔案」的「加入 Dock」。Android：Chrome 選單的「加到主畫面」，會用瀏覽器開啟。</p></div>") % (
            PLAYER.replace("MORE", ""), "讀不到" if vol is None else vol, vol or 0, vol or 0, " disabled" if vol is None else "", s["micnote"],
            " disabled" if muted is None else "" if muted else " checked", " checked" if s["again"] else "", " disabled" if missing else "",
            " checked" if s["bton"] else "", "" if bluetooth.run["ready"] else " disabled",
            rows(("wifi", "Wi-Fi"), ("ip", "IP 位址"), ("airplay", "AirPlay"), ("bluetooth", "藍牙"), ("assistant", "語音助理")),
            "".join("<div class=row><div><b>%s</b><small role=status>%s</small></div><button class=plain data-speed=%s aria-label='用 %s 測速'>測速</button></div>" % (t, d, k, t) for k, (t, d) in SPEED.items()),
            rows(("cpu", "CPU 使用量"), ("temp", "CPU 溫度"), ("mem", "記憶體"), ("disk", "儲存空間"), ("up", "已開機")))
        + HOME_JS.replace("LAST", json.dumps(s).replace("<", "\\u003c")), msg)


def listen_page(msg=""):
    return shell("/listen", PLAYER.replace("MORE", "<div class=line><label for=volume>音量</label><input id=volume type=range min=0 max=100 step=10><output id=level for=volume></output></div>") + (
        "<form id=find class=find role=search><div class=kinds role=radiogroup aria-label=種類><label><input type=radio name=kind value=song checked>音樂</label>"
        "<label><input type=radio name=kind value=show>Podcast</label></div><input name=q type=search maxlength=100 required aria-label=關鍵字 placeholder='歌名或歌手' "
        "enterkeyhint=search><button>搜尋</button></form><button id=back type=button class=plain hidden>回到節目清單</button><p id=info class=soft role=status>點一下搜尋結果，就會在音箱播放。也可以按語音鍵說「播放」加上歌名或節目名稱。</p>"
        "<ul id=found class='group list'></ul><section id=later hidden><h2>接下來</h2><ul id=queue class='group list'></ul></section>")
        + LISTEN_JS.replace("LAST", json.dumps(live(status())).replace("<", "\\u003c")), msg)


def search(path, q):
    """For the page: what was found, without the addresses of feeds and sound."""
    if path == "/episodes":
        if not re.fullmatch(r"\d{1,15}", q.get("id", "")):
            raise ValueError("id")
        got = online.episodes(q["id"])[:200]
    else:
        words = q.get("q", "").strip()[:100]
        got = [] if not words else online.shows(words) if q.get("kind") == "show" else online.songs(words)
    return [{**{k: i.get(k) for k in ("kind", "id", "title", "artist", "cover", "length")},
             "date": time.strftime("%Y-%m-%d", time.localtime(i["day"])) if i.get("day") else ""} for i in got]


def play(q):
    if "at" in q:
        online.select(int(q["at"]))
    elif "song" in q:
        online.play_song(q["song"])
    else:
        online.play_episode(q["show"], q["episode"])


SPEED = {"fast": ("Fast.com", "Netflix 的測速"), "cloudflare": ("Cloudflare", "下載和上傳"), "hinet": ("HiNet", "中華電信的測速主機")}
SPEED_S = 6                                                       # at most, for each direction


def web(url, data=None):
    return urllib.request.urlopen(urllib.request.Request(url, data, {"User-Agent": "Mozilla/5.0"}), timeout=8)


def fast_address():
    """As the page of fast.com does it."""
    js = re.search(r"/app-\w+\.js", web("https://fast.com/").read(1 << 20).decode())[0]
    token = re.search(r'token:"(\w+)"', web("https://fast.com" + js).read(4 << 20).decode())[1]
    url = json.load(web("https://api.fast.com/netflix/speedtest/v2?https=true&urlCount=1&token=" + token))["targets"][0]["url"]
    if not re.match(r"https://[\w.-]+\.nflxvideo\.net/", url):
        raise ValueError("address")
    return url


def mbps(size, begin):
    return size * 8 / 1e6 / max(time.monotonic() - begin, .001)


def speed(by):
    """What the speaker itself gets from the internet, in words."""
    url = fast_address() if by == "fast" else {"cloudflare": "https://speed.cloudflare.com/__down?bytes=50000000", "hinet": "http://http.speed.hinet.net/test_100m.zip"}[by]
    size, up = 0, None
    with web(url) as r:
        begin = time.monotonic()
        while time.monotonic() - begin < SPEED_S:
            data = r.read1(1 << 16)
            if not data:
                break
            size += len(data)
        down = mbps(size, begin)
    if not size:
        raise RuntimeError("no data")
    if by == "cloudflare":
        size = int(min(4e6, max(1e5, down * 1e6 / 8 * 2)))        # some two seconds, if it is as fast as the other way
        begin = time.monotonic()
        web("https://speed.cloudflare.com/__up", bytes(size)).close()
        up = mbps(size, begin)
    log("admin: speed:", by, "%.1f" % down, "" if up is None else "%.1f" % up)
    return "下載 %.1f Mbps%s。%s" % (down, "" if up is None else "，上傳 %.1f Mbps" % up,
                                   "播放很夠用" if down >= 5 else "可以播放，但開始前要等比較久" if down >= .5 else "太慢，播放可能會中斷")


def key_input(name, label, key):
    # enough to tell two keys apart: "AIzaSy" and "sk-proj-" are the same for everybody
    hint = "" if not key else "已填 %s…，留空沿用" % esc(key[:10]) if len(key) >= 30 else "已填，留空沿用"
    return ("<label for=%s>%s</label><input id=%s name=%s type=password maxlength=300 autocomplete=off placeholder='%s'>"
            % (name, label, name, name, hint))


def ai_page(msg="", draft=None):
    saved = ai.load()
    cfg = draft or saved
    modes = "".join("<label class=pick><input type=radio name=mode value=%s%s><span>%s<small>%s</small></span></label>" % (
        k, " checked" if cfg["mode"] == k else "", t, d) for k, t, d in (
            ("gemini", "Gemini", "一組金鑰就好，能查天氣和新聞"), ("openai", "OpenAI", "一組金鑰就好，不能查即時資訊")))
    link = "<small>到 <a href=%s target=_blank rel=noreferrer>%s</a> 申請</small>"
    keys = saved["gemini_key"] or saved["openai_key"]
    return shell("/ai", (
        "<form method=post action=/ai id=ai><fieldset><legend>使用的服務</legend><div class=group>%s</div></fieldset>"
        "<fieldset id=keys><legend>金鑰</legend><div class='group fields'><div id=gemini>%s%s</div><div id=openai>%s%s</div></div></fieldset>"
        "<p class=soft>儲存前會實際試一次聽、想、說。錄音和文字會傳到你選的服務，費用由金鑰的帳號負擔。</p>"
        "<div class=actions><button id=go>測試並儲存</button></div></form>") % (
            modes, key_input("gemini_key", "Gemini 金鑰", cfg["gemini_key"]), link % ("https://aistudio.google.com/apikey", "Google AI Studio"),
            key_input("openai_key", "OpenAI 金鑰", cfg["openai_key"]), link % ("https://platform.openai.com/api-keys", "OpenAI"))
        + ("<h2 class=after>移除金鑰</h2><p class=soft>音箱會忘記所有金鑰，語音助理在重新設定前不能回答。</p><form method=post action=/forget "
           "onsubmit=\"return confirm('要移除所有金鑰嗎？移除後要重新貼上才能使用。')\"><button class='plain danger'>移除所有金鑰</button></form>" if keys else "") + AI_JS, msg)


def networks():
    wifi_setup.scan()
    return [{"id": s.hex(), "name": s.decode("utf-8", "replace"), "kind": k} for s, _, k in wifi_setup.state["nets"]]


def change_wifi(ssid, pw):
    """Tries the network like the hotspot does: the saved one is only replaced when the new one works. ValueError says why not."""
    wifi_setup.make_conf(ssid, pw)
    if not pw and any(s == ssid and k == "psk" for s, _, k in wifi_setup.state["nets"]):
        raise ValueError("請輸入 Wi-Fi 密碼。")
    guard = open("/tmp/wifi_setup.lock", "w")                     # the hotspot takes the same one
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        guard.close()
        raise ValueError("正在設定 Wi-Fi。如果開著設定熱點，請先短按語音鍵離開。")
    wifi_setup.state.update(busy=True, ok=False, msg="")

    def work():
        with guard:
            time.sleep(1.5)                                       # the answer to the page goes first
            online.pause()
            wifi_setup.try_network(ssid, pw)
            if wifi_setup.state["ok"]:
                wifi_setup.say("ok")
    threading.Thread(target=work, daemon=True).start()


def get_name():
    try:
        with open(NAME_FILE) as f:
            return f.read().strip() or DEFAULT_NAME
    except OSError:
        return DEFAULT_NAME


def set_name(name):
    if name == get_name():
        return
    ai.write(NAME_FILE, name)
    speaker.subprocess.run(["killall", "shairport-sync"], stderr=speaker.subprocess.DEVNULL)      # boot.sh starts it again
    bluetooth.rename()
    log("admin: name changed")


def personal_page(msg=""):
    cfg = ai.load()
    return shell("/personal", "<form method=post action=/personal><div class='group fields'><div><label for=name>音箱名稱</label><input id=name name=name maxlength=50 required value='%s' "
                 "aria-describedby=namenote><small id=namenote>手機選擇 AirPlay 或藍牙時看到的名稱。改名會中斷 AirPlay 幾秒</small></div><div><label for=place>所在地點</label><input id=place name=place maxlength=40 required value='%s' "
                 "aria-describedby=placenote><small id=placenote>沒說地點時，用這裡查天氣</small></div><div><label for=persona>助理的個性（可不填）</label>"
                 "<textarea id=persona name=persona rows=4 maxlength=300 placeholder='例如：說話幽默一點，叫我老闆'>%s</textarea></div></div>"
                 "<div class=actions><button>儲存</button></div></form>" % (esc(get_name()), esc(cfg["place"]), html.escape(cfg["persona"])), msg)


def password_page(msg=""):
    return shell("/password", "<form method=post action=/password><div class='group fields'><div><label for=o>目前的密碼</label><input id=o name=old type=password autocomplete=current-password required></div>"
                 "<div><label for=n>新密碼（至少 8 個字）</label><input id=n name=new type=password minlength=8 maxlength=100 autocomplete=new-password required></div></div>"
                 "<div class=actions><button>變更密碼</button></div></form><p class=soft>忘記密碼時，可以按住音箱的語音鍵和靜音鍵 10 秒，恢復原廠設定。</p>", msg)


PAGES = {"/": speaker_page, "/listen": listen_page, "/ai": ai_page, "/personal": personal_page, "/password": password_page}


def note(text, bad=False):
    return "<p class=%s role=alert>%s</p>" % ("err" if bad else "ok", html.escape(text))


def results(got):
    ok = all(good for good, _ in got.values())
    return "<div class=%s role=alert>%s<ul>%s</ul></div>" % (
        "ok" if ok else "err", "三步都可以用，已儲存。按語音鍵就能開始對話。" if ok else "沒有儲存，原本的設定不變。修正後再試一次，金鑰不用重填。",
        "".join("<li class=%s>%s<span>%s：%s</span></li>" % (w, icon(w), LABELS[k], html.escape(got[k][1]))
                for k in ai.STEPS for w in ["yes" if got[k][0] else "no"]))


def play_sample():
    """'' or why nothing was played."""
    cfg = ai.load()
    if ai.missing(cfg):
        return "還沒設定 AI，請先到「AI 服務」設定。"
    if not testing.acquire(blocking=False):
        return "正在測試或播放，請稍後再試。"
    try:
        s = speaker.Session()
        s.cfg = cfg
        try:
            s.hush()
            s.speak("你好，我是 Lucia，這是我現在的聲音。", time.time())
        finally:
            s.done()
        return ""
    except Exception as e:
        log("admin: sample:", type(e).__name__, e)
        return "沒有播放成功：" + ai.explain(e)
    finally:
        testing.release()


class Handler(Base):
    def token(self):
        try:
            t = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))["s"].value
        except (KeyError, http.cookies.CookieError):
            return None
        return t if sessions.get(t, 0) > time.time() else None

    def go(self, cookie=None):
        self.reply(b"", 303, Location="/", **({"Set-Cookie": cookie} if cookie else {}))

    def json(self, data):
        self.reply(json.dumps(data).encode(), **{"Content-Type": "application/json"})

    def do_GET(self):
        if self.path in ("/login", "/logout", "/forget"):         # reload after such a form
            return self.go()
        if self.path.startswith("/cover") and self.token():
            art = media.state["art"]
            kind = "image/png" if art[:4] == b"\x89PNG" else "image/jpeg"
            return self.reply(art, 200 if art else 404, **{"Content-Type": kind, "X-Content-Type-Options": "nosniff"})
        path, _, query = self.path.partition("?")
        if path == "/app.webmanifest":                            # browsers fetch these two without the cookie
            return self.reply(json.dumps(APP).encode(), **{"Content-Type": "application/manifest+json"})
        if path == "/app.png":
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.png"), "rb") as f:
                return self.reply(f.read(), **{"Content-Type": "image/png", "Cache-Control": "max-age=86400"})
        if path in ("/find", "/episodes", "/networks"):
            if not self.token():
                return self.reply(b"", 403)
            try:
                return self.json({"items": networks() if path == "/networks" else search(path, dict(urllib.parse.parse_qsl(query)))})
            except Exception as e:
                log("admin: search:", type(e).__name__, e)
                return self.json({"error": "搜尋沒有成功，請稍後再試，或換個關鍵字。"})
        if self.path not in PAGES and self.path != "/status":
            return self.reply(b"", 404)
        if not self.token():
            return self.reply(login_page(), 403 if self.path == "/status" else 200)
        if self.path == "/status":
            return self.json(live(status()))
        self.reply(PAGES[self.path]())

    def do_POST(self):
        n = self.headers.get("Content-Length", "")
        if not n.isdigit() or int(n) > 16000:
            return self.reply(b"", 400)
        q = dict(urllib.parse.parse_qsl(self.rfile.read(int(n)).decode("utf-8", "replace")))
        token = self.token()
        if self.path == "/login":
            if not self.check(q.get("pw", "")):
                return self.reply(login_page(note("密碼不對，請再試一次。", True)), 403)
            now = time.time()
            for old in [t for t, end in list(sessions.items()) if end < now]:
                sessions.pop(old, None)
                drafts.pop(old, None)
            token = secrets.token_urlsafe(32)
            sessions[token] = now + SESSION_S
            return self.go("s=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d" % (token, SESSION_S))
        if not token:                                             # SameSite=Strict also stops other sites' forms here
            return self.reply(login_page(note("請先登入。", True)), 403)
        if self.path == "/ai":
            old = drafts.get(token) or ai.load()
            try:
                cfg = from_form(q, old)
            except ValueError as e:
                return self.reply(ai_page(note(str(e), True), old))
            if not testing.acquire(blocking=False):
                return self.reply(ai_page(note("另一個測試還沒結束，請稍後再試。", True), cfg))
            try:
                got = ai.check(cfg)
            finally:
                testing.release()
            if all(good for good, _ in got.values()):
                now = ai.load()                                   # place and persona may have changed meanwhile
                ai.save({**cfg, "place": now["place"], "persona": now["persona"], "again": now["again"]})
                drafts.pop(token, None)
                log("admin: AI settings saved:", *(ai.step(cfg, k)["by"] for k in ai.STEPS))
                return self.reply(ai_page(results(got)))
            if token in sessions:
                drafts[token] = cfg
            return self.reply(ai_page(results(got), cfg))
        if self.path in ("/volume", "/mute", "/sample", "/media", "/pair", "/bluetooth", "/play", "/seek", "/speed", "/wifi", "/again"):
            try:
                if self.path == "/volume":
                    if not re.fullmatch(r"\d{1,3}", q.get("v", "")):
                        return self.reply(b"", 400)
                    speaker.set_volume(int(q["v"]))
                elif self.path == "/mute":
                    speaker.set_mute(q.get("on") != "0")
                elif self.path == "/again":
                    if q.get("on") not in ("0", "1"):
                        return self.reply(b"", 400)
                    ai.save({**ai.load(), "again": q["on"] == "1"})
                elif self.path == "/wifi":
                    try:
                        change_wifi(bytes.fromhex(q.get("ssid", "")) or q.get("other", "").encode(), q.get("pw", "").encode())
                    except ValueError as e:
                        return self.json({"error": str(e) if "Wi-Fi" in str(e) else "請重新選擇 Wi-Fi。"})
                elif self.path == "/speed":
                    if q.get("by") not in SPEED:
                        return self.reply(b"", 400)
                    if not testing.acquire(blocking=False):
                        return self.json({"error": "正在測試或播放，請稍後再試。"})
                    try:
                        return self.json({"speed": speed(q["by"])})
                    except Exception as e:
                        log("admin: speed:", type(e).__name__, e)
                        return self.json({"error": "沒有測成功，請換另一個試試看。"})
                    finally:
                        testing.release()
                elif self.path == "/bluetooth":
                    if q.get("on") not in ("0", "1"):
                        return self.reply(b"", 400)
                    bluetooth.switch(q["on"] == "1")
                elif self.path == "/pair":
                    bluetooth.pair()
                elif self.path == "/seek":
                    if not re.fullmatch(r"\d{1,6}", q.get("t", "")):
                        return self.reply(b"", 400)
                    online.seek(int(q["t"]))
                elif self.path == "/play":
                    try:
                        play(q)
                    except Exception as e:
                        log("admin: play:", type(e).__name__, e)
                        return self.json({"error": "沒有播放成功，請稍後再試，或換一個。"})
                elif self.path == "/media":
                    if q.get("do") not in media.COMMANDS:
                        return self.reply(b"", 400)
                    try:
                        media.command(q["do"])
                    except Exception as e:
                        log("admin: media:", type(e).__name__, e)
                        return self.json({"error": "播放音樂的手機或電腦沒有接受，請直接在那邊操作。"})
                    time.sleep(.7)                                # until the news is back
                else:
                    err = play_sample()
                    if err:
                        return self.json({"error": err})
            except Exception as e:
                log("admin:", self.path, type(e).__name__, e)
                return self.json({"error": "音箱沒有照做，請再試一次。"})
            return self.json(live(status()))
        if self.path == "/personal":
            name, place, persona = (" ".join(q.get(k, "").split()) for k in ("name", "place", "persona"))
            if not name.isprintable() or not 1 <= len(name.encode()) <= 50:           # AirPlay: 63 bytes, 13 are taken
                return self.reply(personal_page(note("名稱太長或有不能用的字，中文最多 16 個字。", True)))
            if not 1 <= len(place) <= 40 or len(persona) > 300:
                return self.reply(personal_page(note("地點請填 1 到 40 個字，個性最多 300 個字。", True)))
            ai.save({**ai.load(), "place": place, "persona": persona})
            set_name(name)
            return self.reply(personal_page(note("已儲存，下次對話就會套用。")))
        if self.path == "/forget":
            cfg = ai.load()
            for part in (cfg[k] for k in ai.STEPS):
                part["key"] = ""
            ai.save({**cfg, "gemini_key": "", "openai_key": ""})
            drafts.clear()
            log("admin: keys removed")
            return self.reply(ai_page(note("所有金鑰都已移除。")))
        if self.path == "/password":
            new = q.get("new", "")
            if not 8 <= len(new) <= 100:
                return self.reply(password_page(note("新密碼應為 8 到 100 個字。", True)))
            if new == FIRST_PASSWORD:
                return self.reply(password_page(note("這是初始密碼，請換一個。", True)))
            if not self.check(q.get("old", "")):
                return self.reply(password_page(note("目前的密碼不對，沒有變更。", True)))
            set_password(new)
            sessions.clear()
            drafts.clear()
            sessions[token] = time.time() + SESSION_S
            log("admin: password changed")
            return self.reply(password_page(note("密碼已變更，其他裝置需要重新登入。")))
        if self.path == "/logout":
            sessions.pop(token, None)
            drafts.pop(token, None)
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
    global HASH_FILE, NAME_FILE, log, status
    did = []
    status = lambda: {"wifi": "家<b>", "signal": "強", "ip": "10.0.0.9", "airplay": True, "playing": False, "volume": 50, "muted": False, "assistant": "可以使用", "bluetooth": True,
                      "cpu": 0, "temp": 52, "mem": (77 << 20, 487 << 20), "disk": (1 << 30, 4 << 30), "up": 90061}
    speaker.set_volume, speaker.set_mute = lambda v: did.append(v), lambda on: did.append(on)
    log = lambda *a: None
    bluetooth.pair, bluetooth.rename = lambda: did.append("pair"), lambda: None
    ai.check = lambda cfg: {k: (k != "think" or "broken" not in cfg["openai_key"], "<b>") for k in ai.STEPS}
    with tempfile.TemporaryDirectory() as d:
        ai.CONF, ai.OLD_KEY_FILE = d + "/ai.json", d + "/ai.env"
        NAME_FILE, bluetooth.OFF_FILE = d + "/name", d + "/bluetooth_off"
        speaker.subprocess = type("Fake", (), {"DEVNULL": 0, "run": lambda *a, **k: did.append("restart")})
        HASH_FILE = d + "/admin_password"
        server = start(("127.0.0.1", 0))
        jar = {}

        def ask(path, cookie=True, **form):
            r = b"" if not form else urllib.parse.urlencode(form).encode()
            s = socket.create_connection(server.server_address)
            s.sendall(("%s %s HTTP/1.0\r\nCookie: s=%s\r\nContent-Length: %d\r\n\r\n" % (
                "POST" if form else "GET", path, jar.get("s", "") if cookie else "", len(r))).encode() + r)
            out = b"".join(iter(lambda: s.recv(65536), b"")).decode("utf-8", "replace")
            m = re.search(r"Set-Cookie: s=([^;]+);", out)
            if m:
                jar["s"] = m[1]
            return int(out.split()[1]), out
        form = {"mode": "openai", "openai_key": "sEcret-1"}
        assert not any("class=shell" in ask(p)[1] for p in PAGES) and ask("/status")[0] == 403
        for path in ("/ai", "/personal", "/forget", "/volume", "/mute", "/sample", "/media", "/pair", "/bluetooth", "/play", "/seek", "/speed", "/wifi", "/again"):           # not logged in
            assert ask(path, **form)[0] == 403 and not os.path.exists(ai.CONF)
        assert ask("/login", pw="wrong")[0] == 403 and "s" not in jar
        assert ask("/login", pw=FIRST_PASSWORD)[0] == 303 and all("初始密碼" in ask(p)[1] for p in PAGES) and "還沒設定 AI" in ask("/")[1]
        assert "請填入 Gemini 金鑰" in ask("/ai", mode="gemini")[1]
        out = ask("/ai", mode="openai", openai_key="sEcret-broken")[1]
        assert "<li class=no>" in out and "<li class=yes>" in out and "&lt;b&gt;" in out and "<b></span>" not in out and not os.path.exists(ai.CONF)
        assert "沒有儲存" in ask("/ai", mode="openai", openai_key="")[1]                     # the key comes from the draft
        out = ask("/ai", **form)[1]
        assert "已儲存" in out and "sEcret" not in out and ai.load()["openai_key"] == "sEcret-1"
        assert "請選擇 AI 服務" in ask("/ai", mode="custom")[1]
        ask("/ai", mode="openai", openai_key="sk-proj-'B" + "sEcret" * 5)
        assert "已填 sk-proj-&#x27;B…" in ask("/ai")[1] and "sEcret" not in ask("/ai")[1]
        assert not any("sEcret" in ask(p)[1] for p in PAGES)
        assert "家&lt;b&gt;，訊號強" in ask("/")[1] and "可以連線" in json.loads(ask("/status")[1].split("\r\n\r\n")[1])["airplay"]
        none = live({**dict.fromkeys(status()), "assistant": "可以使用"})
        assert none["airplay"] == "讀不到" and "讀不到" in none["micnote"] and none["state"]["wifi"] == "no"
        media.state.update(active=True, title="</script><b>", art=b"\xff\xd8x", art_id=3)
        media.command = lambda do: did.append(do)
        assert "</script><b>" not in ask("/")[1] and json.loads(ask("/status")[1].split("\r\n\r\n")[1])["now"]["art"] == 3
        assert "image/jpeg" in ask("/cover?3")[1] and ask("/cover?3", cookie=False)[0] == 404 and ask("/media", do="../x")[0] == 400
        ask("/media", do="next")
        assert did.pop() == "next"
        media.state.update(active=False)
        assert cpu_percent((100, 50), (200, 125)) == 25 and cpu_percent((100, 50), (90, 40)) is None
        assert none["mem"] == "讀不到" and hardware(status()) == {"cpu": "0%", "temp": "52°C", "mem": "16% (77 / 487 MB)",
                                                              "disk": "25% (1.0 / 4.0 GB)", "up": "1 天 1 小時"}, hardware(status())
        online.songs = lambda w: [{"kind": "song", "id": "a", "title": w, "artist": "", "length": 1, "cover": "", "url": "secret"}]
        online.select, online.play_song, online.seek = did.append, did.append, did.append
        assert ask("/find?kind=song&q=x", cookie=False)[0] == 403 and "secret" not in ask("/find?kind=song&q=x")[1]
        assert json.loads(ask("/find?" + urllib.parse.urlencode({"q": "晴天"}))[1].split("\r\n\r\n")[1])["items"][0]["title"] == "晴天"
        assert "error" in ask("/episodes?id=../x")[1] and "error" in ask("/play", at="x")[1] and ask("/seek", t="-1")[0] == 400
        ask("/play", at="3"), ask("/play", song="abc"), ask("/seek", t="90")
        assert did[-3:] == [3, "abc", 90]
        del did[-3:]
        body = lambda out: json.loads(out[1].split("\r\n\r\n")[1])
        assert ai.load()["again"] is False and body(ask("/again", on="1"))["again"] is True and ai.load()["again"] and ask("/again", on="x")[0] == 400
        ask("/ai", mode="openai", openai_key="")
        assert ai.load()["again"]                                                            # other settings leave it on
        ask("/again", on="0")
        ask("/pair", x="1")
        assert did.pop() == "pair"
        import io
        global web
        tried = []
        wifi_setup.scan = lambda: wifi_setup.state.update(nets=[("家".encode(), -40, "psk"), (b"w3", -50, "unsupported")])
        wifi_setup.try_network = lambda *a: (tried.append(a), wifi_setup.state.update(busy=False, msg="連不上，密碼可能不對。"))
        assert ask("/networks", cookie=False)[0] == 403 and body(ask("/networks"))["items"][0] == {"id": "家".encode().hex(), "name": "家", "kind": "psk"}
        assert "請輸入" in body(ask("/wifi", ssid="家".encode().hex()))["error"] and "8 到 63" in body(ask("/wifi", other="x", pw="short"))["error"] and "error" in body(ask("/wifi", ssid="zz"))
        assert body(ask("/wifi", ssid="家".encode().hex(), pw="password1"))["joining"] and "正在設定" in body(ask("/wifi", other="x", pw="password1"))["error"]
        time.sleep(2)
        assert tried == [("家".encode(), b"password1")] and "密碼可能" in body(ask("/status"))["joinfail"] and not body(ask("/status"))["joining"]
        web = lambda url, data=None: io.BytesIO(b"" if data else bytes(1 << 20))
        assert "上傳" in ask("/speed", by="cloudflare")[1].encode().decode("unicode_escape", "ignore") and ask("/speed", by="x")[0] == 400
        assert "error" in ask("/speed", by="fast")[1] and not testing.locked()               # their page has changed
        assert json.loads(ask("/bluetooth", on="0")[1].split("\r\n\r\n")[1])["bluetooth"] == "已關閉" and not bluetooth.enabled() and ask("/bluetooth", on="x")[0] == 400
        ask("/bluetooth", on="1")
        assert bluetooth.enabled() and "/listen" in ask("/app.webmanifest", cookie=False)[1] and "image/png" in ask("/app.png", cookie=False)[1]
        ask("/volume", v="70"), ask("/mute", on="1"), ask("/mute", on="0")
        assert ask("/volume", v="-5")[0] == 400 and did == [70, True, False], did
        ask("/personal", name=" 客廳's  <b> ", place=" 高雄市 ", persona="幽默</textarea>")
        assert get_name() == "客廳's <b>" and did[-1] == "restart" and "客廳&#x27;s &lt;b&gt;" in ask("/personal")[1]
        assert "名稱太長" in ask("/personal", name="長" * 17, place="台北")[1] and "名稱太長" in ask("/personal", place="台北")[1]
        ask("/personal", name="客廳's <b>", place="高雄市", persona="幽默</textarea>")
        assert did.count("restart") == 1                                                    # same name: AirPlay goes on
        assert ai.load()["place"] == "高雄市" and "幽默</textarea>" not in ask("/personal")[1] and "高雄市" in ai.system(ai.load(), True)
        ask("/password", old="wrong", new="new password")
        assert right(FIRST_PASSWORD)
        assert "請換一個" in ask("/password", old=FIRST_PASSWORD, new=FIRST_PASSWORD)[1] and not os.path.exists(HASH_FILE)
        ask("/password", old=FIRST_PASSWORD, new="new password")
        assert "初始密碼" not in ask("/")[1] and FIRST_PASSWORD not in ask("/", cookie=False)[1]
        assert right("new password") and not right(FIRST_PASSWORD) and "new password" not in open(HASH_FILE).read()
        assert "id=ai" in ask("/ai")[1] and "id=ai" not in ask("/ai", cookie=False)[1]
        ask("/forget", x="1")
        assert "sEcret" not in open(ai.CONF).read()
        old = jar["s"]
        ask("/logout", x="1")
        jar["s"] = old
        assert "id=ai" not in ask("/ai")[1]
        server.shutdown()
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else sys.exit(__doc__)
