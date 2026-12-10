#!/usr/bin/env python3
"""每天同步 IPTV 源并检测能否播放，生成订阅文件到 output/。只用 Python 标准库。"""
import concurrent.futures as cf
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "output")
SOURCES = os.environ.get("IPTV_SOURCES", os.path.join(ROOT, "sources.json"))
BLACKLIST = os.environ.get("IPTV_BLACKLIST", os.path.join(ROOT, "blacklist.json"))
TIMEOUT = float(os.environ.get("IPTV_TIMEOUT", "8"))
WORKERS = int(os.environ.get("IPTV_WORKERS", "32"))
TOTAL_CAP = float(os.environ.get("IPTV_TOTAL_CAP", str(25 * 60)))  # 秒
MAX_LINES_PER_NAME = 3
EPG = "https://live.fanmingming.cn/e.xml"
UA = "Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Mobile Safari/537.36"
CST = timezone(timedelta(hours=8))
SEG_MIN = 1024
SPEED_BYTES = 1024 * 1024  # 每条线路最多下载 1MB 测速
SPEED_SECS = 6

CTX = ssl.create_default_context()
CTX_LOOSE = ssl.create_default_context()
CTX_LOOSE.check_hostname = False
CTX_LOOSE.verify_mode = ssl.CERT_NONE


class Dead(Exception):
    pass


class Unknown(Exception):
    pass


def slugify(name, used):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "list"
    base, i = s, 2
    while s in used:
        s = "%s-%d" % (base, i)
        i += 1
    used.add(s)
    return s


def http_speed(url, limit=SPEED_BYTES, max_secs=SPEED_SECS):
    """下载最多 limit 字节测速，返回 (首字节延迟ms, 字节数, KB/s, 前2000字节)。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    ctx = CTX_LOOSE if url.startswith("https") else None
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:
            first = r.read(16 * 1024)
            ttfb = time.time() - t0
            got, head = len(first), first[:2000]
            t1 = time.time()
            while got < limit and time.time() - t1 < max_secs:
                chunk = r.read(32 * 1024)
                if not chunk:
                    break
                got += len(chunk)
            dt = max(time.time() - t0, 0.001)
            return int(ttfb * 1000), got, int(got / 1024 / dt), head
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise Dead("HTTP %d" % e.code)
        raise Unknown("HTTP %d" % e.code)
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, socket.gaierror) and reason.errno in (
            socket.EAI_NONAME, getattr(socket, "EAI_NODATA", -5)
        ):
            raise Dead("域名不存在")
        raise Unknown(str(reason)[:80])
    except (socket.timeout, TimeoutError):
        raise Unknown("超时")
    except Exception as e:
        raise Unknown(type(e).__name__)


def http_get(url, limit=None, timeout=TIMEOUT):
    """返回 (bytes, final_url)。limit 为最多读取的字节数。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    ctx = CTX_LOOSE if url.startswith("https") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            data = r.read(limit) if limit else r.read()
            return data, r.geturl()
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise Dead("HTTP %d" % e.code)
        raise Unknown("HTTP %d" % e.code)
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, socket.gaierror) and reason.errno in (
            socket.EAI_NONAME, getattr(socket, "EAI_NODATA", -5)
        ):
            raise Dead("域名不存在")
        raise Unknown(str(reason)[:80])
    except (socket.timeout, TimeoutError):
        raise Unknown("超时")
    except (ConnectionError, ssl.SSLError, OSError) as e:
        raise Unknown(type(e).__name__)
    except Exception as e:  # 防止任何意外让整个任务崩溃
        raise Unknown(type(e).__name__)


# ---------------- 解析列表 ----------------
ATTR = re.compile(r'([\w-]+)="([^"]*)"')


def parse_list(text):
    items = []
    if "#EXTM3U" in text[:2000] or "#EXTINF" in text:
        info = None
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                attrs = dict(ATTR.findall(line))
                name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
                info = {
                    "name": name or attrs.get("tvg-name", "未命名"),
                    "group": attrs.get("group-title", ""),
                    "logo": attrs.get("tvg-logo", ""),
                }
            elif line.startswith("#"):
                continue
            elif "://" in line:
                ch = dict(info or {"name": "未命名", "group": "", "logo": ""})
                ch["url"] = line
                items.append(ch)
                info = None
    else:
        group = ""
        for line in text.splitlines():
            line = line.strip()
            if not line or "," not in line:
                continue
            name, rest = line.split(",", 1)
            rest = rest.strip()
            if rest.startswith("#genre#"):
                group = name.strip()
                continue
            for u in rest.split("#"):  # TXT 里多个地址用 # 分隔
                u = u.strip()
                if "://" in u:
                    items.append({"name": name.strip(), "group": group, "logo": "", "url": u})
    return items


# ---------------- 黑名单 ----------------
VIDEO_FILE = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".rmvb", ".m4v", ".webm")
STAMP_NAME = re.compile(r"^\s*\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(\s+\d{1,2}:\d{2}(:\d{2})?)?\s*$")
LIVE_LIKE = re.compile(r"^(CCTV|CGTN|CETV|CHC)|卫视|凤凰|TVB|翡翠|明珠|东森|中天|纬来", re.I)


def load_blacklist():
    if not os.path.exists(BLACKLIST):
        return {}
    with open(BLACKLIST, encoding="utf-8") as f:
        return json.load(f)


def _match(rules, text):
    """规则是普通文字时按「包含」匹配（不分大小写）；以 re: 开头时按正则匹配。"""
    t = text or ""
    for r in rules or []:
        r = str(r).strip()
        if not r:
            continue
        if r.startswith("re:"):
            try:
                if re.search(r[3:], t, re.I):
                    return r
            except re.error:
                continue
        elif r.lower() in t.lower():
            return r
    return None


def blocked_reason(ch, bl):
    """返回屏蔽原因；不屏蔽返回 None。"""
    name, url, group = ch.get("name", ""), ch.get("url", ""), ch.get("group", "")
    for r in bl.get("allow", []):  # 白名单：地址或频道名命中就不屏蔽
        if _match([r], url) or _match([r], name):
            return None
    hit = _match(bl.get("names"), name)
    if hit:
        return "频道名命中「%s」" % hit
    hit = _match(bl.get("urls"), url)
    if hit:
        return "地址命中「%s」" % hit
    hit = _match(bl.get("groups"), group)
    if hit:
        return "分组命中「%s」" % hit
    if bl.get("auto_stamp", True) and STAMP_NAME.match(name):
        return "别人列表里的更新时间条目"
    if bl.get("auto_fake_live", True):
        path = urllib.parse.urlparse(url).path.lower()
        key = norm_name(name)
        if path.endswith(VIDEO_FILE) and LIVE_LIKE.search(key):
            return "直播频道名却指向单个视频文件（疑似伪装广告）"
    return None


# ---------------- 检测 ----------------
def resolve(base, ref):
    return urllib.parse.urljoin(base, ref)


def check_hls(url, depth=0):
    data, final = http_get(url, limit=512 * 1024)
    text = data.decode("utf-8", "ignore")
    if "#EXTM3U" not in text[:1024]:
        raise Dead("不是有效的播放列表")
    lines = [l.strip() for l in text.splitlines()]
    if "#EXT-X-STREAM-INF" in text:
        if depth > 2:
            raise Dead("嵌套过深")
        best, best_bw, res = None, -1, ""
        for i, l in enumerate(lines):
            if l.startswith("#EXT-X-STREAM-INF"):
                bw = re.search(r"BANDWIDTH=(\d+)", l)
                bw = int(bw.group(1)) if bw else 0
                nxt = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
                if nxt and bw > best_bw:
                    best, best_bw = nxt, bw
                    m = re.search(r"RESOLUTION=(\d+x\d+)", l)
                    res = m.group(1) if m else ""
        if not best:
            raise Dead("主列表里没有子流")
        info = check_hls(resolve(final, best), depth + 1)
        info["resolution"] = info.get("resolution") or res
        return info
    segs = [l for l in lines if l and not l.startswith("#")]
    if not segs:
        raise Dead("播放列表里没有分片")
    seg = resolve(final, segs[0])
    if seg.split("?")[0].endswith((".m3u8", ".m3u")):
        return check_hls(seg, depth + 1)
    ttfb, got, kbps, _ = http_speed(seg)
    if got < SEG_MIN:
        raise Unknown("分片数据太少")
    return {"resolution": "", "speed": kbps, "seg_ttfb": ttfb}


def check_stream(url):
    t0 = time.time()
    try:
        if not url.lower().startswith(("http://", "https://")):
            return {"status": "unknown", "note": "非 HTTP 协议，无法检测"}
        path = urllib.parse.urlparse(url).path.lower()
        if path.endswith((".m3u8", ".m3u")) or "m3u8" in url.lower():
            info = check_hls(url)
        else:
            ttfb, got, kbps, head = http_speed(url, limit=512 * 1024)
            if "#EXTM3U" in head.decode("utf-8", "ignore"):
                info = check_hls(url)
            elif got < SEG_MIN:
                raise Unknown("数据太少")
            else:
                info = {"resolution": "", "speed": kbps}
        info.update(status="ok", latency=int((time.time() - t0) * 1000))
        return info
    except Dead as e:
        return {"status": "dead", "note": str(e)}
    except Unknown as e:
        return {"status": "unknown", "note": str(e)}
    except Exception as e:
        return {"status": "unknown", "note": type(e).__name__}


# ---------------- 输出 ----------------
PROVINCES = ("北京 天津 上海 重庆 河北 山西 辽宁 吉林 黑龙江 江苏 浙江 安徽 福建 江西 山东 河南 湖北 湖南 广东 "
             "海南 四川 贵州 云南 陕西 甘肃 青海 内蒙古 广西 西藏 宁夏 新疆 深圳 广州 杭州 南京 "
             "武汉 成都 西安 哈尔滨 长春 沈阳 大连 青岛 厦门 苏州 无锡 宁波 济南 郑州 长沙 南昌 合肥 福州 "
             "昆明 贵阳 南宁 兰州 太原 石家庄 呼和浩特 乌鲁木齐 拉萨 银川 西宁 海口 三沙 佛山 东莞").split()
SUFFIX = re.compile(r"(\s|-|_)*(\[[^\]]*\]|\([^)]*\)|（[^）]*）|HEVC|H265|H\.265|1080P|720P|FHD|UHD|HD|SD|"
                    r"高清|超清|标清|蓝光|超高清|频道|IPV6|IPV4)$", re.I)
CCTV_RE = re.compile(r"^CCTV[-\s_]*(4K|8K|5\+|\d{1,2})(欧洲|美洲|北美)?", re.I)
CCTV_ALIAS = {"央视综合": "1", "央视财经": "2", "央视综艺": "3", "央视中文国际": "4", "央视体育": "5",
              "央视电影": "6", "央视新闻": "13", "央视少儿": "14", "央视音乐": "15"}


def norm_name(name):
    """统一频道名：CCTV-1 / CCTV1综合 / CCTV-1 HD → CCTV1；湖南卫视高清 → 湖南卫视。"""
    n = name.strip().replace("\u3000", " ")
    up = n.upper().replace("ＣＣＴＶ", "CCTV")
    m = CCTV_RE.match(up)
    if m:
        num = m.group(1).upper()
        if num.isdigit():
            num = str(int(num))
        return "CCTV" + num + (m.group(2) or "")
    for k, v in CCTV_ALIAS.items():
        if up.startswith(k):
            return "CCTV" + v
    prev = None
    while prev != up:  # 反复去掉末尾的清晰度/括号等后缀
        prev = up
        up = SUFFIX.sub("", up).strip()
    up = re.sub(r"[\s_\-]+", "", up)
    return up or name.strip()


def group_of(key, orig_group=""):
    g = (orig_group or "").upper()
    if key.startswith(("CCTV", "CGTN", "CETV")) or "央视" in key or "央视" in g or "CCTV" in g:
        return "央视"
    if "卫视" in key:
        return "卫视"
    if any(p in key for p in PROVINCES) or any(w in g for w in ("地方", "本地", "省", "市")):
        return "地方"
    return "其他"


def sort_key(key):
    m = re.match(r"CCTV(\d+)", key)
    return (int(m.group(1)) if m else 999, len(key), key)


def extinf(ch, group, name=None):
    name = name or ch["name"]
    logo = ' tvg-logo="%s"' % ch["logo"] if ch.get("logo") else ""
    return '#EXTINF:-1 tvg-id="%s" tvg-name="%s"%s group-title="%s",%s\n%s\n' % (
        name, name, logo, group, name, ch["url"])


def header():
    return '#EXTM3U x-tvg-url="%s" url-tvg="%s"\n' % (EPG, EPG)


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def rank(ch):
    # 速度越快越靠前；速度相同时延迟低的靠前
    return (-(ch.get("speed") or 0), ch.get("latency") or 99999)


def stamp_entry(stamp, candidates):
    """像 iptv-api 那样：第一条是「🕘️更新时间」分组，频道名就是更新时间，地址用一条能播的线路。"""
    if not candidates:
        return ""
    c = candidates[0]
    return extinf(dict(c, logo=c.get("logo", "")), "🕘️更新时间", stamp)


def build_best(channels, stamp=""):
    """整合测速源：所有列表合并，同一频道按测速排序取前 3 条。返回 (m3u, ok-only m3u, 频道摘要)。"""
    ok, unk, seen_url = {}, {}, set()
    for ch in channels:
        key = norm_name(ch["name"])
        if (key, ch["url"]) in seen_url:  # 同一频道同一地址只算一次
            continue
        seen_url.add((key, ch["url"]))
        if ch["status"] == "ok":
            ok.setdefault(key, []).append(ch)
        elif ch["status"] == "unknown":
            unk.setdefault(key, []).append(ch)
    order = {"央视": 0, "卫视": 1, "地方": 2, "其他": 3}
    groups = {k: group_of(k, v[0].get("group")) for k, v in ok.items()}
    keys = sorted(ok, key=lambda k: (order[groups[k]], sort_key(k)))
    body, summary = [], []
    for k in keys:
        lines = sorted(ok[k], key=rank)[:MAX_LINES_PER_NAME]
        logo = next((c["logo"] for c in ok[k] if c.get("logo")), "")
        for c in lines:
            body.append(extinf(dict(c, logo=logo), groups[k], k))
        summary.append({"name": k, "group": groups[k], "lines": len(ok[k]),
                        "best_speed": lines[0].get("speed"), "best_latency": lines[0].get("latency"),
                        "resolution": next((c.get("resolution") for c in lines if c.get("resolution")), "")})
    first = []
    if keys:
        k0 = "CCTV1" if "CCTV1" in ok else keys[0]
        l0 = sorted(ok[k0], key=rank)[0]
        logo0 = next((c["logo"] for c in ok[k0] if c.get("logo")), "")
        first = [dict(l0, logo=logo0, name=k0)]
    ok_only = header() + (stamp_entry(stamp, first) if stamp else "") + "".join(body)
    tail = []
    for k in sorted(unk, key=sort_key):
        if k in ok:
            continue  # 已有可播线路的频道不再放未验证线路
        for c in unk[k][:MAX_LINES_PER_NAME]:
            tail.append(extinf(c, "未验证(海外测不通)", k))
    return ok_only + "".join(tail), ok_only, summary, len([k for k in unk if k not in ok])


def main():
    start = time.time()
    os.makedirs(OUT, exist_ok=True)
    with open(SOURCES, encoding="utf-8") as f:
        cfg = json.load(f)

    used, lists = set(), []
    for src in cfg.get("lists", []):
        slug = src.get("slug") or slugify(src["name"], used)
        entry = {"name": src["name"], "slug": slug, "url": src["url"], "kind": src.get("kind", "public"),
                 "error": None, "channels": []}
        try:
            data, _ = http_get(src["url"], timeout=30)
            entry["channels"] = parse_list(data.decode("utf-8", "ignore"))
            if not entry["channels"]:
                entry["error"] = "列表为空或格式无法识别"
        except (Dead, Unknown) as e:
            entry["error"] = "列表拉取失败：%s" % e
        except Exception as e:
            entry["error"] = "列表拉取失败：%s" % type(e).__name__
        print("[list] %s: %d 条 %s" % (src["name"], len(entry["channels"]), entry["error"] or ""), flush=True)
        lists.append(entry)
    own = cfg.get("own_streams", [])
    if own:
        lists.append({"name": "我的单个源", "slug": slugify("own-streams", used), "url": "", "kind": "own",
                      "error": None, "channels": [{"name": s["name"], "group": s.get("group", ""),
                                                   "logo": s.get("logo", ""), "url": s["url"]} for s in own]})

    bl = load_blacklist()
    blocked = []
    for l in lists:
        kept = []
        for ch in l["channels"]:
            why = blocked_reason(ch, bl)
            if why:
                blocked.append({"list": l["name"], "name": ch["name"], "url": ch["url"], "reason": why})
            else:
                kept.append(ch)
        l["blocked"] = len(l["channels"]) - len(kept)
        l["channels"] = kept
    print("[blacklist] 屏蔽 %d 条" % len(blocked), flush=True)

    urls = []
    for l in lists:
        for ch in l["channels"]:
            urls.append(ch["url"])
    uniq = list(dict.fromkeys(urls))
    print("[check] %d 个唯一地址，并发 %d" % (len(uniq), WORKERS), flush=True)
    results = {}
    deadline = start + TOTAL_CAP
    ex = cf.ThreadPoolExecutor(max_workers=WORKERS)
    futs = {ex.submit(check_stream, u): u for u in uniq}
    try:
        for fut in cf.as_completed(futs, timeout=max(1, deadline - time.time())):
            results[futs[fut]] = fut.result()
    except cf.TimeoutError:
        print("[check] 到达总时长上限，剩余地址记为未验证", flush=True)
    ex.shutdown(wait=False, cancel_futures=True)
    for u in uniq:
        results.setdefault(u, {"status": "unknown", "note": "本次未来得及检测"})

    stamp = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    all_channels, status_lists = [], []
    for l in lists:
        counts = {"ok": 0, "unknown": 0, "dead": 0}
        chs = []
        for ch in l["channels"]:
            r = results[ch["url"]]
            c = dict(ch, **r)
            counts[c["status"]] += 1
            chs.append(c)
        all_channels.extend(chs)
        keep = [c for c in chs if c["status"] != "dead"]
        okc = [c for c in keep if c["status"] == "ok"]
        body = header() + stamp_entry(stamp, okc) + "".join(extinf(c, c.get("group") or group_of(norm_name(c["name"]))) for c in keep)
        write(os.path.join(OUT, l["slug"] + ".m3u"), body)
        status_lists.append({"name": l["name"], "slug": l["slug"], "url": l["url"], "kind": l["kind"],
                             "error": l["error"], "total": len(chs), "counts": counts, "blocked": l.get("blocked", 0),
                             "streams": [{k: c.get(k) for k in ("name", "url", "status", "speed", "latency", "resolution", "note")
                                          if c.get(k) not in (None, "")} for c in chs]})

    best, ok_only, summary, n_unk = build_best(all_channels, stamp)
    write(os.path.join(OUT, "best.m3u"), best)
    write(os.path.join(OUT, "ok-only.m3u"), ok_only)
    n_ok = len(summary)

    status = {
        "updated": stamp,
        "timezone": "Asia/Shanghai",
        "seconds": int(time.time() - start),
        "unique_streams": len(uniq),
        "merged_channels": n_ok,
        "unverified_channels": n_unk,
        "speed_note": "速度在 GitHub 海外服务器上测得（KB/s），反映海外网速，不代表家里网络",
        "best": summary,
        "blocked_total": len(blocked),
        "blocked": blocked,
        "totals": {s: sum(1 for r in results.values() if r["status"] == s) for s in ("ok", "unknown", "dead")},
        "lists": status_lists,
    }
    write(os.path.join(OUT, "status.json"), json.dumps(status, ensure_ascii=False, indent=1))
    print("[done] %ds ok=%d unknown=%d dead=%d 整合频道=%d 屏蔽=%d" % (
        status["seconds"], status["totals"]["ok"], status["totals"]["unknown"], status["totals"]["dead"], n_ok, len(blocked)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
