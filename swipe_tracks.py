#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SwipeTracks — отбор треков из плейлиста Яндекса в стиле Tinder.

Один файл, без внешних зависимостей: Python 3.9+ и браузер.

Запуск:  python swipe_tracks.py
Открывается браузер на 127.0.0.1:5055 — вставляешь ссылку на плейлист,
свайпаешь стрелками, экспортируешь список отборов и проверяешь,
что из него уже есть в локальной папке.

Данные (решения, кэш плейлиста) лежат рядом со скриптом в папке swipe-data.
"""
import argparse, csv, io, json, os, re, socket, sys, threading, time, unicodedata
import urllib.parse
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

def app_dir():
    """Рядом с .exe (frozen) или рядом со скриптом."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE = app_dir()
DATA = BASE / "swipe-data"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
YM_CLIENT = "YandexMusicAndroid/24023621"
API = "https://api.music.yandex.net"
AUDIO_EXT = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".ape", ".wma"}
DEFAULT_PORT = 5055

STATE = {"uuid": None, "playlist": None, "tracks": [], "decisions": {}, "files": {}}


# ---------------------------------------------------------------- helpers
def http_get(url, headers=None, timeout=25):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def norm(s):
    s = (s or "").replace("ё", "е").replace("Ё", "Е")
    s = unicodedata.normalize("NFKD", s).lower()
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("&", " and ")
    s = re.sub(r"[^0-9a-zа-я]+", " ", s)
    return " ".join(s.split())


NOISE = {"remaster", "remastered", "explicit", "deluxe", "bonus", "digital", "mono",
         "stereo", "anniversary", "edition", "expanded", "special", "reissue"}


def clean_title(t):
    s = t or ""
    s = re.sub(r"[\(\[]\s*(feat|ft)\.?.*?[\)\]]", " ", s, flags=re.I)
    s = re.sub(r"\s+(feat|ft)\.?\s+.*$", " ", s, flags=re.I)

    def keep(m):
        words = norm(m.group(1)).split()
        return " " if words and all(w in NOISE or w.isdigit() for w in words) else m.group(0)

    s = re.sub(r"[\(\[]([^\)\]]*)[\)\]]", keep, s)
    s = re.sub(r"\s+-\s+remaster(ed)?\b.*$", " ", s, flags=re.I)
    return norm(s)


def artists_of(names):
    out = []
    for n in names or []:
        a = re.split(r"\s*(?:[,;/]|\bfeat\.?\b|\bft\.?\b)\s*", n, flags=re.I)[0]
        a = norm(a)
        if a:
            out.append(a)
    return out


def seq_in(hay, needle):
    n = len(needle)
    if not n or n > len(hay):
        return False
    return any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


UUID_BARE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def find_uuid(url):
    """Возвращает идентификатор плейлиста: с префиксом (lk., ch.) или голый UUID."""
    m = re.search(r"(([a-z]{2})\.(%s))" % UUID_BARE, url or "")
    if m:
        return m.group(3), m.group(2) + "."
    m = re.search(r"(%s)" % UUID_BARE, url or "")
    if m:
        return m.group(1), ""
    try:
        page = http_get(url).decode("utf-8", "replace")
    except Exception:
        raise ValueError("Не смог открыть ссылку. Скопируй её в Яндекс Музыке через "
                         "«Поделиться» → «Скопировать ссылку».")
    m = re.search(r"(%s)" % UUID_BARE, page)
    if not m:
        raise ValueError("В ссылке нет идентификатора плейлиста. Нужна ссылка вида "
                         "https://music.yandex.ru/playlists/<id> — возьми её через «Поделиться».")
    return m.group(1), ""


def chart_positions():
    """Позиция трека в чарте Яндекса (топ-100), кэш на сутки."""
    DATA.mkdir(exist_ok=True)
    cache = DATA / "chart.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            pass
    data = {}
    try:
        raw = json.loads(http_get(API + "/landing3/chart").decode("utf-8"))["result"]["chart"]
        for e in raw.get("tracks", []):
            tid = str((e.get("track") or {}).get("id") or "")
            pos = (e.get("chart") or {}).get("position") or 0
            if tid:
                data[tid] = int(pos)
        cache.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass
    return data


def api_playlist(uuid, prefix=""):
    """Запрос плейлиста с понятными ошибками; пробует префикс и голый UUID."""
    import urllib.error
    tries = []
    bare = uuid
    for cand in (uuid, prefix + uuid if prefix else None, "lk." + uuid, "ch." + uuid):
        if cand and cand not in tries:
            tries.append(cand)
    last = None
    for cand in tries:
        try:
            body = http_get("%s/playlist/%s" % (API, cand))
        except urllib.error.HTTPError as e:
            last = e.code
            continue
        except Exception as e:
            raise ValueError("Не удалось связаться с Яндекс Музыкой: %s" % e)
        data = json.loads(body.decode("utf-8"))
        raw = data.get("result")
        if raw:
            return raw
        last = (data.get("error") or {}).get("name") or last
    if last == 404:
        raise ValueError(
            "Плейлист недоступен: он приватный или удалён.\n"
            "Открой плейлист в Яндекс Музыке → «⋮» → «Сделать публичным» "
            "(или «Поделиться» → «Скопировать ссылку»), подожди 1–2 минуты "
            "и вставь ссылку снова.")
    raise ValueError("Не получилось прочитать плейлист (%s)." % (last or "неизвестная ошибка"))


def fetch_playlist(url):
    DATA.mkdir(exist_ok=True)
    if re.search(r"/album/|/track/|/artist/", url or ""):
        raise ValueError("Это ссылка на альбом/трек/артиста. Нужна ссылка на плейлист: "
                         "«Плейлисты» → нужный плейлист → «Поделиться» → «Скопировать ссылку».")
    uuid, prefix = find_uuid(url)
    cache = DATA / ("playlist-%s.json" % uuid)
    if cache.exists():
        raw = json.loads(cache.read_text(encoding="utf-8"))
    else:
        raw = api_playlist(uuid, prefix)
        cache.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    tracks, pos, chart = [], 0, chart_positions()
    for e in raw.get("tracks", []):
        t = e.get("track")
        if not t:
            continue
        pos += 1
        alb = (t.get("albums") or [{}])[0]
        cover = t.get("coverUri") or alb.get("coverUri") or ""
        sec = int((t.get("durationMs") or 0) // 1000)
        tracks.append({
            "id": str(t["id"]),
            "artist": ", ".join(a["name"] for a in t.get("artists", [])),
            "artists": [a["name"] for a in t.get("artists", [])],
            "title": t.get("title") or "",
            "album": alb.get("title") or "",
            "year": alb.get("year") or "",
            "genre": alb.get("genre") or "",
            "albumLikes": int(alb.get("likesCount") or 0),
            "chartPos": chart.get(str(t["id"]), 0),
            "sec": sec,
            "dur": "%d:%02d" % (sec // 60, sec % 60),
            "cover": ("https://" + cover.replace("%%", "600x600")) if cover else "",
            "pos": pos,
        })
    meta = {"uuid": uuid, "title": raw.get("title") or "Плейлист",
            "owner": (raw.get("owner") or {}).get("login") or "", "count": len(tracks)}
    return meta, tracks


def decisions_file(uuid):
    return DATA / ("decisions-%s.json" % uuid)


def load_decisions(uuid):
    p = decisions_file(uuid)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_decisions():
    if not STATE["uuid"]:
        return
    DATA.mkdir(exist_ok=True)
    p = decisions_file(STATE["uuid"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE["decisions"], ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def accepted():
    dec = STATE["decisions"]
    return [t for t in STATE["tracks"] if dec.get(t["id"], {}).get("a") == "like"]


def preview_url(track_id):
    if track_id in STATE["files"]:
        return STATE["files"][track_id]
    info = json.loads(http_get("%s/tracks/%s/download-info" % (API, track_id),
                               headers={"User-Agent": UA, "X-Yandex-Music-Client": YM_CLIENT})
                      ).get("result") or []
    best = next((x for x in info if x.get("preview")), None)
    if not best:
        return None
    xml = http_get(best["downloadInfoUrl"]).decode("utf-8", "replace")
    f = dict(re.findall(r"<(\w+)>(.*?)</\1>", xml))
    if not (f.get("host") and f.get("path")):
        return None
    url = "https://%s/get-mp3/%s/%s%s" % (f["host"], f.get("s", ""), f.get("ts", ""), f["path"])
    STATE["files"][track_id] = url
    return url


def scan_folder(path):
    root = Path(path)
    if not root.exists() or not root.is_dir():
        raise ValueError("папка не найдена: %s" % path)
    index = []
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in AUDIO_EXT:
            continue
        stem = re.sub(r"^\s*\d{1,3}[\s._\-]+", "", p.stem)
        rel = str(p.relative_to(root)).replace("\\", "/")
        index.append((norm(stem).split(), norm(rel.replace("/", " / ")).split(), rel))
    out, found_n = [], 0
    for t in accepted():
        want = clean_title(t["title"]).split()
        arts = [a.split() for a in artists_of(t["artists"])]
        hit = None
        for stem_n, full_n, rel in index:
            if not seq_in(stem_n, want):
                continue
            if arts and not any(seq_in(full_n, a) for a in arts):
                continue
            hit = rel
            break
        if hit:
            found_n += 1
        out.append({"id": t["id"], "artist": t["artist"], "title": t["title"],
                    "album": t["album"], "year": t["year"], "genre": t["genre"],
                    "albumLikes": t.get("albumLikes", 0), "chartPos": t.get("chartPos", 0),
                    "found": bool(hit), "file": hit or ""})
    return {"total": len(out), "found": found_n, "rows": out}


SERVICES = [
    ("Spotify", "https://open.spotify.com/search/%s"),
    ("Apple Music", "https://music.apple.com/us/search?term=%s"),
    ("YouTube Music", "https://music.youtube.com/search?q=%s"),
    ("Deezer", "https://www.deezer.com/search/%s"),
    ("SoundCloud", "https://soundcloud.com/search?q=%s"),
    ("VK Музыка", "https://vk.com/audio?q=%s"),
]


def links_page():
    items = accepted()
    rows = []
    for i, t in enumerate(items, 1):
        q = urllib.parse.quote(("%s %s" % (t["artist"], t["title"])).strip(), safe="")
        links = "".join('<a href="%s" target="_blank" rel="noopener">%s</a>' % (tpl % q, esc(name))
                        for name, tpl in SERVICES)
        rows.append("<tr><td class=n>%d</td><td><b>%s</b><br><span class=s>%s</span></td><td class=l>%s</td></tr>"
                    % (i, esc(t["artist"]), esc(t["title"]), links))
    body = "\n".join(rows) or '<tr><td colspan="3" class=s>Пока пусто — выбери треки в приложении.</td></tr>'
    return """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SwipeTracks — поиск в сервисах</title>
<style>
body{margin:0;background:#fff8e7;color:#342416;font:15px/1.4 "VT323","Courier New",monospace}
.wrap{max-width:1100px;margin:0 auto;padding:18px}
h1{font-size:22px;margin:0 0 6px}
p{color:#7a5f45;margin:0 0 14px;font-size:13px}
table{border-collapse:collapse;width:100%;background:#fffdf7;border:3px solid #3a291b}
th,td{border:2px solid #3a291b;padding:6px 8px;text-align:left;vertical-align:top;font-size:13px}
th{background:#ffd45f}
td.n{width:36px;text-align:right;color:#7a5f45}
td.l a{display:inline-block;margin:2px 6px 2px 0;color:#264f8f;text-decoration:none;border-bottom:2px solid #264f8f}
td.l a:hover{background:#e9ffd6}
.s{color:#7a5f45}
</style></head><body><div class=wrap>
<h1>Где искать эти треки</h1>
<p><b>@@COUNT@@</b> шт. Клик — поиск в сервисе. Массовый перенос: вставь <b>selected.txt</b> в TuneMyMusic или Soundiiz — они разложат по Spotify, Apple Music, YouTube Music, Deezer, SoundCloud и VK Музыке.</p>
<table><thead><tr><th></th><th>Трек</th><th>Сервисы</th></tr></thead><tbody>
@@ROWS@@
</tbody></table></div></body></html>""".replace("@@COUNT@@", str(len(items))).replace("@@ROWS@@", body)


def esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def selection_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Артист", "Название", "Альбом", "Год", "Жанр",
                "Лайки альбома", "Чарт", "Есть на диске", "Файл"])
    for r in rows:
        w.writerow([r["artist"], r["title"], r.get("album", ""), r.get("year", ""),
                    r.get("genre", ""), r.get("albumLikes", ""), r.get("chartPos") or "",
                    "да" if r.get("found") is True else ("нет" if r.get("found") is False else ""),
                    r.get("file", "")])
    return "\ufeff" + buf.getvalue()


# ---------------------------------------------------------------- HTML
HTML = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Yandex Picker</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{
  --sky-top:#0a0f22;--sky-mid:#141b36;--sky-bot:#233052;
  --ink:#f2e8d5;--ink-soft:#c8b998;--ink-faint:#b1a084;--line:#060509;
  --paper:#262038;--card:#2e2744;--panel:#1e1930;--deep:#393054;--edge:#4c4170;--inset:#161126;
  --btn-top:#3c3358;--btn-bottom:#171226;--well:#0000005c;
  --green:#6ec44c;--green-dk:#397326;--green-hi:#8ee06e;
  --gold:#ffd45f;--gold-dk:#c18b26;--gold-ink:#402c06;
  --red:#bb4b3d;--red-dk:#7e2f26;--red-hi:#ff9d8e;--red-face:#ffe3dc;
  --accent-ink:#171326;
  --ring:#5b9dff;
  --font:"VT323","Press Start 2P","Courier New",monospace;
}
html,body{height:100%}
body{margin:0;color:var(--ink);font:16px/1.4 var(--font);
  background:linear-gradient(180deg,var(--sky-top),var(--sky-mid) 55%,var(--sky-bot));background-attachment:fixed}
button,input{font-family:inherit;font-size:inherit}
:focus-visible{outline:3px solid var(--ring);outline-offset:2px}
input::placeholder{color:var(--ink-faint);opacity:1}
/* ——— фон: ночное пиксельное небо (world из kalendar, тёмная гамма) ——— */
.world{position:fixed;inset:0;overflow:hidden;pointer-events:none;z-index:0}
.stars{position:absolute;left:0;top:0;width:2px;height:2px;background:transparent;
  box-shadow:64px 48px 0 #dfe8ff,180px 120px 0 -1px #dfe8ff,340px 60px 0 #9fb4e8,420px 210px 0 -1px #dfe8ff,
  600px 90px 0 #ffe9a1,720px 300px 0 -1px #dfe8ff,860px 140px 0 #dfe8ff,980px 60px 0 -1px #9fb4e8,
  1100px 260px 0 #dfe8ff,1240px 90px 0 -1px #ffe9a1,1360px 200px 0 #dfe8ff,1480px 60px 0 -1px #9fb4e8,
  1580px 320px 0 #dfe8ff,1680px 140px 0 -1px #dfe8ff,90px 380px 0 -1px #9fb4e8,300px 440px 0 #dfe8ff,
  520px 400px 0 -1px #9fb4e8,780px 470px 0 #dfe8ff,1020px 420px 0 -1px #9fb4e8,1300px 460px 0 #dfe8ff,
  1600px 430px 0 -1px #9fb4e8,1900px 120px 0 #dfe8ff,2050px 280px 0 -1px #9fb4e8,1840px 380px 0 #dfe8ff;
  animation:twinkle 5s steps(2,end) infinite alternate}
@keyframes twinkle{from{opacity:.55}to{opacity:1}}
.moon{position:absolute;right:8%;top:7%;width:28px;height:28px;background:var(--gold);
  box-shadow:inset -8px -8px 0 var(--gold-dk),0 0 0 4px rgba(255,212,95,.15)}
.cloud{position:absolute;height:18px;width:74px;background:#33406b;box-shadow:0 5px 0 #202a4a;animation:drift 52s steps(80,end) infinite alternate}
.cloud::before,.cloud::after{content:"";position:absolute;background:#33406b}
.cloud::before{width:28px;height:14px;left:12px;top:-11px}
.cloud::after{width:18px;height:10px;left:44px;top:-7px}
.c1{left:6%;top:11%}
.c2{right:14%;top:26%;transform:scale(.72)}
.c3{left:24%;top:60%;transform:scale(.5);opacity:.85;animation-duration:64s}
@keyframes drift{from{margin-left:0}to{margin-left:46px}}
.ground{position:fixed;left:0;right:0;bottom:0;height:14px;background:var(--green-dk);border-top:3px solid var(--line);box-shadow:inset 0 4px 0 #4a8f33;z-index:0;pointer-events:none}
/* ——— каркас ——— */
#app{position:relative;z-index:1;height:100%;display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;gap:10px;padding:8px 12px;background:var(--panel);border-bottom:3px solid var(--line);font-size:14px;color:var(--ink-soft);flex-wrap:wrap}
.brand{display:inline-flex;align-items:center;gap:8px;color:var(--ink)}
.logo{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;background:var(--green);border:3px solid var(--line);box-shadow:0 3px 0 var(--line);color:var(--accent-ink);font-size:16px;font-weight:700}
#ptitle{color:var(--ink);letter-spacing:.5px;max-width:44ch;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#st:not(:empty){background:var(--card);border:2px solid var(--line);box-shadow:0 2px 0 var(--line);padding:2px 8px;color:var(--ink)}
header .sp{flex:1}
/* —— пиксельные кнопки (чернильное «лицо», светлый текст) —— */
button.h{appearance:none;background:var(--paper);border:3px solid var(--line);box-shadow:0 3px 0 var(--line),inset 0 2px 0 var(--btn-top),inset 0 -3px 0 var(--btn-bottom);color:var(--ink);padding:4px 10px;cursor:pointer;font-weight:700;line-height:1.35;transition:transform .08s steps(2,end),box-shadow .08s steps(2,end),background-color .12s,color .12s}
button.h:hover{background:#2c2542;transform:translateY(-1px);box-shadow:0 4px 0 var(--line),inset 0 2px 0 var(--btn-top),inset 0 -3px 0 var(--btn-bottom)}
button.h:active{transform:translateY(2px);box-shadow:0 1px 0 var(--line),inset 0 2px 0 var(--btn-top),inset 0 -2px 0 var(--btn-bottom)}
button.h.gold{background:var(--gold);color:var(--gold-ink);box-shadow:0 3px 0 var(--line),inset 0 2px 0 #fff2bd,inset 0 -3px 0 var(--gold-dk)}
button.h.gold:hover{background:#ffdc76}
button.h.quit{white-space:nowrap;letter-spacing:.5px}
button.h.quit:hover{background:var(--red);color:var(--red-face);box-shadow:0 4px 0 var(--line),inset 0 2px 0 #d67c6f,inset 0 -3px 0 var(--red-dk)}
#ln{display:inline-block;min-width:18px;text-align:center;background:var(--inset);color:var(--gold);padding:0 4px;margin-left:4px}
/* один контрол: mute + громкость в общей рамке */
.volbox{display:inline-flex;align-items:center;gap:6px;background:var(--paper);border:3px solid var(--line);box-shadow:0 3px 0 var(--line),inset 0 2px 0 var(--btn-top),inset 0 -3px 0 var(--btn-bottom);padding:2px 8px}
.volbox #mute{background:transparent;border:0;padding:3px 2px;box-shadow:none;font-size:15px;line-height:1}
.volbox #mute:hover{background:var(--deep);transform:none}
.volbox #mute:active{transform:none;box-shadow:none}
/* ——— прогресс просмотра ——— */
#bar{height:10px;background:var(--inset);border-bottom:3px solid var(--line)}
#bar i{display:block;height:100%;width:0;background:repeating-linear-gradient(90deg,var(--green) 0 8px,var(--green-dk) 8px 12px);transition:width .25s steps(6,end)}
/* ——— сцена ——— */
main{flex:1;display:flex;align-items:center;justify-content:center;position:relative;min-height:0;padding:16px 12px 30px;overflow:auto}
#card{width:min(92vw,400px);display:flex;flex-direction:column;align-items:center;transition:transform .14s steps(4,end),opacity .14s steps(4,end)}
#card img{display:block;width:min(92vw,400px);height:auto;max-height:46vh;object-fit:cover;image-rendering:pixelated;border:4px solid var(--line);background:var(--inset);box-shadow:0 8px 0 rgba(0,0,0,.7);cursor:pointer}
.noart{width:min(92vw,400px);aspect-ratio:1/1;max-height:46vh;border:4px solid var(--line);background:repeating-conic-gradient(var(--panel) 0 25%,var(--deep) 0 50%);background-size:32px 32px;display:flex;align-items:center;justify-content:center;color:var(--green-hi);font-size:72px;box-shadow:0 8px 0 rgba(0,0,0,.7)}
#m{text-align:center;margin-top:14px;width:min(92vw,400px);background:var(--card);border:3px solid var(--line);box-shadow:0 6px 0 var(--line);padding:10px 12px 12px}
#t{font-size:21px;font-weight:700;line-height:1.2;overflow-wrap:anywhere}
#a{margin-top:3px;font-size:15px;color:var(--green-hi);overflow-wrap:anywhere}
#sub{margin-top:8px;font-size:13px}
.pill{display:inline-block;border:2px solid var(--line);background:var(--deep);box-shadow:0 2px 0 var(--line);padding:1px 7px;margin:2px 3px 2px 0;color:var(--ink);font-size:13px}
.pill.hot{background:var(--gold);color:var(--gold-ink)}
/* ——— пиксельные ползунки (seek + громкость) ——— */
input[type=range]{-webkit-appearance:none;appearance:none;background:transparent;cursor:pointer;height:26px}
input[type=range]::-webkit-slider-runnable-track{height:14px;background:linear-gradient(90deg,var(--fill-c,var(--green)) 0 var(--v,0%),var(--inset) var(--v,0%) 100%);border:2px solid var(--line);box-shadow:inset 0 2px 0 var(--well)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:12px;height:20px;margin-top:-3px;background:var(--gold);border:2px solid var(--line);box-shadow:inset 0 2px 0 #fff2bd,0 2px 0 rgba(0,0,0,.55)}
input[type=range]::-moz-range-track{height:14px;background:var(--inset);border:2px solid var(--line)}
input[type=range]::-moz-range-progress{height:14px;background:var(--fill-c,var(--green));border:2px solid var(--line)}
input[type=range]::-moz-range-thumb{width:10px;height:18px;border-radius:0;background:var(--gold);border:2px solid var(--line)}
#seek{flex:1;--fill-c:var(--green)}
#vol{width:84px;--fill-c:var(--gold);margin:0 5px 0 2px}
#pl{display:flex;align-items:center;gap:10px;margin-top:12px}
#tm{font-size:12px;color:var(--ink-faint);white-space:nowrap;min-width:86px;text-align:right}
/* ——— кнопки решений ——— */
footer{display:flex;gap:20px;align-items:center;justify-content:center;padding:12px 16px 26px}
.cbtn{appearance:none;border:3px solid var(--line);width:60px;height:60px;font-size:26px;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:transform .08s steps(2,end),box-shadow .08s steps(2,end)}
.cbtn.green{background:var(--green);color:var(--accent-ink);box-shadow:0 5px 0 var(--line),inset 0 3px 0 #8ee06e,inset 0 -4px 0 var(--green-dk)}
.cbtn.red{background:var(--red);color:var(--red-face);box-shadow:0 5px 0 var(--line),inset 0 3px 0 #d67c6f,inset 0 -4px 0 var(--red-dk)}
.cbtn.cream{width:48px;height:48px;font-size:20px;background:var(--paper);color:var(--ink);box-shadow:0 5px 0 var(--line),inset 0 2px 0 var(--btn-top),inset 0 -3px 0 var(--btn-bottom)}
.cbtn:hover{transform:translateY(-1px)}
.cbtn:active{transform:translateY(3px)}
.cbtn.green:active{box-shadow:0 1px 0 var(--line),inset 0 3px 0 #8ee06e,inset 0 -2px 0 var(--green-dk)}
.cbtn.red:active{box-shadow:0 1px 0 var(--line),inset 0 3px 0 #d67c6f,inset 0 -2px 0 var(--red-dk)}
.cbtn.cream:active{box-shadow:0 1px 0 var(--line),inset 0 2px 0 var(--btn-top),inset 0 -2px 0 var(--btn-bottom)}
#hint{position:fixed;left:50%;transform:translateX(-50%);bottom:82px;z-index:5;background:rgba(22,17,38,.94);border:2px solid var(--edge);box-shadow:0 3px 0 var(--line);padding:3px 10px;font-size:12px;color:var(--ink);white-space:nowrap;pointer-events:none}
/* ——— стартовый экран ——— */
#start{width:min(94vw,560px);text-align:center;padding:26px 22px;background:var(--card);border:3px solid var(--line);box-shadow:0 8px 0 var(--line)}
#start h1{font-size:24px;margin:0 0 10px;line-height:1.25}
#start p{color:var(--ink-soft);margin:0 0 18px;font-size:14px}
#start input{width:100%;padding:11px 12px;border:3px solid var(--line);background:var(--inset);color:var(--ink);box-shadow:inset 0 3px 0 var(--well)}
#start button{margin-top:14px;width:100%;padding:11px;border:3px solid var(--line);cursor:pointer;background:var(--green);color:var(--accent-ink);font-weight:700;font-size:16px;box-shadow:0 4px 0 var(--line),inset 0 2px 0 #8ee06e,inset 0 -3px 0 var(--green-dk);transition:transform .08s steps(2,end),box-shadow .08s steps(2,end)}
#start button:hover{transform:translateY(-1px);box-shadow:0 5px 0 var(--line),inset 0 2px 0 #8ee06e,inset 0 -3px 0 var(--green-dk)}
#start button:active{transform:translateY(3px);box-shadow:0 1px 0 var(--line),inset 0 2px 0 #8ee06e,inset 0 -2px 0 var(--green-dk)}
#start .err{color:var(--red-hi);background:#3a1712;border:2px solid var(--edge);padding:6px 8px;margin-top:10px;font-size:13px;white-space:pre-line;text-align:left}
#start .tips{margin-top:16px;text-align:left;font-size:12.5px;color:var(--ink-soft);display:grid;gap:8px}
#start .tips div{background:var(--panel);border:2px solid var(--line);padding:8px 10px;box-shadow:0 2px 0 var(--line)}
#start .tips b{color:var(--gold)}
.err:empty{display:none}
.note{font-size:11.5px;color:var(--ink-soft);padding:8px 16px;border-top:2px solid var(--edge);background:var(--panel);line-height:1.35}
.note b{color:var(--gold)}
/* ——— панель отборов ——— */
#drawer{position:fixed;top:0;right:-440px;width:430px;max-width:96vw;height:100%;background:var(--paper);border-left:4px solid var(--line);box-shadow:-8px 0 0 rgba(0,0,0,.45);transition:right .16s steps(6,end);display:flex;flex-direction:column;z-index:10}
#drawer.open{right:0}
#drawer h3{margin:0;padding:12px 14px;border-bottom:3px solid var(--line);background:var(--panel);font-size:16px;display:flex;align-items:center;gap:10px}
#drawer h3 .x{margin-left:auto;cursor:pointer;color:var(--red-face);background:var(--red);border:2px solid var(--line);width:32px;height:32px;font-size:15px;line-height:1}
#drawer h3 .x:hover{background:#a53e31}
#drawer .body{flex:1;overflow:auto;padding:10px 14px}
#drawer .body.check{flex:0 0 auto;border-top:3px solid var(--line);max-height:46%}
.it{display:flex;gap:8px;align-items:center;padding:6px 8px;font-size:13px;background:var(--card);border:2px solid var(--line);box-shadow:0 3px 0 var(--line);margin:0 0 9px;color:var(--ink)}
.it .n{color:var(--gold-ink);background:var(--gold);border:2px solid var(--line);min-width:24px;height:24px;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;flex:none}
.it .sm{color:var(--ink-faint);font-size:11px}
.it .x{margin-left:auto;background:var(--panel);border:2px solid var(--line);color:var(--red-hi);cursor:pointer;width:26px;height:26px;font-size:13px;flex:none;box-shadow:0 2px 0 var(--line)}
.it .x:hover{background:var(--red);color:var(--red-face)}
.empty{color:var(--ink-faint);padding:8px 0;font-size:13px}
#drawer .foot{padding:10px 14px;border-top:3px solid var(--line);border-bottom:3px solid var(--line);background:var(--panel);display:flex;gap:12px;flex-wrap:wrap;font-size:13px}
.row{display:flex;gap:8px;margin:10px 0}
.row input{flex:1;min-width:0;padding:8px 10px;border:3px solid var(--line);background:var(--inset);color:var(--ink);box-shadow:inset 0 2px 0 var(--well)}
.sect{color:var(--ink-soft);font-size:12px}
#scanres{margin-top:8px;font-size:13px;color:var(--ink-soft)}
table{border-collapse:collapse;width:100%;font-size:12px;margin-top:8px}
th,td{padding:4px 6px;border:2px solid var(--line);text-align:left;word-break:break-word}
th{background:var(--deep);color:var(--ink);position:sticky;top:0;z-index:1}
tbody tr:nth-child(odd){background:var(--card)}
tbody tr:nth-child(even){background:var(--paper)}
td.ok{color:var(--green-hi);font-weight:700}
td.no{color:var(--red-hi);font-weight:700}
.rep{margin-top:8px;font-size:13px}
/* ——— прочее ——— */
#toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%) translateY(16px);background:var(--gold);color:#3a2a08;border:3px solid var(--line);box-shadow:0 4px 0 rgba(0,0,0,.55);padding:8px 14px;font-size:13px;opacity:0;transition:opacity .12s steps(3,end),transform .12s steps(3,end);pointer-events:none;z-index:30}
#toast.on{opacity:1;transform:translateX(-50%)}
a.dl{color:var(--green-hi);font-weight:700;text-decoration:underline;text-decoration-thickness:2px}
.closed{position:relative;z-index:1;height:100%;display:flex;align-items:center;justify-content:center;padding:40px;text-align:center;color:var(--ink);font-size:16px}
@media (max-width:640px){
  #hint{display:none}
  header{gap:6px;padding:7px 8px;font-size:13px}
  #ptitle{max-width:22ch}
  #vol{width:64px}
  .volbox{gap:4px;padding:2px 6px}
  .cbtn{width:52px;height:52px;font-size:22px}
  .cbtn.cream{width:44px;height:44px;font-size:18px}
  footer{gap:14px;padding:10px 12px 22px}
  main{padding:12px 8px 26px}
}
@media (max-height:720px){
  #card img,.noart{max-height:38vh}
  footer{padding:8px 12px 18px}
  .cbtn{width:54px;height:54px}
}
@media (prefers-reduced-motion:reduce){
  *{animation:none!important;transition:none!important}
}
</style></head><body>
<div class="world" aria-hidden="true"><i class="stars"></i><i class="cloud c1"></i><i class="cloud c2"></i><i class="cloud c3"></i></div>

<div id="app">
<header>
  <span class="brand"><span class="logo" aria-hidden="true">♫</span><b id="ptitle">SwipeTracks</b></span>
  <span id="st"></span><span class="sp"></span>
  <span class="volbox"><button class="h" id="mute" title="Звук: вкл/выкл" aria-label="Звук вкл/выкл">🔊</button><input id="vol" type="range" min="0" max="100" value="80" title="Громкость" aria-label="Громкость"></span>
  <button class="h" id="sortPop" title="Сортировка по популярности">⇅ популярные</button>
  <button class="h quit" id="quit" title="Закрыть приложение" aria-label="Выход">выход</button>
  <button class="h gold" id="openDrawer">Отборы <b id="ln">0</b></button>
</header>
<div id="bar"><i id="pr"></i></div>
<main>
  <div id="start">
    <h1>Отбор треков из плейлиста</h1>
    <p>Вставь ссылку на публичный плейлист Яндекс Музыки — покажу карточки с превью, стрелками отбираешь нужное.</p>
    <input id="url" placeholder="https://music.yandex.ru/playlists/...">
    <button id="go">Загрузить плейлист</button>
    <div class="err" id="err"></div>
    <div class="tips">
      <div><b>Сначала сделай плейлист публичным.</b> В Яндекс Музыке: открой плейлист → «⋮» → «Сделать публичным» (или «Поделиться» → «Скопировать ссылку»). После публикации подожди <b>1–2 минуты</b> — иначе ссылка отвечает ошибкой. Приватные плейлисты и «Мне нравится» недоступны.</div>
      <div>Готовый список (<b>selected.txt</b> / <b>selected.csv</b>) можно залить в <b>TuneMyMusic</b> или <b>Soundiiz</b> и разложить по плейлистам в <b>Spotify, Apple Music, YouTube Music, Deezer, SoundCloud и VK Музыке</b> — просто вставь список или файл.</div>
    </div>
  </div>
  <div id="card" hidden></div>
</main>
<footer id="controls" hidden>
  <button class="cbtn red" id="skip" title="Не надо (←)">✕</button>
  <button class="cbtn cream" id="undo" title="Отменить (Backspace)">↶</button>
  <button class="cbtn green" id="like" title="В отборы (→)">♥</button>
</footer>
<div id="hint" hidden>← не надо · → в отборы · Ctrl+←/→ ±5 с · Space пауза · Backspace отменить</div>
</div>
<aside id="drawer">
  <h3>Отборы (<span id="dn">0</span>)<button class="x" id="closeDrawer" aria-label="Закрыть панель отборов">✕</button></h3>
  <div class="body" id="dl"></div>
  <div class="foot">
    <a class="dl" id="e1" href="/api/export/txt" download="selected.txt">↓ selected.txt</a>
    <a class="dl" id="e2" href="/api/export/csv" download="selected.csv">↓ selected.csv</a>
    <a class="dl" id="e3" href="/api/export/links.html" target="_blank" rel="noopener">↗ поиск в сервисах</a>
  </div>
  <div class="note">Список из selected.txt/csv заливается в <b>TuneMyMusic</b> или <b>Soundiiz</b> и разносится по Spotify, Apple Music, YouTube Music, Deezer, SoundCloud и VK Музыке.</div>
  <div class="body check">
    <div class="sect">Проверить, что уже скачано</div>
    <div class="row"><input id="folder" placeholder="C:\Users\...\Music"><button class="h" id="scan">Проверить</button></div>
    <div id="scanres"></div>
    <div id="scantable"></div>
  </div>
</aside>
<div id="toast"></div>
<audio id="au" preload="none"></audio>
<script>
const S={idx:0,tracks:[],decisions:{},audioOn:true,animating:false,seeking:false,rows:null,popSort:false};
const $=s=>document.querySelector(s);
const au=$('#au'), card=$('#card'), main=$('main'), start=$('#start');
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function fmt(s){s=Math.max(0,Math.floor(s||0));return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')}
function fill(el){const min=+el.min||0,max=+el.max||100,v=+el.value||0;el.style.setProperty('--v',(max>min?(100*(v-min)/(max-min)):0).toFixed(1)+'%')}
function toast(m){const t=$('#toast');t.textContent=m;t.classList.add('on');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('on'),1800)}
async function api(path,body){
  const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:undefined);
  return r.ok?r.json():null;
}
function counts(){const d=Object.values(S.decisions);return {likes:d.filter(x=>x.a==='like').length,n:d.length}}
function updHud(){
  const c=counts(),total=S.tracks.length;
  $('#st').textContent = total?`${c.likes} в отборах · ${c.n} просмотрено · осталось ${total-c.n}`:'';
  $('#ln').textContent=c.likes;$('#dn').textContent=c.likes;
  $('#pr').style.width=total?(100*c.n/total).toFixed(2)+'%':'0';
  $('#undo').style.opacity=c.n?'1':'.6';
}
function updTm(){const sk=$('#seek'),tm=$('#tm');if(sk&&!S.seeking)sk.value=au.currentTime||0;if(sk)fill(sk);if(tm)tm.textContent=fmt(au.currentTime)+' / '+fmt((isFinite(au.duration)&&au.duration)?au.duration:30)}
function seekBy(d){const dur=(isFinite(au.duration)&&au.duration)?au.duration:30;au.currentTime=Math.min(dur,Math.max(0,(au.currentTime||0)+d));updTm()}
au.addEventListener('timeupdate',updTm);
au.addEventListener('loadedmetadata',()=>{const sk=$('#seek');if(sk)sk.max=(isFinite(au.duration)&&au.duration)?au.duration:30;updTm()});
au.addEventListener('error',()=>{const pl=$('#pl');if(pl)pl.style.display='none'});

function render(){
  const t=S.tracks[S.idx]; updHud();
  if(!t){card.hidden=true;start.hidden=false;start.innerHTML=`<h1>Всё просмотрено</h1><p>Отобрано: <b>${counts().likes}</b>. Открой «Отборы» справа, чтобы скачать список и проверить папку.</p><button id="again">Начать заново</button>`;$('#again').onclick=resetAll;au.pause();return}
  start.hidden=true;card.hidden=false;$('#controls').hidden=false;$('#hint').hidden=false;
  card.classList.remove('fly-l','fly-r');
  card.innerHTML=(t.cover?`<img id="art" src="${esc(t.cover)}" alt="Обложка: ${esc(t.title)}">`:`<div class="noart">♪</div>`)+
    `<div id="m"><div id="t">${esc(t.title)}</div><div id="a">${esc(t.artist)}</div>`+
    `<div id="sub">${t.year?`<span class="pill">${t.year}</span>`:''}${t.genre?`<span class="pill">${esc(t.genre)}</span>`:''}<span class="pill">${esc(t.dur)}</span>`+
    `${t.chartPos?`<span class="pill hot">#${t.chartPos} чарт</span>`:''}${t.albumLikes?`<span class="pill hot">♥ ${t.albumLikes}</span>`:''}</div>`+
    `<div id="pl"><input id="seek" type="range" min="0" max="30" step="0.1" value="0" aria-label="Перемотка превью"><div id="tm">0:00 / 0:30</div></div></div>`;
  const art=card.querySelector('#art'); if(art) art.onclick=()=>{au.paused?au.play().catch(()=>{}):au.pause()};
  const sk=$('#seek');
  if(sk){S.seeking=false;sk.max=30;sk.oninput=()=>{S.seeking=true;au.currentTime=+sk.value;fill(sk);updTm()};sk.onchange=()=>{S.seeking=false}}
  updTm();
  if(S.audioOn){au.src='/api/preview/'+encodeURIComponent(t.id);au.play().catch(()=>{})}else au.pause();
  for(let k=1;k<=3;k++){const n=S.tracks[S.idx+k];if(n&&n.cover){const i=new Image();i.src=n.cover}}
}
function advance(){
  const n=S.tracks.length;
  for(let k=1;k<=n;k++){const j=(S.idx+k)%n;if(!S.decisions[S.tracks[j].id]){S.idx=j;return}}
  S.idx=n;
}
function decide(action){
  const t=S.tracks[S.idx]; if(!t||S.animating)return;
  S.animating=true;S.decisions[t.id]={a:action,t:Date.now()/1000};
  api('/api/decide',{id:t.id,action});
  card.classList.add(action==='like'?'fly-r':'fly-l');
  setTimeout(()=>{advance();S.animating=false;render();drawList()},matchMedia('(prefers-reduced-motion: reduce)').matches?0:110);
}
function undo(){
  const e=Object.entries(S.decisions).sort((a,b)=>a[1].t-b[1].t); if(!e.length)return;
  const id=e[e.length-1][0]; delete S.decisions[id]; api('/api/undo',{id});
  S.idx=Math.max(0,S.tracks.findIndex(t=>t.id===id)); render(); drawList();
}
function removeSel(id){if(!S.decisions[id]||S.decisions[id].a!=='like')return;delete S.decisions[id];api('/api/undo',{id});S.idx=Math.max(0,S.tracks.findIndex(t=>t.id===id));render();drawList()}
function drawList(){
  const items=S.tracks.filter(t=>S.decisions[t.id]&&S.decisions[t.id].a==='like');
  $('#dl').innerHTML=items.map((t,i)=>`<div class="it"><span class="n">${i+1}</span><div><div>${esc(t.title)}</div><div class="sm">${esc(t.artist)}</div></div><button class="x" onclick="removeSel('${t.id}')">✕</button></div>`).join('')||'<div class="empty">Пока пусто</div>';
  $('#dn').textContent=items.length;$('#ln').textContent=items.length;
}
async function resetAll(){
  if(!confirm('Сбросить все решения?'))return;
  S.decisions={};S.idx=0;await api('/api/reset',{});render();drawList();
}
function applyPlaylist(data){
  S.tracks=data.tracks;S.decisions=data.decisions||{};
  $('#ptitle').textContent=data.playlist.title+(data.playlist.owner?' · '+data.playlist.owner:'');
  S.idx=Math.max(0,S.tracks.findIndex(t=>!S.decisions[t.id]));
  if(S.idx<0)S.idx=S.tracks.length;
  render();drawList();
}
async function loadPlaylist(url){
  const err=$('#err'); err.textContent='';
  const r=await fetch('/api/load',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});
  const j=await r.json().catch(()=>null);
  if(!r.ok||!j){err.textContent=(j&&j.error)||'Не получилось загрузить плейлист';return}
  applyPlaylist(j);
}
$('#go').onclick=()=>loadPlaylist($('#url').value.trim());
$('#url').addEventListener('keydown',e=>{if(e.key==='Enter')$('#go').click()});
$('#skip').onclick=()=>decide('skip');
$('#like').onclick=()=>decide('like');
$('#undo').onclick=undo;
$('#openDrawer').onclick=()=>{$('#drawer').classList.add('open');drawList()};
$('#closeDrawer').onclick=()=>$('#drawer').classList.remove('open');
const volEl=$('#vol'), muteEl=$('#mute');
function updMute(){muteEl.textContent=(au.muted||au.volume===0)?'🔇':(au.volume<0.5?'🔉':'🔊')}
function applyVol(v,save){
  const val=Math.max(0,Math.min(100,+v||0));
  volEl.value=val; au.volume=val/100; fill(volEl);
  if(val>0&&au.muted)au.muted=false;
  if(save)localStorage.setItem('yp-vol',String(val));
  updMute();
}
volEl.oninput=()=>applyVol(volEl.value,true);
muteEl.onclick=()=>{au.muted=!au.muted;updMute()};
applyVol(localStorage.getItem('yp-vol')??80,false);
$('#sortPop').onclick=()=>{
  S.popSort=!S.popSort;
  const key=t=>[(t.albumLikes||0),(t.chartPos?1000-t.chartPos:0)];
  S.tracks.sort((a,b)=>{
    if(S.popSort){const x=key(b),y=key(a);return x[0]-y[0]||x[1]-y[1]||a.pos-b.pos}
    return a.pos-b.pos;
  });
  S.idx=Math.max(0,S.tracks.findIndex(t=>!S.decisions[t.id]));
  if(S.idx<0)S.idx=S.tracks.length;
  render();drawList();
  toast(S.popSort?'Сначала популярные':'Исходный порядок');
};
$('#quit').onclick=async()=>{
  if(!confirm('Закрыть приложение?'))return;
  await fetch('/api/quit').catch(()=>{});
  document.body.innerHTML='<div class="closed">Приложение закрыто. Можно закрыть вкладку.</div>';
};
$('#scan').onclick=async()=>{  const path=$('#folder').value.trim(); if(!path){toast('Укажи папку');return}
  $('#scanres').textContent='Сканирую…';
  const r=await fetch('/api/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path})});
  const j=await r.json().catch(()=>null);
  if(!r.ok||!j){$('#scanres').textContent=(j&&j.error)||'Ошибка';return}
  S.rows=j.rows;
  $('#scanres').textContent=`Найдено ${j.found} из ${j.total}.`;
  $('#scantable').innerHTML='<table><thead><tr><th>Трек</th><th>Есть</th><th>Файл</th></tr></thead><tbody>'+
    j.rows.map(r=>`<tr><td>${esc(r.artist)} — ${esc(r.title)}</td><td class="${r.found?'ok':'no'}">${r.found?'✓':'—'}</td><td>${esc(r.file)}</td></tr>`).join('')+
    '</tbody></table><div class="rep"><a class="dl" href="/api/export/report.csv" download="selection-report.csv">↓ скачать отчёт CSV</a></div>';
  toast('Готово');
};
addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&(e.key==='ArrowLeft'||e.key==='ArrowRight')){e.preventDefault();seekBy(e.key==='ArrowLeft'?-5:5);return}
  if(e.target.tagName==='INPUT')return;
  if(e.key===' '){e.preventDefault();au.paused?au.play().catch(()=>{}):au.pause();return}
  if(e.key==='ArrowLeft'){e.preventDefault();decide('skip')}
  else if(e.key==='ArrowRight'){e.preventDefault();decide('like')}
  else if(e.key==='Backspace'){e.preventDefault();undo()}
  else if(e.key==='Escape'){$('#drawer').classList.remove('open')}
});
(async()=>{
  const r=await fetch('/api/init'); const j=await r.json();
  if(j.loaded){applyPlaylist(j)} else {start.hidden=false}
})();
</script></body></html>
"""


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "SwipeTracks/1.0"

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def state_payload(self):
        return {"loaded": bool(STATE["tracks"]), "playlist": STATE["playlist"],
                "tracks": STATE["tracks"], "decisions": STATE["decisions"]}

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            return self.send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        if p == "/api/init":
            return self.send(200, json.dumps(self.state_payload(), ensure_ascii=False).encode())
        if p.startswith("/api/preview/"):
            tid = urllib.parse.unquote(p.rsplit("/", 1)[-1])
            try:
                url = preview_url(tid)
            except Exception:
                url = None
            if not url:
                return self.send(404, b'{"error":"no preview"}')
            return self.send(302, b"", extra={"Location": url})
        if p == "/api/export/txt":
            txt = "\n".join("%s - %s" % (t["artist"], t["title"]) for t in accepted())
            if txt:
                txt += "\n"
            return self.send(200, txt.encode("utf-8"), "text/plain; charset=utf-8",
                             {"Content-Disposition": "attachment; filename=selected.txt"})
        if p == "/api/export/csv":
            rows = [dict(t, found="", file="") for t in accepted()]
            data = selection_csv(rows).encode("utf-8")
            return self.send(200, data, "text/csv; charset=utf-8",
                             {"Content-Disposition": "attachment; filename=selected.csv"})
        if p == "/api/export/report.csv":
            rows = STATE.get("scan_rows") or [dict(t, found="", file="") for t in accepted()]
            data = selection_csv(rows).encode("utf-8")
            return self.send(200, data, "text/csv; charset=utf-8",
                             {"Content-Disposition": "attachment; filename=selection-report.csv"})
        if p == "/api/export/links.html":
            return self.send(200, links_page().encode("utf-8"), "text/html; charset=utf-8")
        if p == "/api/quit":
            self.send(200, b'{"ok":true}')
            threading.Timer(0.3, lambda: os._exit(0)).start()
            return
        if p == "/favicon.ico":
            return self.send(204)
        self.send(404, b'{"error":"not found"}')

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        body = self.body_json()
        if p == "/api/load":
            url = (body.get("url") or "").strip()
            if not url:
                return self.send(400, json.dumps({"error": "пустая ссылка"}).encode())
            try:
                meta, tracks = fetch_playlist(url)
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode())
            STATE.update(uuid=meta["uuid"], playlist=meta, tracks=tracks,
                         decisions=load_decisions(meta["uuid"]), files={}, scan_rows=None)
            return self.send(200, json.dumps(self.state_payload(), ensure_ascii=False).encode())
        if p == "/api/decide":
            tid, action = str(body.get("id", "")), body.get("action")
            if action in ("like", "skip") and tid:
                STATE["decisions"][tid] = {"a": action, "t": time.time()}
                save_decisions()
            return self.send(200, b'{"ok":true}')
        if p == "/api/undo":
            STATE["decisions"].pop(str(body.get("id", "")), None)
            save_decisions()
            return self.send(200, b'{"ok":true}')
        if p == "/api/reset":
            STATE["decisions"] = {}
            save_decisions()
            return self.send(200, b'{"ok":true}')
        if p == "/api/scan":
            try:
                res = scan_folder((body.get("path") or "").strip())
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode())
            STATE["scan_rows"] = res["rows"]
            return self.send(200, json.dumps(res, ensure_ascii=False).encode())
        self.send(404, b'{"error":"not found"}')


def free_port(start):
    for port in range(start, start + 20):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("нет свободного порта")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", help="ссылка на плейлист (иначе введёшь в браузере)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()

    if args.url:
        try:
            meta, tracks = fetch_playlist(args.url)
            STATE.update(uuid=meta["uuid"], playlist=meta, tracks=tracks,
                         decisions=load_decisions(meta["uuid"]), files={}, scan_rows=None)
            print("плейлист: %s (%d треков)" % (meta["title"], meta["count"]))
        except Exception as e:
            print("не загрузил плейлист: %s" % e)

    port = free_port(args.port)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d" % port
    print("SwipeTracks: %s  (Ctrl+C — остановить)" % url)
    if not args.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
