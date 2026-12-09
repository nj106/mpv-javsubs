#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
javsubs-cli —— 批量下载文件夹内视频对应的中文字幕（srt）

单文件、只用标准库，不依赖 mpv / ffmpeg。
字幕源：迅雷字幕公开接口 + SubtitleCat / JAV字幕 / 爱译网 网页解析（迅雷与 SubtitleCat 与 mpv 脚本同一套逻辑）。

来源 / 致谢：
    PotPlayer 插件 PotplayerJavChineseSubs_subtitlecat（MIT）
    https://github.com/736368217/PotplayerJavChineseSubs_subtitlecat
    Copyright (c) 2024 Exhen & Contributors
    番号识别 / 标题清理 / 源站解析规则来自上游；本文件为其 CLI 重写版。

用法示例：
    python javsubs_cli.py "D:\\videos"
    python javsubs_cli.py "D:\\videos" -r --overwrite --jobs 6
    python javsubs_cli.py "D:\\videos" --dry-run -v
"""
from __future__ import annotations

import argparse
import base64
import http.cookiejar
import io
import json
import os
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

# ----------------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------------
VERSION = "1.0"

XUNLEI_API = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
SUBCAT_BASE = "https://www.subtitlecat.com"
JAVZIMU_BASE = "https://javzimu.com"
AIYI1_BASE = "https://www.aiyi1.com"
AVSUB_BASE = "https://www.avsubtitles.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".mov", ".ts", ".m2ts",
    ".rmvb", ".mpg", ".mpeg", ".m4v", ".vob", ".asf", ".ogv", ".divx", ".3gp",
    ".rm", ".f4v", ".mts",
}

QUALITY_TAGS = [
    "_4k", "_2k", "_8k", "_2160p", "_1080p", "_720p", "_480p", "_360p",
    "_hd", "_fhd", "_uhd", "_sd", "_hq", "_60fps",
    "-4k", "-2k", "-8k", "-2160p", "-1080p", "-720p", "-480p", "-360p",
    "-hd", "-fhd", "-uhd", "-sd", "-hq",
]

# 打分权重（与 mpv 脚本保持一致）
W_CODE, W_ZH_CN, W_ZH_TW, W_OTHER = 60, 40, 32, 12
W_LANG_EXPLICIT, W_DUR_EXACT, W_DUR_NEAR, W_DUR_OK, W_ASS, PEN_DUR_FAR = 6, 70, 45, 15, 3, -25
W_JA = 42  # 日语候选分（译简中后用；2026-12-04 机主定，高于简中 40）


def _init_console():
    """
    固定输出编码，避免打包成 exe 后中文乱码：
      - 直接在控制台里跑：跟随控制台的代码页（Windows 中文系统是 cp936）
      - 输出被重定向/管道：用 UTF-8（终端、编辑器、管道工具通常按 UTF-8 解析）
    """
    enc = "utf-8"
    if os.name == "nt":
        try:
            import ctypes
            if sys.stdout.isatty():
                cp = ctypes.windll.kernel32.GetConsoleOutputCP()
                if cp and cp != 65001:
                    enc = f"cp{cp}"
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding=enc, errors="replace")
        except Exception:
            pass


def log(msg, level=0, opt=None):
    """level: 0=总是, 1=详细, 2=调试"""
    if opt is not None and level > opt.verbose:
        return
    print(msg, flush=True)


# ----------------------------------------------------------------------------
# 标题清理 / 番号提取（与 mpv 脚本同一套规则）
# ----------------------------------------------------------------------------
def strip_brackets(s: str) -> str:
    for a, b in (("[", "]"), ("【", "】"), ("(", ")"), ("（", "）")):
        guard = 0
        while guard < 50:
            guard += 1
            i = s.find(a)
            if i < 0:
                break
            j = s.find(b, i + 1)
            if j < 0:
                break
            s = s[:i] + " " + s[j + len(b):]
    return s


def strip_quality(s: str) -> str:
    changed = True
    while changed:
        changed = False
        low = s.lower()
        for t in QUALITY_TAGS:
            if len(s) > len(t) and low.endswith(t):
                s = s[:-len(t)]
                changed = True
                break
    return s


# ---- mdc 式词表剥离：站点词 / 垃圾词 / 分集后缀（独立词元才剥）----
SITE_WORDS = [
    "CARIBBEANCOM", "CARIB", "1PONDO", "1PON", "PACOPACOMAMA", "PACO",
    "10MUSUME", "KIN8TENGOKU", "TOKYO-HOT", "TOKYO_HOT", "TOKYO HOT", "THZU",
]
GARBAGE_WORDS = [
    "2160P", "1440P", "1080P", "1080I", "720P", "576P", "540P", "480P", "360P",
    "4K", "8K", "2K", "FHD", "UHD", "HD", "SD", "HQ", "60FPS",
    "X264", "X265", "H264", "H265", "HEVC", "AVC", "BLURAY", "BDRIP", "DVDRIP",
    "WEBDL", "WEB-DL", "AAC", "RESTORED", "WATERMARK", "WM", "UNCENSORED", "UMR",
    "水印", "破解", "流出", "中字", "字幕", "高清", "无码", "有码",
]
_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z][A-Za-z0-9]*)?\.(?:com|cc|net|org|info|me|tv|xyz|top|vip|la|site|online|club|pro)(?![A-Za-z0-9])",
    re.I)


def _strip_words(s: str, words) -> str:
    for w in words:
        s = re.sub(r"(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])", " ", s, flags=re.I)
    return s


def strip_parts(s: str) -> str:
    """剥分集与版本后缀：-CD1 / Part2 / E02 / -C / -UC / -U / ch（mdc part 规则）"""
    s = re.sub(r"(?i)[-_. ](?:cd|part|hd|ep|episode)[-_ ]?\d+", " ", s)
    s = re.sub(r"(?i)(?<=\d)(?:2160|1440|1080|720|576|540|480|360)[pi](?![A-Za-z0-9])", " ", s)
    s = re.sub(r"(?i)[-_. ]e\d{1,4}(?=[-_. ]|$)", " ", s)
    s = re.sub(r"(?i)[-_](?:uc|u|c|ch)(?=[-_. ]|$)", " ", s)
    s = re.sub(r"(?i)(?<=\d)ch(?=[-_. ]|$)", " ", s)
    return s


def _strip_zero_pad(num: str) -> str:
    """零填充号码归一：00123/0123 → 123；001 保持（mdc studio00 规则的推广）"""
    while len(num) > 3 and num.startswith("0"):
        num = num[1:]
    return num


def extract_code(s: str):
    """从标题里抽番号（mdc JAVParser 思路：专用格式在前，通用正则兜底）：
    FC2PPV-4542868 / FC2-4542868 → FC2-PPV-4542868；日期番号 041925_001 → 原样；
    259LUXU-1234 前缀带 3 位数字保留；SSNI_497 / SSNI.497 → SSNI-497；
    ABC00123 → ABC-123（去零填充）；Tokyo-Hot n1234 → N1234"""
    up = s.upper()
    m = re.search(r"(?<![A-Z0-9])FC2[-_ ]?(?:PPV)?[-_ ]?(\d{5,10})(?![0-9])", up)
    if m:
        num = m.group(1)
        while len(num) > 5 and num.startswith("0"):
            num = num[1:]
        return f"FC2-PPV-{num}"
    m = re.search(r"(?<![0-9])(\d{6})[-_](\d{2,4})(?![0-9])", up)
    if m:
        return m.group(0)
    m = re.search(r"(?<![A-Z0-9])KIN8(?:TENGOKU)?[-_ ]?(\d{3,5})(?![0-9])", up)
    if m:
        return f"KIN8-{m.group(1)}"
    m = re.search(r"(?<![A-Z0-9])(?:TOKYO[-_ ]?HOT[-_ ]?)?(CZ|GEDO|RED|SE|K|N)[-_ ]?(\d{2,4})(?![0-9])", up)
    if m:
        pre, num = m.group(1), m.group(2)
        return f"{pre}{num}" if pre in ("K", "N") else f"{pre}-{num}"
    m = re.search(r"(?<![A-Z0-9])((?:\d{3})?[A-Z]{2,}(?:-[A-Z]{2,})*)[-_. ]?(\d{2,7})(?![0-9])(?![A-Z][0-9])", up)
    if m:
        return f"{m.group(1)}-{_strip_zero_pad(m.group(2))}"
    m = re.search(r"([A-Z]{2,})[-_. ]?(\d{2,7})", up)
    if m:
        return f"{m.group(1)}-{_strip_zero_pad(m.group(2))}"
    return None


def clean_title(name: str) -> str:
    """
    复刻 mpv 脚本的 CleanTitle：
    去扩展名 → 去括号内容 → 去站点前缀(xxx.com@) → 去画质标签 → 抽番号
    顺序很重要：必须先去掉站点前缀，否则 hhd800.com@ABP-123 会被当成 HHD-800
    """
    s = name
    stem, ext = os.path.splitext(s)
    if ext.lower() in VIDEO_EXTS:
        s = stem
    s = strip_brackets(s)
    if "@" in s:
        s = s.split("@", 1)[1]
    s = _DOMAIN_RE.sub(" ", s)
    s = _strip_words(s, SITE_WORDS)
    s = _strip_words(s, GARBAGE_WORDS)
    s = strip_parts(s)
    s = strip_quality(s)
    s = re.sub(r"[_\-.]+$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return extract_code(s) or s


def norm_code(code: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", (code or "").upper())


# ----------------------------------------------------------------------------
# 时长探测（MP4 / MKV / AVI），用于判断字幕与视频是否对得上
# ----------------------------------------------------------------------------
def _mp4_duration(f):
    size = os.fstat(f.fileno()).st_size

    def boxes(start, end):
        pos = start
        while pos + 8 <= end:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                return
            bsize = int.from_bytes(hdr[:4], "big")
            typ = hdr[4:8]
            hlen = 8
            if bsize == 1:
                bsize = int.from_bytes(f.read(8), "big")
                hlen = 16
            elif bsize == 0:
                bsize = end - pos
            if bsize < hlen:
                return
            yield typ, pos + hlen, pos + bsize
            pos += bsize

    for typ, s, e in boxes(0, size):
        if typ == b"moov":
            for t2, s2, e2 in boxes(s, e):
                if t2 == b"mvhd":
                    f.seek(s2)
                    ver = f.read(1)[0]
                    f.read(3)
                    if ver == 1:
                        f.read(16)
                        ts, dur = struct.unpack(">IQ", f.read(12))
                    else:
                        f.read(8)
                        ts, dur = struct.unpack(">II", f.read(8))
                    if ts:
                        return dur / ts
            return None
    return None


def _ebml_id(buf, p):
    """EBML 元素 ID 是变长（1~4 字节），带长度标记位。"""
    if p >= len(buf):
        return None, p
    b = buf[p]
    for n, mask in ((1, 0x80), (2, 0x40), (3, 0x20), (4, 0x10)):
        if b & mask:
            return buf[p:p + n], p + n
    return None, p


def _ebml_size(buf, p):
    """EBML 数据长度是变长整数，首字节的高位标记 1 的位置决定字节数。"""
    if p >= len(buf):
        return None, p
    b = buf[p]
    mask, n = 0x80, 1
    while n <= 8 and not (b & mask):
        mask >>= 1
        n += 1
    if n > 8:
        return None, p
    val = b & (mask - 1)
    for i in range(1, n):
        if p + i >= len(buf):
            return None, p
        val = (val << 8) | buf[p + i]
    return val, p + n


def _parse_mkv_info(data: bytes, i: int):
    """尝试把偏移 i 处的 Info 元素解析出时长，失败返回 None。"""
    eid, p = _ebml_id(data, i)
    if eid != b"\x15\x49\xa9\x66":
        return None
    size, p = _ebml_size(data, p)
    if size is None or size <= 0 or p + size > len(data):
        return None
    end = p + size

    scale, duration = None, None
    while p < end:
        eid, p2 = _ebml_id(data, p)
        if not eid:
            return None
        esize, p3 = _ebml_size(data, p2)
        if esize is None or p3 + esize > end:
            return None
        val = data[p3:p3 + esize]
        if eid == b"\x2a\xd7\xb1":       # TimecodeScale（纳秒）
            scale = int.from_bytes(val, "big")
        elif eid == b"\x44\x89":          # Duration（浮点，单位 scale）
            if esize == 4:
                duration = struct.unpack(">f", val)[0]
            elif esize == 8:
                duration = struct.unpack(">d", val)[0]
        p = p3 + esize

    if duration and scale:
        return duration * scale / 1e9
    return None


def _mkv_duration(f):
    """
    找 Segment > Info 读时长。
    注意：SeekHead 里也存在同样的 15 49 A9 66 字节序列（作为索引目标），
    所以不能只取第一个命中，要逐个尝试直到解析成功。
    """
    # Info 元素位于 Segment 开头（SeekHead 之后），只读文件头 64MB；
    # 整文件 read() 会把数 GB 的视频读进内存，曾多次把宿主机逼进 swap 并触发 OOM。
    f.seek(0)
    data = f.read(64 * 1024 * 1024)
    start = 0
    while True:
        i = data.find(b"\x15\x49\xa9\x66", start)
        if i < 0:
            return None
        start = i + 4
        dur = _parse_mkv_info(data, i)
        if dur:
            return dur


def _avi_duration(f):
    f.seek(0)
    head = f.read(12)
    if b"AVI" not in head:
        return None
    f.seek(0)
    data = f.read(4096)
    i = data.find(b"avih")
    if i < 0:
        return None
    try:
        usec, = struct.unpack("<I", data[i + 8:i + 12])
        frames, = struct.unpack("<I", data[i + 24:i + 28])
        if usec and frames:
            return usec * frames / 1e6
    except Exception:
        pass
    return None


def probe_duration(path: str):
    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, "rb") as f:
            if ext in (".mp4", ".mov", ".m4v", ".3gp", ".f4v"):
                return _mp4_duration(f)
            if ext in (".mkv", ".webm", ".mka"):
                return _mkv_duration(f)
            if ext in (".avi", ".divx"):
                return _avi_duration(f)
    except Exception:
        return None
    return None


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
def _normalize_url(url: str) -> str:
    """百分号编码 URL 路径/查询中的空格与非 ASCII 字符（保留已有 %XX 不重复编码）。
    SubtitleCat 等站点的字幕直链含裸空格与日文文件名，不编码会被 http.client 拒绝。"""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=~")
    query = urllib.parse.quote(parts.query, safe="=&%+")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


class Http:
    def __init__(self, timeout=40, proxy=None):
        self.jar = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar)]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if not os.environ.get("HTTP_PROXY") and not os.environ.get("HTTPS_PROXY") \
                and not os.environ.get("http_proxy") and not os.environ.get("https_proxy"):
            handlers.append(urllib.request.ProxyHandler({}))
        self.opener = urllib.request.build_opener(*handlers)
        self.timeout = timeout

    def get(self, url: str, referer=None, headers=None):
        req = urllib.request.Request(_normalize_url(url), headers={
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept": "*/*",
        })
        if referer:
            req.add_header("Referer", referer)
        if headers:
            for k, v in headers.items():
                req.add_header(k, v)
        last = None
        for attempt, wait in enumerate((0, 5, 15)):
            if wait:
                time.sleep(wait)
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    return r.read()
            except Exception as e:
                last = e
                code = getattr(e, "code", None)
                if code is not None and code not in (429, 500, 502, 503, 504):
                    raise
        raise last

    def post_json(self, url: str, payload, referer=None, headers=None, timeout=None):
        hdrs = {
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept": "*/*",
            "Content-Type": "application/json",
        }
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            _normalize_url(url),
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        if referer:
            req.add_header("Referer", referer)
            req.add_header("Origin", referer.rstrip("/"))
        with self.opener.open(req, timeout=timeout or self.timeout) as r:
            return r.read()


# ----------------------------------------------------------------------------
# 字幕源
# ----------------------------------------------------------------------------
def xunlei_search(http: Http, query: str):
    url = f"{XUNLEI_API}?gcid=&cid=&name={urllib.parse.quote(query)}"
    try:
        data = json.loads(http.get(url).decode("utf-8", "replace"))
    except Exception as e:
        return [], f"迅雷请求失败: {e}"
    items, seen = [], set()
    for it in data.get("data") or []:
        u = it.get("url")
        if not u or not u.startswith("http"):
            continue
        key = it.get("cid") or u
        if key in seen:
            continue
        seen.add(key)
        ext = (it.get("ext") or "srt").lower()
        if ext == "ssa":
            ext = "ass"
        if ext not in ("srt", "ass"):
            continue
        langs = it.get("languages") or []
        langnote = "/".join(langs) if isinstance(langs, list) else str(langs)
        dur = it.get("duration") or 0
        items.append({
            "source": "迅雷",
            "name": (it.get("name") or query).strip() or query,
            "lang": "zh-TW" if "繁" in langnote else "zh-CN",
            "lang_explicit": ("简" in langnote or "繁" in langnote),
            "ext": ext,
            "url": u,
            "duration": dur / 1000.0 if dur else None,
            "referer": None,
        })
    return items, None


def _subcat_href_lang(href: str):
    stem = href.rsplit("/", 1)[-1]
    stem = re.sub(r"\.[a-z]+$", "", stem)
    m = re.search(r"-([a-z]{2}-[A-Z]{2})$", stem) or re.search(r"-([a-z]{2,3})$", stem)
    return m.group(1) if m else None


def subtitlecat_search(http: Http, query: str, prefer_langs, probe_limit=6):
    """返回 (items, err)。抓搜索结果页 → 并发探测详情页拿中文链接。"""
    html = None
    last_e = None
    for attempt in range(3):
        if attempt:
            time.sleep(20)
        try:
            html = http.get(f"{SUBCAT_BASE}/index.php?search={urllib.parse.quote(query)}").decode(
                "utf-8", "replace")
            break
        except Exception as e:
            last_e = e
    if html is None:
        return [], f"SubtitleCat 请求失败: {last_e}"

    entries, seen = [], set()
    for m in re.finditer(r'href="([^"]*subs/[^"]*)"', html):
        href = re.sub(r"^https?://[^/]+/", "", m.group(1)).lstrip("/")
        if not href.endswith(".html") or href in seen:
            continue
        seen.add(href)
        gt = html.find(">", m.end())
        close = html.find("</a>", gt) if gt >= 0 else -1
        if close < 0:
            continue
        title = re.sub(r"<[^>]*>", "", html[gt + 1:close]).strip()
        if not title:
            continue
        row = html[close:html.find("</tr>", close) if html.find("</tr>", close) > 0 else close + 1500]
        lm = re.search(r'Languages</span><span class="sub-table__metric-value">(\d+)', row)
        entries.append({"path": href, "title": title,
                        "langs": int(lm.group(1)) if lm else 0})

    if not entries:
        time.sleep(10)
        try:
            html = http.get(f"{SUBCAT_BASE}/index.php?search={urllib.parse.quote(query)}").decode(
                "utf-8", "replace")
        except Exception as e:
            return [], f"SubtitleCat 请求失败: {e}"
        for m in re.finditer(r'href="([^"]*subs/[^"]*)"', html):
            href = re.sub(r"^https?://[^/]+/", "", m.group(1)).lstrip("/")
            if not href.endswith(".html") or href in seen:
                continue
            seen.add(href)
            gt = html.find(">", m.end())
            close = html.find("</a>", gt) if gt >= 0 else -1
            if close < 0:
                continue
            title = re.sub(r"<[^>]*>", "", html[gt + 1:close]).strip()
            if not title:
                continue
            row = html[close:html.find("</tr>", close) if html.find("</tr>", close) > 0 else close + 1500]
            lm = re.search(r'Languages</span><span class="sub-table__metric-value">(\d+)', row)
            entries.append({"path": href, "title": title,
                            "langs": int(lm.group(1)) if lm else 0})
    if not entries:
        return [], "SubtitleCat 搜索页无结果条目（疑似限流/拦截页）"

    want = norm_code(extract_code(query) or query)
    entries.sort(key=lambda e: (want not in norm_code(e["title"]), -e["langs"]))

    def _probe():
        got = []
        for e in entries[:probe_limit]:
            detail = None
            for _attempt in range(2):
                try:
                    detail = http.get(f"{SUBCAT_BASE}/{e['path']}").decode("utf-8", "replace")
                    break
                except Exception:
                    time.sleep(5)
            if detail is None:
                continue
            found = {}
            for m in re.finditer(r'href="(/subs/[^"]+\.(?:srt|ass|ssa))"', detail):
                href = m.group(1)
                lang = _subcat_href_lang(href) or "und"
                found.setdefault(lang, href)
            pick = next((l for l in prefer_langs if l in found), None)
            if not pick:
                continue
            got.append({
                "source": "SubtitleCat",
                "name": e["title"],
                "lang": pick,
                "lang_explicit": True,
                "ext": found[pick].rsplit(".", 1)[-1].lower(),
                "url": SUBCAT_BASE + found[pick],
                "duration": None,
                "referer": SUBCAT_BASE,
            })
        return got

    items = _probe()
    if not items:
        time.sleep(15)
        items = _probe()
    if not items:
        return [], "SubtitleCat 详情页探测均未拿到中文链接（疑似限流）"
    return items, None


# ----------------------------------------------------------------------------
# JAV字幕（javzimu.com）
# ----------------------------------------------------------------------------
_JAVZIMU_VERIFY = threading.Event()  # Turnstile 或多次验证失败后本进程内熔断
_JAVZIMU_LOCK = threading.RLock()    # 串行化验证码/token 求解；RLock 供 token 重试持锁时 pace 重入
_JAVZIMU_QUOTA = {"remaining": 0}    # 验证通过后服务端按出口 IP 给的搜索配额
_JAVZIMU_FAILS = {"n": 0}            # 连续验证失败次数，达 2 次熔断
_JAVZIMU_MIN_INTERVAL = 6.5          # 搜索最小间隔秒（站点限流 10 次/分，留余量）
_JAVZIMU_LAST = {"t": 0.0}           # 上次搜索时刻（monotonic）
# 站点按出口 IP 行为升级验证：短时多次验证码求解会触发 Turnstile 升级（2026-12-03 实测），
# 故求解限速限次；遇 Turnstile/封锁后跨扫描冷却 6 小时，让 IP 降级回图片验证码档。
_JAVZIMU_SOLVE_MIN_INTERVAL = 120    # 两次验证码求解最小间隔秒
_JAVZIMU_MAX_SOLVES = 6              # 单次扫描最多求解次数（配额约 5 次/解锁，整轮 24+ 搜索需多次解锁）
_JAVZIMU_SOLVES = {"n": 0, "last": 0.0}
_JAVZIMU_COOLDOWN_S = 6 * 3600
_JAVZIMU_STATE_FILE = os.path.join(
    os.environ.get("STATE_DIR", "/state"), "javzimu_cooldown.json")


def _javzimu_cooldown_until():
    try:
        with open(_JAVZIMU_STATE_FILE, encoding="utf-8") as f:
            return float(json.load(f).get("cooldown_until") or 0)
    except Exception:
        return 0.0


def _javzimu_set_cooldown(seconds=None):
    _JAVZIMU_VERIFY.set()
    try:
        os.makedirs(os.path.dirname(_JAVZIMU_STATE_FILE), exist_ok=True)
        with open(_JAVZIMU_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"cooldown_until": time.time() + (seconds or _JAVZIMU_COOLDOWN_S)}, f)
    except Exception:
        pass


def _guess_lang(text):
    """从文件名/语种字段猜语言，返回 (lang, explicit)；猜不出默认简体、非显式。"""
    low = (text or "").lower()
    if any(m in low for m in ("繁体", "繁中", "繁", "traditional", "zh-tw", "cht")):
        return "zh-TW", True
    if any(m in low for m in ("简体", "双语", "简中", "简", "simplified", "zh-cn", "chs")):
        return "zh-CN", True
    return "zh-CN", False


def _javzimu_gate(data):
    """识别搜索响应的人机门：'captcha'（SVG 图片验证码，可自动过）/
    'turnstile'（令牌验证，无法自动过）/ None。"""
    if not isinstance(data, dict):
        return None
    if data.get("captcha_blocked"):
        return "turnstile"
    if data.get("captcha_required"):
        return "captcha"
    if data.get("turnstile_required"):
        return "turnstile"
    blob = " ".join(str(data.get(k) or "") for k in ("code", "error", "result")).lower()
    if "captcha" in blob or "验证码" in blob:
        return "captcha"
    if any(k in blob for k in ("turnstile", "verification", "人机验证")):
        return "turnstile"
    return None


def parse_javzimu_captcha(svg_text):
    """从验证码 SVG 提取答案：<text> 字符按 x 坐标排序拼接（字符在 SVG 里是明文）。"""
    pairs = re.findall(r'<text[^>]*\bx="([\d.]+)"[^>]*>([^<]+)</text>', svg_text or "")
    pairs.sort(key=lambda p: float(p[0]))
    return "".join(t.strip() for _, t in pairs)


def parse_javzimu_search(data, query):
    """解析 javzimu 搜索 JSON → (items, err)。纯解析，不碰熔断状态。"""
    gate = _javzimu_gate(data)
    if gate == "captcha":
        return [], "JAV字幕 需要验证码"
    if gate == "turnstile":
        return [], "JAV字幕 需要人机验证"
    want = norm_code(extract_code(query) or query)
    items = []
    for it in (data or {}).get("data") or []:
        if not isinstance(it, dict):
            continue
        name = (it.get("name") or "").strip()
        cid = it.get("cid")
        if not name or cid in (None, ""):
            continue
        if want and want not in norm_code(name):
            continue
        ext = (it.get("ext") or "srt").lower().lstrip(".")
        if ext == "ssa":
            ext = "ass"
        if ext not in ("srt", "ass"):
            continue
        params = {"cid": cid, "ext": it.get("ext") or ext, "name": name}
        if it.get("_ts") not in (None, ""):
            params["_ts"] = it["_ts"]
        if it.get("_sig") not in (None, ""):
            params["_sig"] = it["_sig"]
        langs = it.get("languages") or []
        langnote = "/".join(langs) if isinstance(langs, list) else str(langs)
        lang, explicit = _guess_lang(langnote or name)
        dur = it.get("duration")
        items.append({
            "source": "JAV字幕",
            "name": name,
            "lang": lang,
            "lang_explicit": explicit,
            "ext": ext,
            "url": f"{JAVZIMU_BASE}/api/download?" + urllib.parse.urlencode(params),
            "duration": dur / 1000.0 if isinstance(dur, (int, float)) and dur else None,
            "referer": JAVZIMU_BASE + "/",
        })
    return items, None


def _javzimu_pace(browser=False):
    """搜索节流：与上次搜索间隔不足则等待。浏览器模式 60 秒（站点按窗口给
    浏览器配额，突发会触发 Turnstile 档）；Python 模式 _JAVZIMU_MIN_INTERVAL。"""
    interval = 60.0 if browser else _JAVZIMU_MIN_INTERVAL
    with _JAVZIMU_LOCK:
        wait = interval - (time.monotonic() - _JAVZIMU_LAST["t"])
        if wait > 0:
            time.sleep(wait)
        _JAVZIMU_LAST["t"] = time.monotonic()


def _javzimu_fetch(http, query, token=None):
    """单次搜索请求 → (data, err)。403 的 JSON 也读出来交给解析层。
    token 为 Turnstile token 时带 X-Turnstile-Token 头（与站点前端一致）。"""
    _javzimu_pace()
    url = f"{JAVZIMU_BASE}/api/search?name={urllib.parse.quote(query)}"
    headers = {"X-Turnstile-Token": token} if token else None
    try:
        raw = http.get(url, referer=JAVZIMU_BASE + "/", headers=headers)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return None, "JAV字幕 请求过频"
        try:
            return json.loads(e.read().decode("utf-8", "replace")), None
        except Exception:
            return None, f"JAV字幕 请求失败: {e}"
    except Exception as e:
        return None, f"JAV字幕 请求失败: {e}"
    try:
        return json.loads(raw.decode("utf-8", "replace")), None
    except Exception as e:
        return None, f"JAV字幕 请求失败: {e}"


# ----------------------------------------------------------------------------
# javzimu 浏览器模式（本地求解器的真实浏览器搜索）
# 站点按客户端指纹分级：Python 客户端被升到 Turnstile 档时，同一出口 IP
# 的真实浏览器搜索并不被门；合成页求解的 token 过不了其 siteverify
# （2026-12-03 NAS 实测）。故 Turnstile 档时改走求解器的 /javzimu_search：
# 真实浏览器页面内 fetch 搜索接口，被门时在真实页面解控件重试。
# 浏览器搜索成功后本轮扫描后续 javzimu 搜索全走浏览器模式。
# JAVZIMU_SOLVER_URL 未配置时整条路径关闭，行为与旧版一致（熔断冷却）。
# ----------------------------------------------------------------------------
_JAVZIMU_SOLVER_URL = os.environ.get("JAVZIMU_SOLVER_URL", "").rstrip("/")
_JAVZIMU_BROWSER_MODE = {"on": False}
_JAVZIMU_BROWSER_COOLDOWN_S = 3600  # 浏览器搜索仍被门后的冷却（实测封锁约 1–1.5 小时）


def _solver_get(url, timeout=20):
    """求解器请求 → (status, body_text)。局域网 http 直连；公网 https
    （求解器迁 OCI 后经 Caddy 密钥路径）须走代理，NAS 直连外网不通。"""
    if url.startswith("https://"):
        _px = (os.environ.get("JAVSUBS_PROXY") or os.environ.get("HTTPS_PROXY")
               or os.environ.get("HTTP_PROXY") or "")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": _px, "https": _px} if _px else {}))
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # 公网路径经 Cloudflare，默认 Python UA 会被 403（Error 1010 类），带浏览器 UA
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/126.0.0.0 Safari/537.36"})
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _javzimu_solver_search(query):
    """经求解器浏览器搜索 → (data, serr)。
    serr: None 成功 / solver_down 求解器不可达 / gated 仍被 Turnstile 门 /
    captcha 被图片验证码门 / rate 请求过频。"""
    if not _JAVZIMU_SOLVER_URL:
        return None, "solver_down"
    _javzimu_pace(browser=True)
    try:
        q = urllib.parse.urlencode({"name": query})
        status, body = _solver_get(f"{_JAVZIMU_SOLVER_URL}/javzimu_search?{q}", timeout=300)
        outer = json.loads(body)
        if status != 200 or not isinstance(outer, dict) or "body" not in outer:
            return None, "solver_down"
        if outer.get("status") == 429:
            return None, "rate"
        data = json.loads(outer["body"])
    except (TimeoutError, urllib.error.URLError) as e:
        # 求解器在忙（解控件慢）与连不上要分开：超时按被门处理（冷却 1 小时），
        # 连接拒绝等不可达才回落 6 小时
        if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
            return None, "gated"
        return None, "solver_down"
    except Exception:
        return None, "solver_down"
    gate = _javzimu_gate(data) if isinstance(data, dict) else None
    if gate == "turnstile":
        return None, "gated"
    if gate == "captcha":
        return None, "captcha"
    return data, None


def _javzimu_browser_search(query):
    """浏览器模式单次搜索 → (items, err)；err 为需要验证码时交回上层。"""
    with _JAVZIMU_LOCK:
        data, serr = _javzimu_solver_search(query)
        if serr == "solver_down":
            return [], "JAV字幕 求解器不可达"
        if serr == "gated":
            return [], "JAV字幕 配额等待"
        if serr == "rate":
            _javzimu_set_cooldown()
            return [], "JAV字幕 请求过频"
        if serr == "captcha":
            return [], "JAV字幕 需要验证码"
        items, perr = parse_javzimu_search(data, query)
        if perr == "JAV字幕 需要人机验证":
            return [], "JAV字幕 配额等待"
        if perr is None:
            _JAVZIMU_BROWSER_MODE["on"] = True
            _JAVZIMU_FAILS["n"] = 0
        return items, perr


def _javzimu_browser_flow(http, query):
    """Turnstile 档入口：浏览器搜索；被门时等 120 秒（配额窗口再生）重试一次，
    仍被门才冷却 1 小时；也被图片验证码门时先解验证码再重试。"""
    items, perr = _javzimu_browser_search(query)
    if perr == "JAV字幕 求解器不可达":
        # 标记浏览器已试过，Python 路径再撞 Turnstile 时直接冷却、不再回环
        _JAVZIMU_BROWSER_MODE["on"] = True
        return _javzimu_python_search(http, query)
    if perr == "JAV字幕 配额等待":
        time.sleep(120)
        items, perr = _javzimu_browser_search(query)
        if perr == "JAV字幕 配额等待":
            _javzimu_set_cooldown(_JAVZIMU_BROWSER_COOLDOWN_S)
            return [], "JAV字幕 需要人机验证"
        if perr != "JAV字幕 需要验证码":
            return items, perr
    if perr != "JAV字幕 需要验证码":
        return items, perr
    with _JAVZIMU_LOCK:
        if _JAVZIMU_VERIFY.is_set():
            return [], "JAV字幕 需要人机验证"
        if _JAVZIMU_QUOTA["remaining"] <= 0 and not _javzimu_solve_captcha(http):
            _JAVZIMU_FAILS["n"] += 1
            if _JAVZIMU_FAILS["n"] >= 2:
                _javzimu_set_cooldown()
            return [], "JAV字幕 验证码验证失败"
    return _javzimu_browser_search(query)


def _javzimu_solve_captcha(http):
    """取 SVG 验证码 → 解析答案 → 提交验证。成功则更新配额并返回 True。
    求解限速限次：短时多次求解会触发站点把该 IP 升级到 Turnstile。"""
    if _JAVZIMU_SOLVES["n"] >= _JAVZIMU_MAX_SOLVES:
        return False
    wait = _JAVZIMU_SOLVE_MIN_INTERVAL - (time.monotonic() - _JAVZIMU_SOLVES["last"])
    if _JAVZIMU_SOLVES["n"] > 0 and wait > 0:
        time.sleep(wait)
    _JAVZIMU_SOLVES["n"] += 1
    _JAVZIMU_SOLVES["last"] = time.monotonic()
    try:
        ch = json.loads(http.get(
            f"{JAVZIMU_BASE}/api/captcha/challenge", referer=JAVZIMU_BASE + "/"
        ).decode("utf-8", "replace"))
        img = ch.get("image") or ""
        svg = base64.b64decode(img.split(",", 1)[1]).decode("utf-8", "replace") if "," in img else ""
        answer = parse_javzimu_captcha(svg)
        if not ch.get("captchaId") or not answer:
            return False
        resp = json.loads(http.post_json(
            f"{JAVZIMU_BASE}/api/captcha/verify",
            {"captchaId": ch["captchaId"], "answer": answer},
            referer=JAVZIMU_BASE + "/",
        ).decode("utf-8", "replace"))
    except Exception:
        return False
    if resp.get("success"):
        _JAVZIMU_QUOTA["remaining"] = resp.get("remaining") or 5
        _JAVZIMU_FAILS["n"] = 0
        return True
    if resp.get("captcha_blocked"):
        _javzimu_set_cooldown()
    return False


def javzimu_search(http, query):
    items, err = _javzimu_search_once(http, query)
    # 日期番号（6 位日期-编号）再以下划线形搜一轮并合并：
    # 1pon/carib 系字幕常以下划线命名（如 080924_001），站点索引未必互通，
    # 连字符形有候选时下划线形也可能有更好的
    if err is None and re.fullmatch(r"\d{6}-\d+", query or ""):
        items2, err2 = _javzimu_search_once(http, query.replace("-", "_", 1))
        if err2 is None and items2:
            seen = {it["url"] for it in items}
            items = items + [it for it in items2 if it["url"] not in seen]
    return items, err


def _javzimu_search_once(http, query):
    if time.time() < _javzimu_cooldown_until():
        return [], "JAV字幕 冷却中"
    if _JAVZIMU_VERIFY.is_set():
        return [], "JAV字幕 需要人机验证"
    # 求解器已配置时浏览器优先：站点配额按出口 IP 计、Python 与浏览器共用，
    # Python 先耗配额会让浏览器一接手就被门（2026-12-03 实测）
    if _JAVZIMU_SOLVER_URL:
        return _javzimu_browser_flow(http, query)
    return _javzimu_python_search(http, query)


def _javzimu_python_search(http, query):
    data, err = _javzimu_fetch(http, query)
    if err:
        if err == "JAV字幕 请求过频":
            _javzimu_set_cooldown()
        return [], err
    items, perr = parse_javzimu_search(data, query)
    if perr == "JAV字幕 需要人机验证":
        if _JAVZIMU_SOLVER_URL and not _JAVZIMU_BROWSER_MODE["on"]:
            return _javzimu_browser_flow(http, query)
        _javzimu_set_cooldown(_JAVZIMU_BROWSER_COOLDOWN_S)
        return [], perr
    elif perr != "JAV字幕 需要验证码":
        if _JAVZIMU_QUOTA["remaining"] > 0:
            _JAVZIMU_QUOTA["remaining"] -= 1
        return items, perr
    # 图片验证码：串行求解后重试一次（验证状态按出口 IP 计，无需 Cookie）
    with _JAVZIMU_LOCK:
        if _JAVZIMU_VERIFY.is_set():
            return [], "JAV字幕 需要人机验证"
        if _JAVZIMU_QUOTA["remaining"] <= 0 and not _javzimu_solve_captcha(http):
            _JAVZIMU_FAILS["n"] += 1
            if _JAVZIMU_FAILS["n"] >= 2:
                _javzimu_set_cooldown()
            return [], "JAV字幕 验证码验证失败"
    data, err = _javzimu_fetch(http, query)
    if err:
        if err == "JAV字幕 请求过频":
            _javzimu_set_cooldown()
        return [], err
    items, perr = parse_javzimu_search(data, query)
    if perr == "JAV字幕 需要人机验证":
        if _JAVZIMU_SOLVER_URL and not _JAVZIMU_BROWSER_MODE["on"]:
            return _javzimu_browser_flow(http, query)
        _javzimu_set_cooldown(_JAVZIMU_BROWSER_COOLDOWN_S)
        return [], perr
    if perr is None and _JAVZIMU_QUOTA["remaining"] > 0:
        _JAVZIMU_QUOTA["remaining"] -= 1
    return items, perr


# ----------------------------------------------------------------------------
# 爱译网（aiyi1.com）
# ----------------------------------------------------------------------------
def _aiyi1_field(text, label):
    m = re.search(rf"{label}[：:]\s*([^<\n]+)", text or "")
    if not m:
        return ""
    # 列表摘录里多个字段空格相连（如「字幕格式：SRT 字幕语种：…」），截到下一个「标签：」之前
    return re.split(r"\s+(?=\S{2,8}[：:])", m.group(1))[0].strip()


def parse_aiyi1_list(html, query):
    """解析爱译网搜索列表页 → 条目 [{href, title, format, lang_text}]（已按番号过滤）。"""
    want = norm_code(extract_code(query) or query)
    entries = []
    chunks = re.split(r'<article[^>]*class="[^"]*default-post-list-item', html or "")[1:]
    if not chunks:  # 旧主题兜底
        chunks = (html or "").split('<div class="post-box">')[1:]
    for chunk in chunks:
        m = re.search(r'<h2[^>]*class="title"[^>]*>.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                      chunk, re.S)
        if not m:
            for am in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S):
                t = re.sub(r"<[^>]*>", "", am.group(2)).strip()
                if t and want and want in norm_code(t):
                    m = am
                    break
        if not m:
            continue
        href = m.group(1).strip()
        title = re.sub(r"<[^>]*>", "", m.group(2)).strip()
        if not href or not title:
            continue
        code_text = _aiyi1_field(chunk, "匹配视频")
        if want and want not in norm_code(title) and want not in norm_code(code_text):
            continue
        entries.append({
            "href": href,
            "title": title,
            "format": _aiyi1_field(chunk, "字幕格式"),
            "lang_text": _aiyi1_field(chunk, "字幕语种"),
        })
    return entries


def _parse_size(text):
    m = re.search(r"([\d.]+)\s*([KMG]?B)", text or "", re.I)
    if not m:
        return 0
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[m.group(2).upper()]
    try:
        return float(m.group(1)) * mult
    except ValueError:
        return 0


def parse_aiyi1_article(html):
    """解析爱译网文章页 → {url, size, name, format, lang_text, code}，无下载链接返回 None。"""
    html = html or ""
    m = re.search(r'<a[^>]+href="([^"]+)"[^>]*>\s*下载字幕\s*\|?\s*([^<]*)</a>', html)
    if m:
        url, size_text = m.group(1), m.group(2)
    else:
        m = re.search(r'<a[^>]+href="([^"]+\.(?:srt|ass|ssa))"[^>]*>', html, re.I)
        if not m:
            return None
        url, size_text = m.group(1), ""
    return {
        "url": url.strip(),
        "size": _parse_size(size_text),
        "name": _aiyi1_field(html, "文件名"),
        "format": _aiyi1_field(html, "字幕格式"),
        "lang_text": _aiyi1_field(html, "字幕语种"),
        "code": _aiyi1_field(html, "匹配视频"),
    }


def select_aiyi1_candidates(cands):
    """按大小降序，每种语言只留最大的一条。"""
    out, seen_lang = [], set()
    for c in sorted(cands, key=lambda x: -x.get("size", 0)):
        if c["lang"] in seen_lang:
            continue
        seen_lang.add(c["lang"])
        out.append(c)
    return out


def aiyi1_search(http, query):
    try:
        html = http.get(f"{AIYI1_BASE}/?s={urllib.parse.quote(query)}").decode(
            "utf-8", "replace")
    except Exception as e:
        return [], f"爱译 请求失败: {e}"
    want = norm_code(extract_code(query) or query)
    cands = []
    for e in parse_aiyi1_list(html, query)[:4]:  # 文章页最多抓 4 个
        try:
            page = http.get(e["href"], referer=AIYI1_BASE + "/").decode("utf-8", "replace")
        except Exception:
            continue
        art = parse_aiyi1_article(page)
        if not art or not art["url"].startswith("http"):
            continue
        if want and art["code"] and want not in norm_code(art["code"]):
            continue
        ext = art["url"].split("?")[0].rsplit(".", 1)[-1].lower()
        if ext not in ("srt", "ass", "ssa"):
            ext = (art["format"] or e["format"] or "srt").lower()
        if ext == "ssa":
            ext = "ass"
        if ext not in ("srt", "ass"):
            continue
        lang, explicit = _guess_lang(art["lang_text"] or e["lang_text"])
        cands.append({
            "source": "爱译",
            "name": art["name"] or e["title"],
            "lang": lang,
            "lang_explicit": explicit,
            "ext": ext,
            "url": art["url"],
            "duration": None,
            "referer": e["href"],
            "size": art["size"],
        })
    items = select_aiyi1_candidates(cands)
    for it in items:
        it.pop("size", None)
    return items, None


# ----------------------------------------------------------------------------
# AVSubtitles（avsubtitles.com，无需登录；下载是 ZIP，且要先访问 download_page
# 拿到 PHPSESSID 会话再请求 download_sub，否则 302 到 error_403）
# ----------------------------------------------------------------------------
_SIMPLIFIED_ONLY = set("这国个们时来对说过还进远运边达选连适么点为开关闭问间无万与东两严临举义乐习乡书买乱争于云亚产亲亿仅从仓价众优会伟传伤伦伪体余侠侣侦侧侨俭债倾偿储儿兑党兰关兴养兽内写军农冲决况冻净准凉减几凤凭凯击刘则刚创删么这里还给让认讲许论设访证评识诉诊词译诗诚话诞询该详语误请诸读课谁调谈谊谋谎谏谐谑谒谓谔谕谖谗谘谙谚谛谜谝谞谟谠谢谣谤谥谦谧谨谩谪谬谭谮谯谰谱谲谳谴谵谶贝贞负财贡责贤败账货质贩贪贫贬购贮贯贰贱贲贳贴贵贶贷贸费贺贻贼贽贾贿赀赁赂赃资赅赆赇赈赉赊赋赌赍赎赏赐赓赔赖赗赘赙赚赛赜赝赞赟赠赡赢赣")
_TRADITIONAL_ONLY = set("這國個們時來對說過還進遠運邊達選連適麼點為開關閉問間無萬與東兩嚴臨舉義樂習鄉書買亂爭於雲亞產親億僅從倉價眾優會偉傳傷倫偽體餘俠侶偵側僑儉債傾償儲兒兌黨蘭關興養獸內寫軍農衝決況凍淨準涼減幾鳳憑凱擊劉則剛創刪麼這裡還給讓認講許論設訪證評識訴診詞譯詩誠話誕詢該詳語誤請諸讀課誰調談誼謀謊諫諧謔謁謂諤諭諼讒諮諳諺諦謎諞諝謨讜謝謠謗謚謙謐謹謾謫謬譚譖譙讕譜譎讞譴譫讖貝貞負財貢責賢敗賬貨質販貪貧貶購貯貫貳賤賁賂賄賅資賈賊賑賒賓賜賞賠賢賣賤賦質賬賭賴賺賻購賽賾贄贅贈贊贍贏贓贖贛")


def _detect_zh_script(text):
    """按简/繁专有字计数判断中文脚本，默认简体。"""
    simp = sum(1 for c in text if c in _SIMPLIFIED_ONLY)
    trad = sum(1 for c in text if c in _TRADITIONAL_ONLY)
    return "zh-TW" if trad > simp else "zh-CN"


def parse_avsub_search(html, query):
    """搜索结果页 → 与番号匹配的电影页路径（最多 2 个）。"""
    paths = []
    for m in re.finditer(r'href="(/movie\d+/[^"]+)"', html):
        if m.group(1) not in paths:
            paths.append(m.group(1))
    want = norm_code(extract_code(query) or query)
    if want:
        matched = [p for p in paths if want in norm_code(p)]
        if matched:
            return matched[:2]
    return paths[:2]


def parse_avsub_movie(html, lang="zh"):
    """电影页 → 指定语种字幕详情页路径列表。"""
    out = []
    for m in re.finditer(r'href="(/movie\d+/[^"]+/subtitles/' + lang + r'/\d+)"', html):
        if m.group(1) not in out:
            out.append(m.group(1))
    return out


def _avsub_field(html, label):
    m = re.search(r'subtitles_content_label">' + re.escape(label) +
                  r'</div>\s*<div class="subtitles_content_value">(.*?)</div>',
                  html, re.S)
    if not m:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip()


def _parse_hms(text):
    m = re.search(r"(\d+):(\d{2}):(\d{2})", text or "")
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    m = re.search(r"(\d+):(\d{2})(?!\d)", text or "")
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None


def parse_avsub_detail(html):
    m = re.search(r'name="revid"\s+value="(\d+)"', html)
    m2 = re.search(r'name="subid"\s+value="(\d+)"', html)
    if not m or not m2:
        return None
    member = _avsub_field(html, "Archive content:")
    ext = member.rsplit(".", 1)[-1].lower() if "." in member else "srt"
    if ext == "ssa":
        ext = "ass"
    if ext not in ("srt", "ass"):
        ext = "srt"
    preview = ""
    i = html.find('subtitles_content_label">Preview:')
    if i >= 0:
        preview = re.sub(r"<[^>]+>", " ", html[i:i + 6000])
    return {
        "subid": m2.group(1),
        "revid": m.group(1),
        "name": _avsub_field(html, "Name:"),
        "ext": ext,
        "duration": _parse_hms(_avsub_field(html, "Duration:")),
        "preview": preview,
    }


def _av_cookie_value():
    """当前 AV cookie：优先 /state 里自动重登录存下的，其次环境变量 AV_COOKIE。"""
    try:
        with open(_AV_COOKIE_FILE, encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v
    except OSError:
        pass
    return _AV_COOKIE


def _av_headers():
    v = _av_cookie_value()
    return {"Cookie": v} if v else None


def _av_relogin(http):
    """AV 会话失效时用 AV_USER/AV_PASS 自动重登录（带 remember_me），
    新 cookie 存入 /state/av_cookie.txt。节流：每小时最多尝试一次。
    只记录成败，不记录任何 cookie/密码值。"""
    if not _AV_USER or not _AV_PASS:
        return False
    now = time.time()
    try:
        with open(_AV_LOGIN_STATE_FILE, encoding="utf-8") as f:
            last = float(json.load(f).get("last_attempt", 0))
    except Exception:
        last = 0
    if now - last < _AV_LOGIN_MIN_INTERVAL:
        return False
    try:
        os.makedirs(os.path.dirname(_AV_LOGIN_STATE_FILE), exist_ok=True)
        with open(_AV_LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"last_attempt": now}, f)
    except OSError:
        pass
    try:
        http.get(AVSUB_BASE + "/login.php")  # 初始 PHPSESSID 进 cookie jar
        data = urllib.parse.urlencode({
            "inputLogin": _AV_USER,
            "inputPassword": _AV_PASS,
            "redirect": "",
            "remember_me": "remember_me",
        }).encode("utf-8")
        req = urllib.request.Request(
            AVSUB_BASE + "/login_do.php", data=data, method="POST",
            headers={"User-Agent": UA,
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Referer": AVSUB_BASE + "/login.php"})
        with http.opener.open(req, timeout=http.timeout) as r:
            r.read()
        pairs = [f"{c.name}={c.value}" for c in http.jar
                 if c.domain.endswith("avsubtitles.com")]
        if not pairs:
            log("AVSubtitles 自动重登录失败：登录响应未下发 cookie")
            return False
        candidate = "; ".join(pairs)
        html = http.get(AVSUB_BASE + "/", headers={"Cookie": candidate})
        t = html.decode("utf-8", "replace") if isinstance(html, bytes) else str(html)
        if "logout" not in t.lower():
            log("AVSubtitles 自动重登录失败：新 cookie 未通过登录校验")
            return False
        os.makedirs(os.path.dirname(_AV_COOKIE_FILE), exist_ok=True)
        with open(_AV_COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(candidate)
        log("AVSubtitles 已自动重登录，新会话已保存")
        return True
    except Exception as e:
        log(f"AVSubtitles 自动重登录失败：{type(e).__name__}")
        return False


_SOURCE_ZH = {"Xunlei": "迅雷", "SubtitleCat": "字幕猫", "JAV字幕": "JAV字幕",
              "aiyi1": "aiyi1", "AVSubtitles": "AVSubtitles"}


def _version_label(cand, code):
    """推送用版本标签：如 whisperjav 版 / 「高质量机翻」版 / 日译中。"""
    if cand.get("translated") or cand.get("lang") == "ja":
        return "日译中"
    if cand.get("source") == "AVSubtitles":
        return "简中版" if cand.get("lang") == "zh-CN" else "繁中版"
    name = cand.get("name") or ""
    rest = name
    if code:
        i = norm_code(name).find(norm_code(code))
        if i >= 0:
            rest = name[i + len(code):] if name[i:i + len(code)].upper() == code.upper() else name
    rest = rest.strip(" .-_")
    if not rest:
        return "中文版"
    if any("\u4e00" <= c <= "\u9fff" for c in rest):
        return f"「{re.split(r'[，,、/ ]', rest)[0][:12]}」版"
    toks = rest.split(".")
    if len(toks) > 1 and toks[0].lower() in ("en", "zh", "cn", "tw", "chs", "cht"):
        toks = toks[1:]
    return ".".join(toks)[:24] + " 版"


def avsubtitles_search(http, query):
    try:
        html = http.get(
            f"{AVSUB_BASE}/search_results.php?search={urllib.parse.quote(query)}",
            headers=_av_headers()
        ).decode("utf-8", "replace")
    except Exception as e:
        return [], f"AVSubtitles 请求失败: {e}"
    cands = []
    for movie_path in parse_avsub_search(html, query):
        try:
            time.sleep(0.5)
            movie = http.get(AVSUB_BASE + movie_path,
                             referer=AVSUB_BASE + "/",
                             headers=_av_headers()).decode("utf-8", "replace")
        except Exception:
            continue
        detail_paths = [(p_, "zh") for p_ in parse_avsub_movie(movie, "zh")[:4]]
        detail_paths += [(p_, "ja") for p_ in parse_avsub_movie(movie, "ja")[:4]]
        for detail_path, dlang in detail_paths:
            try:
                time.sleep(0.5)
                detail_url = AVSUB_BASE + detail_path
                page = http.get(detail_url, referer=AVSUB_BASE + movie_path,
                                headers=_av_headers()).decode("utf-8", "replace")
            except Exception:
                continue
            d = parse_avsub_detail(page)
            if not d:
                continue
            pre_url = (f"{AVSUB_BASE}/download_page.php"
                       f"?subid={d['subid']}&revid={d['revid']}")
            cand = {
                "source": "AVSubtitles",
                "name": d["name"] or f"{query} - {dlang}",
                "lang": _detect_zh_script(d["preview"]) if dlang == "zh" else dlang,
                "lang_explicit": True,
                "ext": d["ext"],
                "url": (f"{AVSUB_BASE}/download_sub.php"
                        f"?subid={d['subid']}&revid={d['revid']}"),
                "pre_url": pre_url,
                "pre_referer": detail_url,
                "referer": pre_url,
                "duration": d["duration"],
            }
            if dlang != "zh":
                cand["translate"] = True
            cands.append(cand)
    return cands, None


def maybe_unzip(raw: bytes, default_ext: str):
    """下载内容若是 ZIP（AVSubtitles 等站），取出其中的字幕文件。"""
    if raw[:4] != b"PK\x03\x04":
        return raw, default_ext
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:
        return raw, default_ext
    members = [i for i in z.infolist() if not i.is_dir() and i.file_size <= 20 * 1024 * 1024]
    subs = [i for i in members
            if i.filename.rsplit(".", 1)[-1].lower() in ("srt", "ass", "ssa")]
    if not subs:
        return raw, default_ext
    subs.sort(key=lambda i: (i.filename.rsplit(".", 1)[-1].lower() != "srt",
                             -i.file_size))
    pick = subs[0]
    ext = pick.filename.rsplit(".", 1)[-1].lower()
    if ext == "ssa":
        ext = "ass"
    try:
        return z.read(pick.filename), ext
    except Exception:
        return raw, default_ext


# ----------------------------------------------------------------------------
# 日译中：主 OpenRouter 免费模型，备 Google 免费档 Gemini（均为 OpenAI 兼容端点）
# 机主 2026-12-09 定：主翻译用 OpenRouter 免费模型，备用继续用 Google 免费 API
# ----------------------------------------------------------------------------
_OR_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
_OR_API_BASE = os.environ.get("OPENROUTER_API_BASE", "https://openrouter.ai/api/v1").rstrip("/")
_OR_MODEL = os.environ.get("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")
_LLM_TIMEOUT = int(os.environ.get("TRANSLATE_TIMEOUT", "120"))
_GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY", "")
_GOOGLE_API_BASE = os.environ.get(
    "GOOGLE_API_BASE", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
_GOOGLE_TRANSLATE_MODEL = os.environ.get("GOOGLE_TRANSLATE_MODEL", "gemini-3.5-flash-lite")
_AV_COOKIE = os.environ.get("AV_COOKIE", "").strip()  # 登录 cookie，绕未注册下载限流
_AV_USER = os.environ.get("avsubtitles_USER", "").strip()  # AVSubtitles 账号（自动重登录用）
_AV_PASS = os.environ.get("avsubtitles_PASS", "")  # AVSubtitles 密码（自动重登录用）
_AV_COOKIE_FILE = os.path.join(os.environ.get("STATE_DIR", "/state"), "av_cookie.txt")
_AV_LOGIN_STATE_FILE = os.path.join(os.environ.get("STATE_DIR", "/state"), "av_login.json")
_AV_LOGIN_MIN_INTERVAL = 3600  # 自动重登录节流：每小时最多一次
_TRANSLATE_BATCH = 40
_TRANSLATE_ON = bool(_OR_API_KEY or _GOOGLE_API_KEY)


def _llm_providers():
    """按优先级返回可用的翻译端点：OpenRouter 免费模型在前，Google Gemini 免费档在后。"""
    out = []
    if _OR_API_KEY:
        out.append(("OpenRouter", _OR_API_BASE, _OR_API_KEY, _OR_MODEL, (0, 10)))
    if _GOOGLE_API_KEY:
        out.append(("Gemini", _GOOGLE_API_BASE, _GOOGLE_API_KEY, _GOOGLE_TRANSLATE_MODEL, (0, 20, 60)))
    return out


def _llm_chat(http, messages, temperature=0.2):
    """依次尝试各端点，429/5xx/空回复退避重试，用尽后换下一个端点。返回回复文本。"""
    last = None
    for name, base, key, model, waits in _llm_providers():
        for wait in waits:
            if wait:
                time.sleep(wait)
            try:
                raw = http.post_json(
                    f"{base}/chat/completions",
                    {"model": model, "temperature": temperature, "messages": messages},
                    headers={"Authorization": f"Bearer {key}"}, timeout=_LLM_TIMEOUT)
                data = json.loads(raw.decode("utf-8", "replace"))
                content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                if content.strip():
                    return content
                last = ValueError(f"{name} 空回复")
            except Exception as e:
                last = e
                code = getattr(e, "code", None)
                if code is not None and code not in (429, 500, 502, 503, 504):
                    break  # 换下一个端点
    raise last or ValueError("未配置翻译端点")


def _translate_memo(http, texts):
    """通读全文生成翻译备忘（人物关系/称谓/专名译法），失败返回空串。"""
    try:
        content = _llm_chat(http, [
            {"role": "system", "content": "通读这份字幕全文，输出一份不超过200字的翻译备忘：主要人物及其关系（如兄妹、兄弟、夫妻）、各人称谓与代词性别、专有名词的统一译法。只输出备忘本身。"},
            {"role": "user", "content": "\n".join(texts)[:12000]},
        ])
        return content.strip()[:600]
    except Exception:
        return ""


def _gemini_translate_batch(http, texts, memo=""):
    """一批字幕行 → 简中行列表（等长）。缺行时逐条补译，仍缺抛异常。"""
    numbered = "\n".join(f"[{i + 1}] {t}" for i, t in enumerate(texts))
    sys_prompt = ("你是字幕翻译。把用户给出的字幕逐行译成简体中文，口语自然、人名地名保留常用译法。"
                  "每行以 [编号] 开头，输出保持同样的 [编号] 标记与行数，一行一条译文，不要解释、不要合并或拆分行。")
    if memo:
        sys_prompt += f"翻译备忘（人物关系、称谓、代词性别以此为准）：{memo}"
    content = _llm_chat(http, [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": numbered},
    ])
    out, last = {}, None
    for line in content.splitlines():
        m = re.match(r"\s*\[(\d+)\]\s*(.*)", line)
        if m:
            last = int(m.group(1))
            out[last] = m.group(2).strip()
        elif last is not None and line.strip():
            out[last] = (out[last] + " " + line.strip()).strip()
    missing = [i for i in range(1, len(texts) + 1) if not out.get(i)]
    for i in missing:
        # 单条补译
        out[i] = _llm_chat(http, [
            {"role": "system", "content": "把这句字幕译成简体中文，只输出译文。"},
            {"role": "user", "content": texts[i - 1]}]).strip()
    if len(out) != len(texts) or any(not out.get(i) for i in range(1, len(texts) + 1)):
        raise ValueError(f"翻译行数不齐 {len(out)}/{len(texts)}")
    return [out[i + 1] for i in range(len(texts))]


def translate_srt_to_zh(http, srt):
    """把 SRT 文本逐条译成简中（源语种自动识别），时间轴与编号不变。"""
    blocks = re.split(r"\n\s*\n", srt.strip())
    parsed = []
    for b in blocks:
        lines = b.splitlines()
        if len(lines) < 3 or "-->" not in lines[1]:
            parsed.append(None)
            continue
        parsed.append((lines[0], lines[1], " ".join(lines[2:])))
    texts = [p[2] for p in parsed if p]
    memo = _translate_memo(http, texts)
    translated = []
    for i in range(0, len(texts), _TRANSLATE_BATCH):
        translated += _gemini_translate_batch(http, texts[i:i + _TRANSLATE_BATCH], memo)
    it = iter(translated)
    out_blocks = []
    for p, b in zip(parsed, blocks):
        if p is None:
            out_blocks.append(b)
        else:
            out_blocks.append(f"{p[0]}\n{p[1]}\n{next(it)}")
    return "\n\n".join(out_blocks) + "\n"


def score_items(items, query, code, vdur):
    want = norm_code(code or query)
    for it in items:
        s = 0
        if want and want in norm_code(it["name"]):
            s += W_CODE
        s += {"zh-CN": W_ZH_CN, "zh-TW": W_ZH_TW, "ja": W_JA}.get(it["lang"], W_OTHER)
        if it.get("lang_explicit"):
            s += W_LANG_EXPLICIT
        it["dur_match"] = ""
        if vdur and it.get("duration"):
            d = abs(vdur - it["duration"])
            if d <= 1.0:
                s += W_DUR_EXACT
                it["dur_match"] = "时长吻合"
            elif d <= 3:
                s += W_DUR_NEAR
                it["dur_match"] = f"±{d:.0f}s"
            elif d <= 20:
                s += W_DUR_OK
                it["dur_match"] = f"±{d:.0f}s"
            elif d > 180:
                s += PEN_DUR_FAR
                it["dur_match"] = "时长不符"
            else:
                it["dur_match"] = f"±{d / 60:.0f}m"
        if it["ext"] == "ass":
            s += W_ASS
        it["score"] = s
    items.sort(key=lambda x: -x["score"])
    return items


def size_bonus(nbytes):
    """字幕文件大小加分（下载后按最终 SRT 大小计）：20KB 以下 0 分，
    之后每多 10KB 加 1 分，上限 +15。只影响最终排名，不参与 90 分门槛判定。"""
    return min(15, max(0, int((nbytes / 1024.0 - 20) / 10)))


_DEDUPE_TOLERANCE = 1024  # 1KB：大小相差在此内视为同一字幕（2026-12-04 机主定）


def _han_count(srt: str) -> int:
    return sum(1 for c in srt if "\u4e00" <= c <= "\u9fff")


def demote_sparse(chosen, ratio: float = 0.6):
    """汉字量低于最高者 ratio 的条目降到其余之后（组内顺序不变）。

    chosen 元素为 (cand, data, enc, ncues, srt)。无可比基准（空/全零）时原样返回。
    """
    if len(chosen) < 2:
        return chosen
    hans = [_han_count(v[4]) for v in chosen]
    hmax = max(hans) if hans else 0
    if hmax <= 0:
        return chosen
    dense = [v for v, h in zip(chosen, hans) if h >= ratio * hmax]
    sparse = [v for v, h in zip(chosen, hans) if h < ratio * hmax]
    if not dense or not sparse:
        return chosen
    return dense + sparse


def _dedupe_by_size(valid):
    """按大小聚类去重：组内大小两两相差 ≤0.3KB 视为同一字幕，只保留原分最高的一份
    （同分取较大者）。valid 为 [(cand, data, enc, ncues, srt)]。
    返回 (kept, dropped_count)。"""
    ordered = sorted(valid, key=lambda v: len(v[1]))
    kept, cluster = [], []

    def flush(cluster):
        if cluster:
            kept.append(max(cluster, key=lambda v: (v[0]["score"], len(v[1]))))

    for v in ordered:
        if cluster and len(v[1]) - len(cluster[0][1]) > _DEDUPE_TOLERANCE:
            flush(cluster)
            cluster = []
        cluster.append(v)
    flush(cluster)
    return kept, len(valid) - len(kept)


# ----------------------------------------------------------------------------
# 字幕处理
# ----------------------------------------------------------------------------
def decode_text(raw: bytes):
    """返回 (text, encoding)。字幕源常见 UTF-8 / GBK。"""
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            pass
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16"
    for enc in ("gb18030", "big5"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", "replace"), "utf-8(replace)"


_ASS_TIME = re.compile(r"(\d+):(\d{1,2}):(\d{1,2})[.,](\d{1,3})")


def _ass_ts_to_srt(ts: str):
    m = _ASS_TIME.match(ts.strip())
    if not m:
        return None
    h, mi, s, cs = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    ms = int(cs.ljust(3, "0")[:3])
    return f"{h:02d}:{mi:02d}:{s:02d},{ms:03d}"


def ass_to_srt(text: str) -> str:
    """把 ASS/SSA 转成 SRT：去特效标签、去绘图指令、合并换行。"""
    lines = text.splitlines()
    in_events = False
    fields = []
    out = []
    idx = 0
    for ln in lines:
        s = ln.strip()
        if not in_events:
            if s.lower().startswith("[events]"):
                in_events = True
            continue
        if not s:
            continue
        low = s.lower()
        if low.startswith("format:"):
            fields = [f.strip().lower() for f in s[7:].split(",")]
            continue
        if not low.startswith("dialogue:"):
            continue
        body = s[len("dialogue:"):].strip()
        parts = body.split(",", len(fields) - 1) if fields else body.split(",", 9)
        if not fields:
            fields = ["layer", "start", "end", "style", "name",
                      "marginl", "marginr", "marginv", "effect", "text"]
        try:
            d = dict(zip(fields, parts))
        except Exception:
            continue
        start = _ass_ts_to_srt(d.get("start", ""))
        end = _ass_ts_to_srt(d.get("end", ""))
        if not start or not end:
            continue
        txt = d.get("text", "")
        # 绘图指令（矢量图形）不是台词，直接丢弃
        if re.search(r"\{[^}]*\\p\d", txt):
            continue
        txt = re.sub(r"\{[^}]*\}", "", txt)
        txt = txt.replace("\\N", "\n").replace("\\n", "\n")
        txt = txt.replace("\\h", " ")
        txt = re.sub(r"[ \t]+", " ", txt).strip()
        if not txt:
            continue
        idx += 1
        out.append(f"{idx}\n{start} --> {end}\n{txt}\n")
    return "\n".join(out)


_SRT_TIME = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})")


def _srt_ts(h, m, s, ms):
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{ms.ljust(3, '0')[:3]}"


def normalize_srt(text: str):
    """
    把不规范的字幕重排成标准 SRT：
      - 补/重排序号（迅雷上有不少文件干脆没有序号）
      - 时间戳分隔符统一成逗号（有的用点号，部分播放器不认）
      - 去掉首尾空行
    返回 (新文本, 有效条目数)。
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n[ \t]*\n", text)
    out = []
    for b in blocks:
        lines = b.split("\n")
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        m = _SRT_TIME.search(lines[ti])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = m.groups()
        timing = f"{_srt_ts(h1, m1, s1, ms1)} --> {_srt_ts(h2, m2, s2, ms2)}"
        body = "\n".join(lines[ti + 1:]).strip("\n")
        if not body.strip():
            continue
        out.append(f"{len(out) + 1}\n{timing}\n{body}\n")
    return "\n".join(out), len(out)


def quality_problem(text: str):
    """内容可用性检查：损坏的乱码 / 非中文内容。返回原因或 None。"""
    if not text or not text.strip():
        return "空文件"
    bad = text.count("\ufffd")
    if bad > 20 and bad / max(len(text), 1) > 0.01:
        return f"内容损坏（{bad} 处乱码）"
    han = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    kana = sum(1 for c in text if "\u3040" <= c <= "\u30ff")
    hangul = sum(1 for c in text if "\uac00" <= c <= "\ud7a3")
    latin = sum(1 for c in text if "a" <= c.lower() <= "z")
    if han < 30:
        return f"非中文内容（汉字仅 {han}）"
    if kana > 200 and kana > han:
        return f"疑似日文（假名 {kana} / 汉字 {han}）"
    if hangul > han:
        return f"疑似韩文（谚文 {hangul} / 汉字 {han}）"
    if latin > han * 4 and han < 300:
        return f"疑似英文（拉丁字母 {latin} / 汉字 {han}）"
    return None


def to_srt(raw: bytes, src_ext: str):
    """统一下载内容为 SRT 文本。"""
    text, enc = decode_text(raw)
    if src_ext == "srt":
        # 有些站点的 srt 行尾不规范，顺手统一成 \n
        return text.replace("\r\n", "\n").replace("\r", "\n"), enc
    return ass_to_srt(text), enc


# ----------------------------------------------------------------------------
# 单个视频处理
# ----------------------------------------------------------------------------
def numbered_stem(stem, i):
    """多份字幕的命名：ANKK-092-U → ANKK-092-U1；末尾是数字时加连字符（ABC-123 → ABC-123-1）。"""
    return f"{stem}{i}" if stem[-1:].isalpha() else f"{stem}-{i}"


def find_existing(video_path, out_dir, tag_lang, keep=1):
    stem = os.path.splitext(os.path.basename(video_path))[0]
    d = out_dir or os.path.dirname(video_path)
    if keep > 1:
        return [p for p in (os.path.join(d, f"{stem}.srt"),
                            os.path.join(d, f"{numbered_stem(stem, 1)}.srt")) if os.path.isfile(p)]
    if tag_lang:
        return [p for p in (os.path.join(d, f"{stem}.zh-CN.srt"),
                            os.path.join(d, f"{stem}.zh-TW.srt")) if os.path.isfile(p)]
    p = os.path.join(d, f"{stem}.srt")
    return [p] if os.path.isfile(p) else []


def is_uc_name(name):
    """文件名含 -UC 标记（如 ABC-123-UC.mp4、ABC-123-UC-4K.mp4）：无需下载字幕。"""
    return bool(re.search(r"-UC(?![A-Z0-9])", name, re.I))


def process_video(video_path, opt, http):
    name = os.path.basename(video_path)
    stem = os.path.splitext(name)[0]
    res = {"file": name, "query": "", "status": "", "detail": "", "out": ""}

    # 机主 2026-12-09 定：清单在每轮开头拍下，处理前与写字幕前各复查视频仍在，
    # 防止中途被剪走的视频重下字幕、留下孤儿 .srt
    if not os.path.exists(video_path):
        res["status"] = "SKIP"
        res["detail"] = "视频已移走，跳过"
        return res

    query = clean_title(name)
    res["query"] = query
    if not query:
        res["status"] = "FAIL"
        res["detail"] = "无法从文件名得到关键词"
        return res

    if is_uc_name(name):
        res["status"] = "SKIP"
        res["detail"] = "文件名含 -UC，跳过字幕下载"
        return res

    existing = find_existing(video_path, opt.out_dir, opt.tag_lang, opt.keep)
    if existing and not opt.overwrite:
        res["status"] = "SKIP"
        res["detail"] = "已存在 " + os.path.basename(existing[0])
        return res

    vdur = probe_duration(video_path) if not opt.no_duration else None
    res["vdur"] = round(vdur, 1) if vdur else None

    items, errs = [], []
    srcs = opt.source.lower()
    if "xunlei" in srcs:
        it, e = xunlei_search(http, query)
        items += it
        if e:
            errs.append(e)
    if "subtitlecat" in srcs:
        it, e = subtitlecat_search(http, query, opt.prefer_langs, opt.probe_limit)
        items += it
        if e:
            errs.append(e)
    if "javzimu" in srcs:
        it, e = javzimu_search(http, query)
        items += it
        if e:
            errs.append(e)
    if "aiyi1" in srcs:
        it, e = aiyi1_search(http, query)
        items += it
        if e:
            errs.append(e)
    if "avsubtitles" in srcs:
        it, e = avsubtitles_search(http, query)
        items += it
        if e:
            errs.append(e)

    # 策略（2026-12-04）：AVSubtitles 优先直下——有中文全下中文，无中文则全部语种
    # 下载并翻译为简中，不做评分排名（人工筛选）；其他源按既定策略评分筛选。
    av_items = [it for it in items if it.get("source") == "AVSubtitles"]
    other_items = [it for it in items if it.get("source") != "AVSubtitles"]

    zh_others = []
    for it in other_items:
        if it.get("lang") in ("zh-CN", "zh-TW"):
            zh_others.append(it)
        elif it.get("lang") == "ja" and _TRANSLATE_ON:
            it["translate"] = True
            zh_others.append(it)
    if len(zh_others) < len(other_items):
        errs.append(f"非中文/日语候选已剔除 {len(other_items) - len(zh_others)} 条")
    code = extract_code(query)
    scored_others = score_items(zh_others, query, code, vdur) if zh_others else []
    if av_items:
        score_items(av_items, query, code, vdur)  # 仅供去重/排序参考，不设门槛

    av_zh = [it for it in av_items if it.get("lang") in ("zh-CN", "zh-TW")]
    av_zh.sort(key=lambda it: (it["lang"] != "zh-CN",
                               abs(vdur - it["duration"]) if (vdur and it.get("duration")) else 1e9))
    av_ja = [it for it in av_items if it.get("lang") == "ja" and _TRANSLATE_ON]
    if av_items and not _TRANSLATE_ON and any(it.get("lang") == "ja" for it in av_items):
        errs.append("AVSubtitles 有日文字幕但未配翻译密钥")
    av_pool = av_zh + av_ja

    if not av_pool and not scored_others:
        res["status"] = "FAIL"
        res["detail"] = "未找到字幕" + (f"（{'; '.join(errs)}）" if errs else "")
        return res

    if opt.dry_run:
        parts = []
        if av_pool:
            parts.append(f"AVSubtitles 直下 {len(av_pool)} 条"
                         f"（中文 {len(av_zh)}、日译中 {len(av_ja)}）")
        if scored_others:
            b = scored_others[0]
            parts.append(f"其他源最佳 {b['source']} {b['name']} score={b['score']}")
        res["status"] = "DRY"
        res["detail"] = "；".join(parts)
        return res

    if not av_pool and opt.min_score and scored_others[0]["score"] < opt.min_score:
        res["status"] = "FAIL"
        res["detail"] = f"匹配度过低（最高 {scored_others[0]['score']} < {opt.min_score}）"
        return res

    tried = []

    def _fetch_raw(cand):
        av_h = _av_headers() if cand.get("source") == "AVSubtitles" else None
        if cand.get("pre_url"):
            http.get(cand["pre_url"], referer=cand.get("pre_referer"), headers=av_h)
        return http.get(cand["url"], referer=cand.get("referer"), headers=av_h)

    def try_download(cand):
        try:
            raw = _fetch_raw(cand)
        except Exception as e:
            tried.append(f"{cand['source']} 下载失败: {e}")
            return None
        if not raw:
            tried.append(f"{cand['source']} 内容为空")
            return None
        if b"download limit" in raw[:200].lower():
            # AV 会话失效（被当未注册限流）：自动重登录后重试一次
            if cand.get("source") == "AVSubtitles" and _av_relogin(http):
                try:
                    raw = _fetch_raw(cand)
                except Exception as e:
                    tried.append(f"{cand['source']} 重登录后下载失败: {e}")
                    return None
                if not raw or b"download limit" in raw[:200].lower():
                    tried.append(f"{cand['source']} 重登录后仍限流，本轮跳过")
                    return None
            else:
                if cand.get("source") == "AVSubtitles" and _AV_USER:
                    tried.append(f"{cand['source']} 下载限流且自动重登录未成功，本轮跳过")
                else:
                    tried.append(f"{cand['source']} 下载限流（临时），本轮跳过")
                return None
        raw, ext = maybe_unzip(raw, cand["ext"])
        srt, enc = to_srt(raw, ext)
        srt, ncues = normalize_srt(srt)
        if ncues == 0:
            tried.append(f"{cand['source']} 解析不出字幕条目")
            return None
        if cand.get("translate"):
            try:
                srt = translate_srt_to_zh(http, srt)
                cand["translated"] = True
                cand["lang"] = "zh-CN"
            except Exception as e:
                tried.append(f"{cand['source']} 翻译失败: {e}")
                return None
        prob = quality_problem(srt)
        if prob:
            tried.append(f"{cand['source']} {prob}")
            return None
        data = b"\xef\xbb\xbf" + srt.encode("utf-8") if opt.bom else srt.encode("utf-8")
        return (cand, data, enc, ncues, srt)

    # AVSubtitles：全部尝试下载（不设门槛、不排名截断）
    av_valid = []
    for cand in av_pool:
        time.sleep(1.5)
        v = try_download(cand)
        if v:
            av_valid.append(v)

    # 其他源：既定策略（评分门槛 + 大小去重 + 保留前 keep 份）
    other_pool = [c for c in scored_others
                  if not opt.min_score or c["score"] >= opt.min_score]
    other_pool = other_pool[:max(opt.tries, opt.keep * 4)]
    other_valid = []
    for cand in other_pool:
        v = try_download(cand)
        if v:
            other_valid.append(v)
        if len(_dedupe_by_size(other_valid)[0]) >= max(opt.keep, 1):
            break
    other_kept, _ = _dedupe_by_size(other_valid)
    other_ranked = sorted(other_kept,
                          key=lambda v: -(v[0]["score"] + size_bonus(len(v[1]))))
    other_ranked = other_ranked[:max(opt.keep, 1)]

    # 合并顺序（2026-12-04 机主定）：AV 中文 ＞ AV 译本 ＞ 其他源（按分）；
    # 顺序决定命名顺位（首份 <视频名>.srt 为播放器默认）。全局按大小去重（≤1KB 视为同一份）
    merged = av_valid + other_ranked
    chosen, seen_sizes = [], []
    for v in merged:
        if any(abs(len(v[1]) - sz) <= _DEDUPE_TOLERANCE for sz in seen_sizes):
            continue
        seen_sizes.append(len(v[1]))
        chosen.append(v)

    # 稀疏降顺位（2026-12-06 机主定）：汉字量低于最高者 60% 的字幕视为对白覆盖
    # 明显不全（AV 中文残缺/机翻版常见），整体降到非稀疏之后，两组内部保持原
    # 顺序；默认位（首份）因此给覆盖完整的版本。只改命名顺位，不改下载与筛选。
    chosen = demote_sparse(chosen)

    if not os.path.exists(video_path):
        res["status"] = "SKIP"
        res["detail"] = "视频已移走，不写字幕"
        return res

    saved = []
    out_dir = opt.out_dir or os.path.dirname(video_path)
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir, exist_ok=True)
    for rank, (cand, data, enc, ncues, srt) in enumerate(chosen):
        if opt.keep > 1:
            out_name = f"{stem}.srt" if rank == 0 else f"{numbered_stem(stem, rank)}.srt"
        else:
            suffix = f".{cand['lang']}" if opt.tag_lang else ""
            out_name = f"{stem}{suffix}.srt"
        out_path = os.path.join(out_dir, out_name)
        with open(out_path, "wb") as f:
            f.write(data)
        han = sum(1 for c in srt if "\u4e00" <= c <= "\u9fff")
        bonus = size_bonus(len(data))
        if cand["source"] == "AVSubtitles":
            desc = (f"AVSubtitles {cand['ext'].upper()} {cand['lang']}"
                    f"{'（译）' if cand.get('translated') else ''} 直下 "
                    f"{han}汉字 {ncues}条 源编码={enc}")
        else:
            desc = (f"{cand['source']} {cand['ext'].upper()} {cand['lang']} "
                    f"score={cand['score'] + bonus}(原{cand['score']}+大小{bonus}) "
                    f"{cand['dur_match']} {han}汉字 {ncues}条 源编码={enc}")
        saved.append((out_path, desc))
        res.setdefault("saved", []).append({
            "name": out_name,
            "source": _SOURCE_ZH.get(cand["source"], cand["source"]),
            "label": _version_label(cand, code),
            "cues": ncues,
        })

    if saved:
        res["status"] = "OK"
        res["out"] = ", ".join(p for p, _ in saved)
        res["detail"] = " | ".join(d for _, d in saved)
        return res

    res["status"] = "FAIL"
    res["detail"] = "候选全部不可用：" + "; ".join(tried) if tried else "下载失败"
    return res


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------
def collect_videos(paths, recursive):
    out = []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isfile(p):
            out.append(p)
            continue
        if not os.path.isdir(p):
            print(f"! 路径不存在: {p}", file=sys.stderr)
            continue
        if recursive:
            for root, _dirs, files in os.walk(p):
                for f in files:
                    if os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                        out.append(os.path.join(root, f))
        else:
            for f in sorted(os.listdir(p)):
                fp = os.path.join(p, f)
                if os.path.isfile(fp) and os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                    out.append(fp)
    return sorted(out)


def main(argv=None):
    _init_console()
    ap = argparse.ArgumentParser(
        prog="javsubs_cli",
        description="批量下载文件夹内视频对应的中文字幕（输出 srt）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  javsubs_cli.py "D:\\videos"
  javsubs_cli.py "D:\\videos" -r --overwrite -j 6
  javsubs_cli.py "D:\\videos" --dry-run -v
""")
    ap.add_argument("paths", nargs="+", help="文件夹或视频文件（可多个）")
    ap.add_argument("-r", "--recursive", action="store_true", help="递归子目录")
    ap.add_argument("-o", "--out-dir", help="字幕输出目录（默认与视频同目录）")
    ap.add_argument("-f", "--overwrite", action="store_true", help="覆盖已存在的字幕")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="并发处理数（默认 4）")
    ap.add_argument("--source", default="xunlei",
                    help="字幕源，逗号分隔：xunlei / subtitlecat / javzimu / aiyi1 / avsubtitles（默认只用迅雷，"
                         "SubtitleCat 在国内经常超时，批量时很慢）")
    ap.add_argument("--prefer-langs", default="zh-CN,zh-TW", help="语言优先顺序")
    ap.add_argument("--tries", type=int, default=3, help="每个视频最多尝试几个候选（默认 3）")
    ap.add_argument("--keep", type=int, default=1,
                    help="保留最终排名最高的前 N 个可用字幕（同大小去重取原分最高），命名 <视频名>.srt、<视频名>1.srt…（默认 1）")
    ap.add_argument("--min-score", type=int, default=0, help="低于该分数视为无匹配")
    ap.add_argument("--tag-lang", action="store_true", help="文件名带语言标记：<视频>.zh-CN.srt")
    ap.add_argument("--bom", action="store_true", help="输出带 UTF-8 BOM（部分老播放器需要）")
    ap.add_argument("--probe-limit", type=int, default=6, help="SubtitleCat 详情页探测条数")
    ap.add_argument("--no-duration", action="store_true", help="不解析视频时长（更快）")
    ap.add_argument("--timeout", type=int, default=20, help="单请求超时秒数（默认 20）")
    ap.add_argument("--proxy", default="", help="代理，如 http://127.0.0.1:7890")
    ap.add_argument("--dry-run", action="store_true", help="只显示匹配结果，不下载")
    ap.add_argument("--json", dest="json_path", help="把结果写入 JSON 文件")
    ap.add_argument("-v", "--verbose", action="count", default=0, help="-v 详细 / -vv 调试")
    ap.add_argument("--version", action="version", version=f"javsubs-cli {VERSION}")
    opt = ap.parse_args(argv)

    videos = collect_videos(opt.paths, opt.recursive)
    if not videos:
        print("没有找到视频文件", file=sys.stderr)
        return 2

    print(f"javsubs-cli {VERSION}  共 {len(videos)} 个视频  "
          f"源={opt.source}  并发={opt.jobs}{'  [空跑]' if opt.dry_run else ''}")
    print("-" * 78)

    http = Http(timeout=opt.timeout, proxy=opt.proxy or None)
    results = []
    t0 = time.time()
    done = 0

    with ThreadPoolExecutor(max_workers=max(1, opt.jobs)) as pool:
        futs = {pool.submit(process_video, v, opt, http): v for v in videos}
        for fut in as_completed(futs):
            v = futs[fut]
            done += 1
            try:
                r = fut.result()
            except Exception as e:
                r = {"file": os.path.basename(v), "status": "FAIL",
                     "detail": f"异常: {e}", "query": ""}
            results.append(r)
            tag = {"OK": "✔", "SKIP": "·", "FAIL": "✘", "DRY": "?"}.get(r["status"], "?")
            vd = f" 时长={r.get('vdur')}s" if r.get("vdur") else ""
            print(f"[{done}/{len(videos)}] {tag} {r['file']}{vd}")
            if r["query"]:
                print(f"         关键词: {r['query']}")
            if r["detail"]:
                print(f"         {r['detail']}")

    dt = time.time() - t0
    cnt = {}
    for r in results:
        cnt[r["status"]] = cnt.get(r["status"], 0) + 1
    print("-" * 78)
    print(f"完成: 成功 {cnt.get('OK', 0)} / 跳过 {cnt.get('SKIP', 0)} / "
          f"失败 {cnt.get('FAIL', 0)}"
          + (f" / 空跑 {cnt.get('DRY', 0)}" if cnt.get("DRY") else "")
          + f"  用时 {dt:.1f}s")

    if opt.json_path:
        with open(opt.json_path, "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "elapsed": round(dt, 1),
                       "counts": cnt, "items": results}, f, ensure_ascii=False, indent=2)
        print(f"报告: {opt.json_path}")

    return 0 if cnt.get("FAIL", 0) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
