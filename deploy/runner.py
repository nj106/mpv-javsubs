#!/usr/bin/env python3
"""javsubs 定时运行器：每 INTERVAL 秒扫描 SCAN_DIR，用 javsubs-cli 下载同名 .srt，
新出现的未命中通过 Pushover 汇总推送（同一文件只推一次）。"""
import json, os, re, subprocess, sys, time, urllib.parse, urllib.request

SCAN_DIR = os.environ.get("SCAN_DIR", "/data")
INTERVAL = int(os.environ.get("INTERVAL", "3600"))
STATE = os.environ.get("STATE_DIR", "/state")
SOURCES = os.environ.get("SOURCES", "xunlei,subtitlecat,javzimu,aiyi1,avsubtitles")
LANGS = os.environ.get("PREFER_LANGS", "zh-CN,zh-TW")
JOBS = os.environ.get("JOBS", "2")
MIN_SCORE = os.environ.get("MIN_SCORE", "90")
KEEP = os.environ.get("KEEP", "3")
DRY = os.environ.get("DRY_RUN", "0") == "1"
PROXY = os.environ.get("JAVSUBS_PROXY", os.environ.get("HTTPS_PROXY", ""))
REF = os.environ.get("SRC_REF", "main")
CLI_URL = f"https://raw.githubusercontent.com/nj106/mpv-javsubs/{REF}/cli/javsubs_cli.py"
CLI = os.environ.get("JAVSUBS_CLI", "/app/javsubs_cli.py")  # GHCR 镜像内烘焙路径
CLI_TMP = "/tmp/javsubs_cli.py"
MIN_SIZE_MB = int(os.environ.get("MIN_SIZE_MB", "1024"))
STABLE_MIN = int(os.environ.get("STABLE_MIN", "10"))
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".mov", ".ts", ".m2ts",
              ".rmvb", ".mpg", ".mpeg", ".m4v", ".vob", ".asf", ".ogv", ".divx", ".3gp",
              ".rm", ".f4v", ".mts"}
PARTIAL_SUFFIX = (".!qb", ".part", ".aria2", ".tmp", ".crdownload", ".!ut", ".bc!")
UC_RE = re.compile(r"-UC(?![A-Z0-9])", re.I)  # 文件名含 -UC（如 ABC-123-UC.mp4）跳过字幕下载
PO_TOKEN = os.environ.get("PUSHOVER_TOKEN", "")
PO_USER = os.environ.get("PUSHOVER_USER", "")
PO_DEVICE = os.environ.get("PUSHOVER_DEVICE", "")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def fetch_cli():
    global CLI
    if os.path.exists(CLI):
        log("使用镜像内 javsubs_cli.py", os.path.getsize(CLI), "bytes")
        return True
    for i in range(5):
        try:
            data = urllib.request.urlopen(CLI_URL + "?t=%d" % time.time(), timeout=60).read()
            with open(CLI_TMP, "wb") as f:
                f.write(data)
            CLI = CLI_TMP
            log("已获取 javsubs_cli.py", len(data), "bytes")
            return True
        except Exception as e:
            log("获取 javsubs_cli.py 失败", e)
            time.sleep(30)
    return os.path.exists(CLI_TMP)


def pushover(title, msg):
    if not (PO_TOKEN and PO_USER):
        log("未配置 Pushover，跳过推送")
        return
    body = {"token": PO_TOKEN, "user": PO_USER, "title": title, "message": msg[:1000]}
    if PO_DEVICE:
        body["device"] = PO_DEVICE
    try:
        urllib.request.urlopen("https://api.pushover.net/1/messages.json",
                               urllib.parse.urlencode(body).encode(), timeout=30).read()
        log("Pushover 已推送")
    except Exception as e:
        log("Pushover 推送失败", e)


def load_seen():
    try:
        with open(os.path.join(STATE, "notified.json"), encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_seen(seen):
    with open(os.path.join(STATE, "notified.json"), "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, ensure_ascii=False)


def finished_videos():
    """只挑下载完成且不小于 MIN_SIZE_MB 的视频：跳过 qB 等未完成后缀、旁边有未完成标记的、最近 STABLE_MIN 分钟内还在变的。"""
    out, skipped, small, uc = [], 0, 0, 0
    now = time.time()
    for root, _, files in os.walk(SCAN_DIR):
        low = {f.lower() for f in files}
        for f in files:
            fl = f.lower()
            if os.path.splitext(fl)[1] not in VIDEO_EXTS:
                continue
            if UC_RE.search(f):
                uc += 1
                continue
            if any(fl + s in low for s in PARTIAL_SUFFIX):
                skipped += 1
                continue
            fp = os.path.join(root, f)
            try:
                if now - os.path.getmtime(fp) < STABLE_MIN * 60:
                    skipped += 1
                    continue
                if os.path.getsize(fp) < MIN_SIZE_MB * 1024 * 1024:
                    small += 1
                    continue
            except OSError:
                continue
            out.append(fp)
    return out, skipped, small, uc


def run_once():
    report = os.path.join(STATE, "last.json")
    vids, skipped, small, uc = finished_videos()
    if uc:
        log("跳过 -UC 视频（无需字幕）", uc, "个")
    if skipped:
        log("跳过未下载完成的视频", skipped, "个")
    if small:
        log("跳过小于", MIN_SIZE_MB, "MB 的视频（广告等）", small, "个")
    if not vids:
        log("没有下载完成的视频，本轮跳过")
        return
    cmd = [sys.executable, CLI, *vids, "--source", SOURCES,
           "--prefer-langs", LANGS, "-j", JOBS, "--min-score", MIN_SCORE, "--keep", KEEP, "--json", report]
    if PROXY:
        cmd += ["--proxy", PROXY]
    if DRY:
        cmd.append("--dry-run")
    log("开始扫描", SCAN_DIR, "dry-run" if DRY else "")
    try:
        os.remove(report)  # 先删旧报告，防止 cli 异常退出时误读上一轮结果
    except OSError:
        pass
    subprocess.run(cmd)
    try:
        with open(report, encoding="utf-8") as f:
            rep = json.load(f)
    except Exception as e:
        log("读取报告失败（cli 可能异常退出，如被 OOM 杀）", e)
        if not DRY:
            pushover("字幕扫描异常", "本轮扫描未生成报告，javsubs-cli 可能异常退出（如内存不足被杀），已下载的字幕通知可能遗漏，请检查容器日志。")
        return
    items = rep.get("items", [])
    ok = [i["file"] for i in items if i.get("status") == "OK"]
    fails = [i["file"] for i in items if i.get("status") == "FAIL"]
    present = {i["file"] for i in items}
    seen = load_seen() & present  # 文件已移走的不再记
    new_fail = [f for f in fails if f not in seen]
    lines = []
    if ok:
        sub_lines = []
        for i in items:
            if i.get("status") != "OK":
                continue
            for sv in i.get("saved") or []:
                sub_lines.append(f"{sv['name']}：{sv['source']} {sv['label']}，{sv['cues']} 条")
            if not i.get("saved"):
                sub_lines.append(i["file"])
        lines.append(f"新下字幕 {len(ok)} 个视频：\n" + "\n".join(sub_lines))
    if new_fail:
        lines.append(f"未找到字幕 {len(new_fail)} 个：\n" + "\n".join(new_fail))
        av_fail = [i["file"] for i in items
                   if i.get("status") == "FAIL" and i["file"] in new_fail
                   and "重登录" in (i.get("detail") or "")]
        if av_fail:
            lines.append("AVSubtitles 自动重登录失败，请检查 Stack 216 的 avsubtitles_USER/avsubtitles_PASS：\n"
                         + "\n".join(av_fail))
    if lines and not DRY:
        pushover("字幕下载", "\n\n".join(lines))
    if not DRY:
        save_seen(seen | set(new_fail))


def main():
    os.makedirs(STATE, exist_ok=True)
    if not fetch_cli():
        log("无法获取 javsubs_cli.py，退出")
        sys.exit(1)
    while True:
        try:
            run_once()
        except Exception as e:
            log("本轮异常", e)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
