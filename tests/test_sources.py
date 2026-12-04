# -*- coding: utf-8 -*-
"""javsubs_cli 新增字幕源（javzimu / aiyi1）的解析与行为测试。

夹具按两站的真实响应结构构造（javzimu 成功响应为接口字段样本，
aiyi1 列表/文章页按 2026-12-02 线上页面结构裁剪），不联网。
运行：python3 -m unittest tests.test_sources -v（或直接 python3 tests/test_sources.py）
"""
import importlib.util
import io
import json
import os
import tempfile
from unittest import mock
import types
import unittest
import urllib.error
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CLI_PATH = os.path.normpath(os.path.join(HERE, os.pardir, "cli", "javsubs_cli.py"))
_spec = importlib.util.spec_from_file_location("javsubs_cli", CLI_PATH)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


class FakeHttp:
    """按 URL 路由返回预置响应；值可以是 bytes、要抛出的异常，或列表（按序弹出）。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.posts = []
        self.headers = []

    def _next(self, url):
        r = self.routes[url]
        if isinstance(r, list):
            r = r.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def get(self, url, referer=None, headers=None):
        self.calls.append(url)
        self.headers.append(headers)
        return self._next(url)

    def post_json(self, url, payload, referer=None):
        self.calls.append(url)
        self.posts.append((url, payload))
        return self._next(url)


# ----------------------------------------------------------------------------
# javzimu 夹具
# ----------------------------------------------------------------------------
JAVZIMU_OK = {
    "code": 0,
    "result": "ok",
    "remaining": 3,
    "data": [
        {"cid": "abc1", "ext": "srt", "name": "MDON-082-zh-CN.srt",
         "duration": 4617000, "languages": ["简体"], "_ts": 1700000000, "_sig": "sig1"},
        {"cid": "abc2", "ext": "ass", "name": "MDON-082-zh-TW.ass",
         "duration": 4617000, "languages": ["繁体"], "_ts": 1700000000, "_sig": "sig2"},
        {"cid": "abc3", "ext": "srt", "name": "SSNI-497 简体.srt",
         "duration": 7200000, "languages": ["简体"], "_ts": 1, "_sig": "sig3"},
        {"cid": "abc4", "ext": "srt", "name": "MDON-082.srt", "duration": 4617000},
    ],
}

# 线上实测的验证响应形态（HTTP 403 + 此 JSON）
JAVZIMU_CAPTCHA = {"error": "Search verification required.",
                   "captcha_required": True, "remaining": 0}

# 验证码 SVG 夹具：<text> 字符明文、x 坐标乱序，答案应为 KVFMD
JAVZIMU_CAPTCHA_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="150" height="50">'
    '<rect width="100%" height="100%" fill="#eef2f7"/>'
    '<circle cx="3" cy="5" r="1" fill="#d9f99d"/>'
    '<text x="90" y="33">M</text><text x="18" y="35">K</text>'
    '<text x="117" y="30">D</text><text x="42" y="31">V</text>'
    '<text x="67" y="34">F</text></svg>'
)


def _javzimu_challenge_body():
    import base64
    return json.dumps({
        "captchaId": "test-captcha-id",
        "image": "data:image/svg+xml;base64," + base64.b64encode(
            JAVZIMU_CAPTCHA_SVG.encode()).decode(),
        "expires_in": 300000,
    }).encode()


def _javzimu_403():
    return urllib.error.HTTPError(
        "https://javzimu.com/api/search", 403, "Forbidden", None,
        io.BytesIO(json.dumps(JAVZIMU_CAPTCHA).encode()))


class JaTranslateTest(unittest.TestCase):
    def test_parse_avsub_movie_ja(self):
        html = ('<a href="/movie83853/sdam-044---2020/subtitles/ja/137547">j</a>'
                '<a href="/movie83853/sdam-044---2020/subtitles/zh/99">z</a>')
        self.assertEqual(cli.parse_avsub_movie(html, "ja"),
                         ["/movie83853/sdam-044---2020/subtitles/ja/137547"])
        self.assertEqual(cli.parse_avsub_movie(html),
                         ["/movie83853/sdam-044---2020/subtitles/zh/99"])

    def test_score_ja_42(self):
        items = [
            {"name": "SDAM-044 - Japanese", "lang": "ja", "lang_explicit": True,
             "ext": "srt", "duration": None, "translate": True},
            {"name": "SDAM-044 中文", "lang": "zh-CN", "lang_explicit": True,
             "ext": "srt", "duration": None},
        ]
        scored = cli.score_items(items, "SDAM-044", "SDAM-044", 8342.1)
        self.assertEqual(scored[0]["lang"], "ja")
        self.assertEqual(scored[0]["score"], 108)
        self.assertEqual(scored[1]["score"], 106)

    def test_translate_srt_keeps_timing(self):
        srt = ("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n"
               "2\n00:00:03,000 --> 00:00:04,000\nありがとう\n")

        class StubHttp:
            def post_json(self, url, payload, referer=None, headers=None):
                import json as _j
                return _j.dumps({"choices": [{"message": {"content":
                    "[1] 你好\n[2] 谢谢"}}]}).encode()
        out = cli.translate_srt_to_zh(StubHttp(), srt)
        self.assertIn("00:00:01,000 --> 00:00:02,000\n你好", out)
        self.assertIn("00:00:03,000 --> 00:00:04,000\n谢谢", out)


class AvPriorityTest(unittest.TestCase):
    def _run_av(self, av_cands, routes):
        orig_av, orig_key = cli.avsubtitles_search, cli._GOOGLE_API_KEY
        cli.avsubtitles_search = lambda http, q: ([dict(c) for c in av_cands], None)
        cli._GOOGLE_API_KEY = "test-key"
        orig_tr = cli.translate_srt_to_zh
        cli.translate_srt_to_zh = lambda http, srt: _make_srt(30).decode("utf-8")
        try:
            with tempfile.TemporaryDirectory() as d:
                video = os.path.join(d, "SDAM-044-U.mp4")
                open(video, "wb").close()
                opt = types.SimpleNamespace(
                    out_dir=None, tag_lang=False, keep=3, overwrite=False,
                    no_duration=True, source="avsubtitles",
                    prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                    min_score=90, dry_run=False, tries=3, bom=False, verbose=0)
                res = cli.process_video(video, opt, FakeHttp(routes))
                files = sorted(f for f in os.listdir(d) if f.endswith(".srt"))
                return res, files
        finally:
            cli.avsubtitles_search, cli._GOOGLE_API_KEY = orig_av, orig_key
            cli.translate_srt_to_zh = orig_tr

    def test_av_ja_only_translated_and_saved(self):
        ja = {"source": "AVSubtitles", "name": "SDAM-044 - Japanese", "lang": "ja",
              "lang_explicit": True, "ext": "srt", "url": "https://x/ja.srt",
              "duration": None, "referer": "https://www.avsubtitles.com/",
              "translate": True}
        res, files = self._run_av([ja], {"https://x/ja.srt": _make_srt(40, "これはテストです")})
        self.assertEqual(res["status"], "OK")
        self.assertEqual(files, ["SDAM-044-U.srt"])
        self.assertIn("（译）", res["detail"])

    def test_av_all_zh_downloaded(self):
        zh1 = {"source": "AVSubtitles", "name": "SDAM-044 简体", "lang": "zh-CN",
               "lang_explicit": True, "ext": "srt", "url": "https://x/zh1.srt",
               "duration": None, "referer": "https://www.avsubtitles.com/"}
        zh2 = {"source": "AVSubtitles", "name": "SDAM-044 繁体", "lang": "zh-TW",
               "lang_explicit": True, "ext": "srt", "url": "https://x/zh2.srt",
               "duration": None, "referer": "https://www.avsubtitles.com/"}
        routes = {"https://x/zh1.srt": _make_srt(30), "https://x/zh2.srt": _make_srt(60)}
        res, files = self._run_av([zh1, zh2], routes)
        self.assertEqual(res["status"], "OK")
        self.assertEqual(len(files), 2)


class AvOrderTest(unittest.TestCase):
    def test_av_translated_before_other_sources(self):
        ja = {"source": "AVSubtitles", "name": "SDAM-044 - Japanese", "lang": "ja",
              "lang_explicit": True, "ext": "srt", "url": "https://x/ja.srt",
              "duration": None, "referer": "https://www.avsubtitles.com/",
              "translate": True}
        other = {"source": "JAV字幕", "name": "SDAM-044 简体.srt", "lang": "zh-CN",
                 "lang_explicit": True, "ext": "srt", "url": "https://x/other.srt",
                 "duration": None, "referer": "https://javzimu.com/"}
        orig_av, orig_j, orig_key = cli.avsubtitles_search, cli.javzimu_search, cli._GOOGLE_API_KEY
        orig_tr = cli.translate_srt_to_zh
        cli.avsubtitles_search = lambda http, q: ([dict(ja)], None)
        cli.javzimu_search = lambda http, q: ([dict(other)], None)
        cli._GOOGLE_API_KEY = "test-key"
        cli.translate_srt_to_zh = lambda http, srt: _make_srt(30).decode("utf-8")
        try:
            with tempfile.TemporaryDirectory() as d:
                video = os.path.join(d, "SDAM-044-U.mp4")
                open(video, "wb").close()
                opt = types.SimpleNamespace(
                    out_dir=None, tag_lang=False, keep=3, overwrite=False,
                    no_duration=True, source="javzimu,avsubtitles",
                    prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                    min_score=90, dry_run=False, tries=3, bom=False, verbose=0)
                routes = {"https://x/ja.srt": _make_srt(40, "これはテストです"),
                          "https://x/other.srt": _make_srt(80)}
                res = cli.process_video(video, opt, FakeHttp(routes))
                first = open(os.path.join(d, "SDAM-044-U.srt"), "rb").read()
        finally:
            cli.avsubtitles_search, cli.javzimu_search, cli._GOOGLE_API_KEY = orig_av, orig_j, orig_key
            cli.translate_srt_to_zh = orig_tr
        self.assertEqual(res["status"], "OK")
        self.assertEqual(first, _make_srt(30))  # 首份是 AV 译本，不是其他源


class AvZhJaTest(unittest.TestCase):
    def test_av_zh_and_ja_both_saved_en_excluded(self):
        zh = {"source": "AVSubtitles", "name": "SDAM-044 简体", "lang": "zh-CN",
              "lang_explicit": True, "ext": "srt", "url": "https://x/zh.srt",
              "duration": None, "referer": "https://www.avsubtitles.com/"}
        ja = {"source": "AVSubtitles", "name": "SDAM-044 - Japanese", "lang": "ja",
              "lang_explicit": True, "ext": "srt", "url": "https://x/ja.srt",
              "duration": None, "referer": "https://www.avsubtitles.com/",
              "translate": True}
        orig_av, orig_key, orig_tr = cli.avsubtitles_search, cli._GOOGLE_API_KEY, cli.translate_srt_to_zh
        cli.avsubtitles_search = lambda http, q: ([dict(zh), dict(ja)], None)
        cli._GOOGLE_API_KEY = "test-key"
        cli.translate_srt_to_zh = lambda http, srt: _make_srt(30).decode("utf-8")
        try:
            with tempfile.TemporaryDirectory() as d:
                video = os.path.join(d, "SDAM-044-U.mp4")
                open(video, "wb").close()
                opt = types.SimpleNamespace(
                    out_dir=None, tag_lang=False, keep=3, overwrite=False,
                    no_duration=True, source="avsubtitles",
                    prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                    min_score=90, dry_run=False, tries=3, bom=False, verbose=0)
                routes = {"https://x/zh.srt": _make_srt(60),
                          "https://x/ja.srt": _make_srt(40, "これはテストです")}
                res = cli.process_video(video, opt, FakeHttp(routes))
                files = sorted(f for f in os.listdir(d) if f.endswith(".srt"))
        finally:
            cli.avsubtitles_search, cli._GOOGLE_API_KEY, cli.translate_srt_to_zh = orig_av, orig_key, orig_tr
        self.assertEqual(res["status"], "OK")
        self.assertEqual(len(files), 2)
        self.assertIn("（译）", res["detail"])


class NormalizeUrlTest(unittest.TestCase):
    def test_space_and_non_ascii_encoded(self):
        u = cli._normalize_url("https://www.subtitlecat.com/subs/1682/SDAM-044-RM [Decensored] 媚薬-zh-CN.srt")
        self.assertNotIn(" ", u)
        self.assertIn("%20", u)
        self.assertIn("%E5%AA%9A", u)

    def test_existing_encoding_preserved(self):
        u = cli._normalize_url("https://www.subtitlecat.com/subs/1665/SDAM-044-RM%20%5BDecensored%5D.html")
        self.assertIn("%20%5BDecensored%5D", u)
        self.assertNotIn("%2520", u)

    def test_query_kept(self):
        u = cli._normalize_url("https://example.com/api/download?cid=1&ext=srt")
        self.assertEqual(u, "https://example.com/api/download?cid=1&ext=srt")


class JavzimuParseTest(unittest.TestCase):
    def setUp(self):
        cli._JAVZIMU_VERIFY.clear()
        cli._JAVZIMU_QUOTA["remaining"] = 0
        cli._JAVZIMU_FAILS["n"] = 0
        cli._JAVZIMU_LAST["t"] = 0.0
        cli._JAVZIMU_MIN_INTERVAL = 0.0  # 测试里关掉节流等待
        cli._JAVZIMU_SOLVES["n"] = 0
        cli._JAVZIMU_SOLVES["last"] = 0.0
        cli._JAVZIMU_SOLVE_MIN_INTERVAL = 0.0
        cli._JAVZIMU_BROWSER_MODE["on"] = False
        self._solver_url = cli._JAVZIMU_SOLVER_URL
        cli._JAVZIMU_SOLVER_URL = ""  # 默认未配置求解器，token 测试内再开
        self._state_file = cli._JAVZIMU_STATE_FILE
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.unlink(path)  # 不存在 = 无冷却
        cli._JAVZIMU_STATE_FILE = path

    def tearDown(self):
        cli._JAVZIMU_VERIFY.clear()
        cli._JAVZIMU_QUOTA["remaining"] = 0
        cli._JAVZIMU_FAILS["n"] = 0
        cli._JAVZIMU_LAST["t"] = 0.0
        cli._JAVZIMU_MIN_INTERVAL = 6.5
        cli._JAVZIMU_SOLVES["n"] = 0
        cli._JAVZIMU_SOLVES["last"] = 0.0
        cli._JAVZIMU_SOLVE_MIN_INTERVAL = 120
        cli._JAVZIMU_BROWSER_MODE["on"] = False
        cli._JAVZIMU_SOLVER_URL = self._solver_url
        try:
            os.unlink(cli._JAVZIMU_STATE_FILE)
        except OSError:
            pass
        cli._JAVZIMU_STATE_FILE = self._state_file

    def test_parse_filters_and_languages(self):
        items, err = cli.parse_javzimu_search(JAVZIMU_OK, "MDON-082")
        self.assertIsNone(err)
        self.assertEqual(len(items), 3)  # SSNI-497 被番号过滤掉
        by_cid = {it["url"].split("cid=")[1].split("&")[0]: it for it in items}

        cn = by_cid["abc1"]
        self.assertEqual(cn["source"], "JAV字幕")
        self.assertEqual(cn["lang"], "zh-CN")
        self.assertTrue(cn["lang_explicit"])
        self.assertEqual(cn["ext"], "srt")
        self.assertEqual(cn["duration"], 4617.0)  # 接口毫秒 → 秒
        self.assertEqual(cn["referer"], "https://javzimu.com/")
        self.assertIn("_ts=1700000000", cn["url"])
        self.assertIn("_sig=sig1", cn["url"])
        self.assertIn("ext=srt", cn["url"])

        tw = by_cid["abc2"]
        self.assertEqual(tw["lang"], "zh-TW")
        self.assertTrue(tw["lang_explicit"])
        self.assertEqual(tw["ext"], "ass")

        plain = by_cid["abc4"]  # 无语种标记 → 默认简体、非显式；无 _ts/_sig 时不拼
        self.assertEqual(plain["lang"], "zh-CN")
        self.assertFalse(plain["lang_explicit"])
        self.assertNotIn("_ts=", plain["url"])
        self.assertNotIn("_sig=", plain["url"])

    def test_parse_gate_errors(self):
        items, err = cli.parse_javzimu_search(
            {"turnstile_required": True, "data": []}, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 需要人机验证"))
        self.assertFalse(cli._JAVZIMU_VERIFY.is_set())  # 熔断由搜索层置，解析层不碰

        items, err = cli.parse_javzimu_search(JAVZIMU_CAPTCHA, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 需要验证码"))

    def test_parse_captcha_svg(self):
        self.assertEqual(cli.parse_javzimu_captcha(JAVZIMU_CAPTCHA_SVG), "KVFMD")
        self.assertEqual(cli.parse_javzimu_captcha("<svg></svg>"), "")

    def test_search_cooldown_skips_and_persists(self):
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082":
                json.dumps({"turnstile_required": True, "data": []}).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 需要人机验证"))
        self.assertGreater(cli._javzimu_cooldown_until(), 0)
        # 冷却期内直接跳过，不再发请求
        calls_before = len(http.calls)
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 冷却中"))
        self.assertEqual(len(http.calls), calls_before)

    def test_search_solves_captcha_then_retries(self):
        search_url = "https://javzimu.com/api/search?name=MDON-082"
        http = FakeHttp({
            search_url: [_javzimu_403(), json.dumps(JAVZIMU_OK).encode()],
            "https://javzimu.com/api/captcha/challenge": _javzimu_challenge_body(),
            "https://javzimu.com/api/captcha/verify":
                json.dumps({"success": True, "remaining": 5}).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertIsNone(err)
        self.assertEqual(len(items), 3)
        self.assertEqual(http.posts, [(
            "https://javzimu.com/api/captcha/verify",
            {"captchaId": "test-captcha-id", "answer": "KVFMD"})])
        self.assertEqual(cli._JAVZIMU_QUOTA["remaining"], 4)  # 5 - 本次搜索 1

    def _stub_solver_search(self, results):
        """results: (data, serr) 或其列表（按序弹出）。"""
        orig = cli._javzimu_solver_search
        cli._JAVZIMU_SOLVER_URL = "http://solver.test:5077"
        seq = list(results) if isinstance(results, list) else [results]
        cli._javzimu_solver_search = lambda q: seq.pop(0)
        self.addCleanup(setattr, cli, "_javzimu_solver_search", orig)

    def test_search_turnstile_browser_mode_success(self):
        self._stub_solver_search([(JAVZIMU_OK, None), (JAVZIMU_OK, None)])
        search_url = "https://javzimu.com/api/search?name=MDON-082"
        http = FakeHttp({
            search_url: json.dumps({"turnstile_required": True, "data": []}).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertIsNone(err)
        self.assertEqual(len(items), 3)
        self.assertTrue(cli._JAVZIMU_BROWSER_MODE["on"])
        self.assertFalse(cli._JAVZIMU_VERIFY.is_set())
        # 浏览器模式开启后，后续搜索直达求解器、不再走 Python 接口
        calls_before = len(http.calls)
        items, err = cli.javzimu_search(http, "SSNI-497")
        self.assertIsNone(err)
        self.assertEqual(len(http.calls), calls_before)

    def test_search_turnstile_browser_gated_cooldown_1h(self):
        # 被门先等配额窗口重试一次，仍被门才冷却 1 小时
        self._stub_solver_search([(None, "gated"), (None, "gated")])
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082":
                json.dumps({"turnstile_required": True, "data": []}).encode(),
        })
        with mock.patch.object(cli.time, "sleep", lambda s: None):
            items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 需要人机验证"))
        delta = cli._javzimu_cooldown_until() - cli.time.time()
        self.assertTrue(3500 < delta < 3700, delta)  # 浏览器搜索仍被门冷却 1 小时

    def test_search_turnstile_browser_gated_retry_success(self):
        # 被门后等配额窗口重试成功则正常返回、不冷却
        self._stub_solver_search([(None, "gated"), (JAVZIMU_OK, None)])
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082":
                json.dumps({"turnstile_required": True, "data": []}).encode(),
        })
        with mock.patch.object(cli.time, "sleep", lambda s: None):
            items, err = cli.javzimu_search(http, "MDON-082")
        self.assertIsNone(err)
        self.assertEqual(len(items), 3)
        self.assertEqual(cli._javzimu_cooldown_until(), 0.0)

    def test_search_date_code_underscore_retry(self):
        # 日期番号再以下划线形搜一轮并合并去重
        first = {"code": 0, "data": [
            {"name": "080924-001.srt", "cid": "d0", "ext": "srt",
             "languages": ["zh"], "duration": 4983500},
        ]}
        hit = {"code": 0, "data": [
            {"name": "080924_001.srt", "cid": "d1", "ext": "srt",
             "languages": ["zh"], "duration": 4983500},
            {"name": "080924-001.srt", "cid": "d0", "ext": "srt",
             "languages": ["zh"], "duration": 4983500},
        ]}
        self._stub_solver_search([(first, None), (hit, None)])
        http = FakeHttp({})
        items, err = cli.javzimu_search(http, "080924-001")
        self.assertIsNone(err)
        self.assertEqual(len(items), 2)  # d0 去重，只多出下划线形的 d1
        self.assertEqual({it["name"] for it in items},
                         {"080924-001.srt", "080924_001.srt"})

    def test_search_solver_down_falls_back_to_python(self):
        # 求解器不可达时回落 Python 路径；Python 也撞 Turnstile 则冷却 1 小时
        self._stub_solver_search((None, "solver_down"))
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082":
                json.dumps({"turnstile_required": True, "data": []}).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 需要人机验证"))
        self.assertEqual(len(http.calls), 1)  # Python 路径确实发了请求
        delta = cli._javzimu_cooldown_until() - cli.time.time()
        self.assertTrue(3500 < delta < 3700, delta)

    def test_search_browser_captcha_then_solve(self):
        self._stub_solver_search([(None, "captcha"), (JAVZIMU_OK, None)])
        search_url = "https://javzimu.com/api/search?name=MDON-082"
        http = FakeHttp({
            search_url: json.dumps({"turnstile_required": True, "data": []}).encode(),
            "https://javzimu.com/api/captcha/challenge": _javzimu_challenge_body(),
            "https://javzimu.com/api/captcha/verify":
                json.dumps({"success": True, "remaining": 5}).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertIsNone(err)
        self.assertEqual(len(items), 3)
        self.assertTrue(cli._JAVZIMU_BROWSER_MODE["on"])

    def test_search_turnstile_breaker(self):
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082":
                json.dumps({"turnstile_required": True, "data": []}).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 需要人机验证"))
        self.assertTrue(cli._JAVZIMU_VERIFY.is_set())

        items, err = cli.javzimu_search(http, "SSNI-497")  # 熔断+冷却后不再发请求
        self.assertEqual((items, err), ([], "JAV字幕 冷却中"))
        self.assertEqual(len(http.calls), 1)

    def test_search_verify_fail_twice_breaker(self):
        search_url = "https://javzimu.com/api/search?name=MDON-082"
        http = FakeHttp({
            search_url: [_javzimu_403(), _javzimu_403()],
            "https://javzimu.com/api/captcha/challenge": [
                _javzimu_challenge_body(), _javzimu_challenge_body()],
            "https://javzimu.com/api/captcha/verify": [
                json.dumps({"success": False, "refresh": True}).encode(),
                json.dumps({"success": False, "refresh": True}).encode()],
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 验证码验证失败"))
        self.assertFalse(cli._JAVZIMU_VERIFY.is_set())

        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 验证码验证失败"))
        self.assertTrue(cli._JAVZIMU_VERIFY.is_set())

        calls = len(http.calls)
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 冷却中"))
        self.assertEqual(len(http.calls), calls)

    def test_search_rate_limited_breaker(self):
        http_err = urllib.error.HTTPError(
            "https://javzimu.com/api/search", 429, "Too Many Requests", None,
            io.BytesIO(b'{"error":"rate limited"}'))
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082": http_err,
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertEqual((items, err), ([], "JAV字幕 请求过频"))
        self.assertTrue(cli._JAVZIMU_VERIFY.is_set())

    def test_pace_waits_min_interval(self):
        sleeps = []
        orig_mono, orig_sleep = cli.time.monotonic, cli.time.sleep
        cli.time.monotonic = lambda: 1002.0
        cli.time.sleep = sleeps.append
        try:
            cli._JAVZIMU_MIN_INTERVAL = 6.5
            cli._JAVZIMU_LAST["t"] = 1000.0
            cli._javzimu_pace()
        finally:
            cli.time.monotonic, cli.time.sleep = orig_mono, orig_sleep
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 4.5, places=5)

    def test_search_ok_roundtrip(self):
        http = FakeHttp({
            "https://javzimu.com/api/search?name=MDON-082":
                json.dumps(JAVZIMU_OK).encode(),
        })
        items, err = cli.javzimu_search(http, "MDON-082")
        self.assertIsNone(err)
        self.assertEqual(len(items), 3)


# ----------------------------------------------------------------------------
# aiyi1 夹具（按线上主题结构裁剪）
# ----------------------------------------------------------------------------
def _aiyi1_item(href, title, fmt, lang_text, code, post_id):
    return f"""
<article class="default-post-list-item post-wrapper card-layout post-{post_id} type-post" data-aos="fade-up">
  <div class="post-wrapper-inner"><div class="content-container">
    <h2 class="title"><span class="title-span"><a class="title-animation-underline" href="{href}">{title}</a></span></h2>
    <p class="excerpt">字幕格式：{fmt} 字幕语种：{lang_text} 字幕来源：个人 主要演员：某演员 匹配视频：{code} [&hellip;]</p>
  </div></div>
  <footer class="footer-wrap"><div class="terms-wrapper">
    <a class="term-item" href="https://www.aiyi1.com/riju"><span>日剧字幕</span></a>
  </div></footer>
</article>"""


AIYI1_LIST_HTML = "<html><body><main>" + "".join([
    _aiyi1_item("https://www.aiyi1.com/1.html", "IPZZ-508(translated from Chinese)",
                "SRT", "中文简体", "IPZZ", 1),
    _aiyi1_item("https://www.aiyi1.com/2.html", "IPZZ-508 繁体版",
                "SRT", "中文繁体", "IPZZ", 2),
    _aiyi1_item("https://www.aiyi1.com/4.html", "IPZZ-508 简体小文件版",
                "SRT", "中文简体", "IPZZ", 4),
    _aiyi1_item("https://www.aiyi1.com/3.html", "SSNI-497(translated from Chinese)",
                "SRT", "中文简体", "SSNI", 3),
]) + "</main></body></html>"


def _aiyi1_article(code, lang_text, dl_url, size, filename, fmt="SRT"):
    return f"""<html><body><article>
<p>字幕格式：{fmt}</p>
<p>字幕语种：{lang_text}</p>
<p>字幕来源：个人</p>
<p>主要演员：某演员</p>
<p>匹配视频：{code}</p>
<p><a href="{dl_url}">下载字幕 |{size}</a></p>
<p>文件名：{filename}</p>
</article></body></html>"""


AIYI1_ARTICLES = {
    "https://www.aiyi1.com/1.html": _aiyi1_article(
        "IPZZ-508", "中文简体",
        "https://a.hinimg.com/aiyi-files/2025/03/IPZZ-508-zh-CN.srt",
        "23KB", "IPZZ-508(translated from Chinese)"),
    "https://www.aiyi1.com/2.html": _aiyi1_article(
        "IPZZ-508", "中文繁体",
        "https://a.hinimg.com/aiyi-files/2025/03/IPZZ-508-zh-TW.srt",
        "31KB", "IPZZ-508 繁体版"),
    "https://www.aiyi1.com/4.html": _aiyi1_article(
        "IPZZ-508", "中文简体",
        "https://a.hinimg.com/aiyi-files/2025/03/IPZZ-508-zh-CN-small.srt",
        "18KB", "IPZZ-508 简体小文件版"),
}


class Aiyi1ParseTest(unittest.TestCase):
    def test_parse_list_filters_by_code(self):
        entries = cli.parse_aiyi1_list(AIYI1_LIST_HTML, "IPZZ-508")
        self.assertEqual([e["href"] for e in entries], [
            "https://www.aiyi1.com/1.html",
            "https://www.aiyi1.com/2.html",
            "https://www.aiyi1.com/4.html",
        ])  # SSNI-497 被过滤
        self.assertEqual(entries[0]["format"], "SRT")
        self.assertEqual(entries[0]["lang_text"], "中文简体")

    def test_parse_article(self):
        art = cli.parse_aiyi1_article(AIYI1_ARTICLES["https://www.aiyi1.com/1.html"])
        self.assertEqual(art["url"],
                         "https://a.hinimg.com/aiyi-files/2025/03/IPZZ-508-zh-CN.srt")
        self.assertEqual(art["size"], 23 * 1024)
        self.assertEqual(art["name"], "IPZZ-508(translated from Chinese)")
        self.assertEqual(art["code"], "IPZZ-508")
        self.assertIsNone(cli.parse_aiyi1_article("<html>没有下载链接</html>"))

    def test_select_largest_per_language(self):
        cands = [
            {"lang": "zh-CN", "size": 18 * 1024, "url": "small"},
            {"lang": "zh-TW", "size": 31 * 1024, "url": "tw"},
            {"lang": "zh-CN", "size": 23 * 1024, "url": "big"},
        ]
        picked = cli.select_aiyi1_candidates(cands)
        self.assertEqual([c["url"] for c in picked], ["tw", "big"])

    def test_search_end_to_end(self):
        routes = {"https://www.aiyi1.com/?s=IPZZ-508": AIYI1_LIST_HTML.encode()}
        routes.update({k: v.encode() for k, v in AIYI1_ARTICLES.items()})
        http = FakeHttp(routes)
        items, err = cli.aiyi1_search(http, "IPZZ-508")
        self.assertIsNone(err)
        self.assertEqual(len(http.calls), 4)  # 1 次搜索 + 3 篇文章（SSNI 未抓）

        self.assertEqual(len(items), 2)  # 每种语言只留最大
        by_lang = {it["lang"]: it for it in items}
        cn = by_lang["zh-CN"]
        self.assertEqual(cn["url"],
                         "https://a.hinimg.com/aiyi-files/2025/03/IPZZ-508-zh-CN.srt")
        self.assertEqual(cn["source"], "爱译")
        self.assertTrue(cn["lang_explicit"])
        self.assertEqual(cn["ext"], "srt")
        self.assertIsNone(cn["duration"])
        self.assertEqual(cn["referer"], "https://www.aiyi1.com/1.html")
        self.assertNotIn("size", cn)

        tw = by_lang["zh-TW"]
        self.assertEqual(tw["referer"], "https://www.aiyi1.com/2.html")

    def test_search_caps_article_fetches_at_4(self):
        items_html = "".join(
            _aiyi1_item(f"https://www.aiyi1.com/{i}.html", f"IPZZ-508 版本{i}",
                        "SRT", "中文简体", "IPZZ", i)
            for i in range(1, 7))
        routes = {"https://www.aiyi1.com/?s=IPZZ-508":
                  f"<html><body>{items_html}</body></html>".encode()}
        for i in range(1, 7):
            routes[f"https://www.aiyi1.com/{i}.html"] = _aiyi1_article(
                "IPZZ-508", "中文简体", f"https://a.hinimg.com/x/IPZZ-508-{i}.srt",
                "20KB", f"IPZZ-508 版本{i}").encode()
        http = FakeHttp(routes)
        items, err = cli.aiyi1_search(http, "IPZZ-508")
        self.assertIsNone(err)
        article_calls = [c for c in http.calls if c.endswith(".html")]
        self.assertEqual(len(article_calls), 4)
        self.assertEqual(len(items), 1)  # 同为简体，只留最大（同大小取先到）


# ----------------------------------------------------------------------------
# 既有源行为不变（referer 泛化回归）
# ----------------------------------------------------------------------------
class ExistingSourcesRefererTest(unittest.TestCase):
    def test_xunlei_referer_none(self):
        with open(os.path.join(HERE, "fixtures", "xunlei.json"), encoding="utf-8") as f:
            raw = f.read().encode()
        http = FakeHttp({f"{cli.XUNLEI_API}?gcid=&cid=&name=SSNI-497": raw})
        items, err = cli.xunlei_search(http, "SSNI-497")
        self.assertIsNone(err)
        self.assertTrue(items)
        self.assertTrue(all(it["referer"] is None for it in items))

    def test_subtitlecat_referer_preserved(self):
        search_html = """
        <table><tr><td><a href="subs/abc/ipzz-508.html">IPZZ-508</a></td>
        <td><span class="sub-table__metric-label">Languages</span><span class="sub-table__metric-value">3</span></td></tr></table>
        """
        detail_html = '<a href="/subs/abc/ipzz-508-zh-CN.srt">简体</a>'
        http = FakeHttp({
            f"{cli.SUBCAT_BASE}/index.php?search=IPZZ-508": search_html.encode(),
            f"{cli.SUBCAT_BASE}/subs/abc/ipzz-508.html": detail_html.encode(),
        })
        items, err = cli.subtitlecat_search(http, "IPZZ-508", ["zh-CN", "zh-TW"])
        self.assertIsNone(err)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["referer"], cli.SUBCAT_BASE)
        self.assertEqual(items[0]["url"], f"{cli.SUBCAT_BASE}/subs/abc/ipzz-508-zh-CN.srt")


# ----------------------------------------------------------------------------
# process_video 分发接线
# ----------------------------------------------------------------------------
class DispatchTest(unittest.TestCase):
    def test_new_sources_dispatched(self):
        cand = {"source": "JAV字幕", "name": "IPZZ-508 简体.srt", "lang": "zh-CN",
                "lang_explicit": True, "ext": "srt", "url": "https://example.com/x.srt",
                "duration": None, "referer": "https://javzimu.com/"}
        orig_j, orig_a = cli.javzimu_search, cli.aiyi1_search
        cli.javzimu_search = lambda http, q: ([dict(cand)], None)
        cli.aiyi1_search = lambda http, q: ([], None)
        try:
            with tempfile.TemporaryDirectory() as d:
                video = os.path.join(d, "IPZZ-508.mp4")
                open(video, "wb").close()
                opt = types.SimpleNamespace(
                    out_dir=None, tag_lang=False, keep=1, overwrite=False,
                    no_duration=True, source="javzimu,aiyi1",
                    prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                    min_score=0, dry_run=True, tries=3, bom=False, verbose=0)
                res = cli.process_video(video, opt, FakeHttp({}))
        finally:
            cli.javzimu_search, cli.aiyi1_search = orig_j, orig_a
        self.assertEqual(res["status"], "DRY")
        self.assertIn("JAV字幕", res["detail"])


# ----------------------------------------------------------------------------
# process_video：命名 / 大小去重 / 大小加分 / 非中文剔除
# ----------------------------------------------------------------------------
def _make_srt(n_cues, line="这是中文台词内容用于测试字幕"):
    blocks = []
    for i in range(n_cues):
        s = i * 2
        blocks.append(
            f"{i + 1}\n00:{s // 60:02d}:{s % 60:02d},000 --> "
            f"00:{(s + 1) // 60:02d}:{(s + 1) % 60:02d},000\n{line}\n")
    return ("\n".join(blocks)).encode("utf-8")


def _cand(name, lang, explicit, url):
    return {"source": "JAV字幕", "name": name, "lang": lang,
            "lang_explicit": explicit, "ext": "srt", "url": url,
            "duration": None, "referer": "https://javzimu.com/"}


class ProcessVideoTest(unittest.TestCase):
    def _run(self, cands, routes, video_name="ABC-123.mp4", keep=3):
        orig = cli.javzimu_search
        cli.javzimu_search = lambda http, q: ([dict(c) for c in cands], None)
        try:
            with tempfile.TemporaryDirectory() as d:
                video = os.path.join(d, video_name)
                open(video, "wb").close()
                opt = types.SimpleNamespace(
                    out_dir=None, tag_lang=False, keep=keep, overwrite=False,
                    no_duration=True, source="javzimu",
                    prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                    min_score=90, dry_run=False, tries=3, bom=False, verbose=0)
                res = cli.process_video(video, opt, FakeHttp(routes))
                files = {f: open(os.path.join(d, f), "rb").read()
                         for f in sorted(os.listdir(d)) if f.endswith(".srt")}
                return res, files
        finally:
            cli.javzimu_search = orig

    def test_naming_dedupe_and_size_bonus(self):
        small = _make_srt(10)                       # ~0.8KB，大小加分 0
        near = _make_srt(13)                        # 比 small 大约 250B（≤0.3KB）
        big = _make_srt(2200)                       # ~160KB，大小加分 14
        self.assertLessEqual(len(near) - len(small), 307)
        a = _cand("ABC-123 简体.srt", "zh-CN", True, "https://x/a.srt")    # 原分 106
        b = _cand("ABC-123 繁体.srt", "zh-TW", True, "https://x/b.srt")    # 原分 98，与 A 同大小
        c = _cand("ABC-123.srt", "zh-CN", False, "https://x/c.srt")        # 原分 100 + 大小 14 = 114
        d = _cand("ABC-123 中文.srt", "zh-CN", False, "https://x/d.srt")   # 原分 100，与 A 相差 ≤0.3KB 且更大
        res, files = self._run([a, b, c, d], {
            "https://x/a.srt": small, "https://x/b.srt": small,
            "https://x/c.srt": big, "https://x/d.srt": near})
        self.assertEqual(res["status"], "OK")
        # 数字结尾的视频名：最高分 <名>.srt，其次 <名>-1.srt
        self.assertEqual(sorted(files), ["ABC-123-1.srt", "ABC-123.srt"])
        self.assertEqual(files["ABC-123.srt"], cli.normalize_srt(
            big.decode())[0].encode())              # C 靠大小加分反超 A 排第一
        self.assertEqual(files["ABC-123-1.srt"], cli.normalize_srt(
            small.decode())[0].encode())            # A/D/B 大小两两相差 ≤0.3KB 只保留原分最高的 A
        bonus = cli.size_bonus(len(cli.normalize_srt(big.decode())[0].encode()))
        self.assertGreater(bonus, 6)  # 足以让 C（原分 100）反超 A（原分 106）
        self.assertIn(f"score={100 + bonus}(原100+大小{bonus})", res["detail"])

    def test_dedupe_by_size_clusters(self):
        def v(nbytes, score):
            return ({"score": score}, b"x" * nbytes, "utf-8", 1, "")
        kept, dropped = cli._dedupe_by_size(
            [v(1000, 90), v(1200, 80), v(2000, 70), v(2308, 60)])
        self.assertEqual(sorted(len(k[1]) for k in kept), [1000, 2308])  # 2000 与 2308 差 308B ≤1KB 同组
        self.assertEqual(dropped, 2)                # 1200 与 1000、2000 与 2308 均 ≤1KB 同组
        kept, _ = cli._dedupe_by_size([v(1000, 90), v(2024, 80)])
        self.assertEqual([len(k[1]) for k in kept], [1000])   # 相差恰 1024 → 同组取高分
        kept, _ = cli._dedupe_by_size([v(1000, 90), v(2025, 80)])
        self.assertEqual(sorted(len(k[1]) for k in kept), [1000, 2025])  # 相差 1025 → 都留
        kept, _ = cli._dedupe_by_size([v(1000, 90), v(1800, 80), v(2600, 70)])
        self.assertEqual(sorted(len(k[1]) for k in kept), [1000, 2600])  # 两两≤1024 才同组，不链式合并
        kept, _ = cli._dedupe_by_size([v(1000, 80), v(1000, 90)])
        self.assertEqual(kept[0][0]["score"], 90)   # 同大小取原分最高

    def test_non_chinese_candidate_filtered(self):
        en = _cand("ABC-123 English.srt", "en", True, "https://x/en.srt")
        res, files = self._run([en], {"https://x/en.srt": _make_srt(10)})
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("非中文/日语候选已剔除", res["detail"])
        self.assertEqual(files, {})

    def test_non_chinese_content_rejected(self):
        fake = _cand("ABC-123 简体.srt", "zh-CN", True, "https://x/f.srt")
        english = _make_srt(10, line="This is an English subtitle line")
        res, files = self._run([fake], {"https://x/f.srt": english})
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("非中文内容", res["detail"])
        self.assertEqual(files, {})

    def test_quality_problem_languages(self):
        self.assertIsNone(cli.quality_problem("这是中文台词" * 20))
        self.assertIn("非中文", cli.quality_problem("hello world this is english"))
        self.assertIn("日文", cli.quality_problem("あ" * 300 + "漢" * 100))
        self.assertIn("韩文", cli.quality_problem("한" * 100 + "漢" * 50))

    def test_size_bonus(self):
        self.assertEqual(cli.size_bonus(10 * 1024), 0)
        self.assertEqual(cli.size_bonus(50 * 1024), 3)
        self.assertEqual(cli.size_bonus(80 * 1024), 6)
        self.assertEqual(cli.size_bonus(110 * 1024), 9)
        self.assertEqual(cli.size_bonus(500 * 1024), 15)


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------------------------------------
# AVSubtitles（avsubtitles.com，2026-12-02 线上页面结构裁剪）
# ----------------------------------------------------------------------------
AVSUB_SEARCH = """
<html><body>
<a href="/movie44971/ipzz-508--karen-kaede-2025">IPZZ-508</a>
<a href="/movie44971/ipzz-508--karen-kaede-2025">dup</a>
<a href="/movie12345/ssni-497--someone-2023">SSNI-497</a>
</body></html>
"""

AVSUB_MOVIE = """
<table>
<tr><td><img class="language-flag" src="/icons/language_ja.svg" /></td>
<td><a class="link_button" href="/movie44971/ipzz-508--karen-kaede-2025/subtitles/ja/70001">Subtitles details</a></td>
<td>IPZZ-508 - Japanese</td></tr>
<tr><td><img class="language-flag" src="/icons/language_zh.svg" /></td>
<td><a class="link_button" href="/movie44971/ipzz-508--karen-kaede-2025/subtitles/zh/76395">Subtitles details</a></td>
<td>IPZZ-508 - Chinese</td></tr>
</table>
"""


def _avsub_detail(preview_text, duration="1:57:50", member="IPZZ-508.1.www-avsubtitles-com++BOT++.zh.srt"):
    return f"""
<html><body>
<div class="subtitles_content_label">Name:</div>
<div class="subtitles_content_value">IPZZ-508 - Chinese</div>
<div class="subtitles_content_label">Duration:</div>
<div class="subtitles_content_value">{duration}</div>
<div class="subtitles_content_label">Archive content:</div>
<div class="subtitles_content_value">{member}</div>
<form method="get" action="/download_page.php">
<input type="hidden" name="subid" value="76395" />
<input type="hidden" name="revid" value="20251204100627" />
</form>
<div class="subtitles_content_label">Preview:</div>
<div>{preview_text}</div>
</body></html>
""".encode("utf-8")


def _zip_bytes(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


class AvsubtitlesTest(unittest.TestCase):
    def test_parse_search_matches_code(self):
        paths = cli.parse_avsub_search(AVSUB_SEARCH, "IPZZ-508")
        self.assertEqual(paths, ["/movie44971/ipzz-508--karen-kaede-2025"])

    def test_parse_movie_zh_only(self):
        paths = cli.parse_avsub_movie(AVSUB_MOVIE)
        self.assertEqual(
            paths, ["/movie44971/ipzz-508--karen-kaede-2025/subtitles/zh/76395"])

    def test_parse_detail(self):
        d = cli.parse_avsub_detail(
            _avsub_detail("不好意思，我对负责的学生的升学指导格外投入").decode("utf-8"))
        self.assertEqual(d["subid"], "76395")
        self.assertEqual(d["revid"], "20251204100627")
        self.assertEqual(d["ext"], "srt")
        self.assertEqual(d["duration"], 7070)
        self.assertEqual(d["name"], "IPZZ-508 - Chinese")

    def test_detect_zh_script(self):
        self.assertEqual(
            cli._detect_zh_script("不好意思，我对负责的学生的升学指导格外投入"), "zh-CN")
        self.assertEqual(
            cli._detect_zh_script("不好意思，我對負責的學生的升學指導格外投入，這裡還沒結束"),
            "zh-TW")
        self.assertEqual(cli._detect_zh_script(""), "zh-CN")

    def test_maybe_unzip(self):
        srt = _make_srt(5)
        raw, ext = cli.maybe_unzip(_zip_bytes({"a.zh.srt": srt, "readme.txt": b"x"}), "srt")
        self.assertEqual((raw, ext), (srt, "srt"))
        raw, ext = cli.maybe_unzip(_zip_bytes({"a.ass": b"[Script Info]"}), "srt")
        self.assertEqual(ext, "ass")
        raw, ext = cli.maybe_unzip(b"plain srt bytes", "srt")
        self.assertEqual((raw, ext), (b"plain srt bytes", "srt"))
        raw, ext = cli.maybe_unzip(_zip_bytes({"only.txt": b"x"}), "srt")
        self.assertEqual(ext, "srt")  # 无字幕成员 → 原样返回，后续解析自然失败

    def test_search_flow(self):
        routes = {
            f"{cli.AVSUB_BASE}/search_results.php?search=IPZZ-508": AVSUB_SEARCH.encode(),
            f"{cli.AVSUB_BASE}/movie44971/ipzz-508--karen-kaede-2025": AVSUB_MOVIE.encode(),
            f"{cli.AVSUB_BASE}/movie44971/ipzz-508--karen-kaede-2025/subtitles/zh/76395":
                _avsub_detail("不好意思，我对负责的学生的升学指导格外投入"),
        }
        orig_sleep = cli.time.sleep
        cli.time.sleep = lambda s: None
        try:
            cands, err = cli.avsubtitles_search(FakeHttp(routes), "IPZZ-508")
        finally:
            cli.time.sleep = orig_sleep
        self.assertIsNone(err)
        self.assertEqual(len(cands), 1)
        c = cands[0]
        self.assertEqual(c["source"], "AVSubtitles")
        self.assertEqual(c["lang"], "zh-CN")
        self.assertEqual(c["duration"], 7070)
        self.assertEqual(
            c["url"],
            f"{cli.AVSUB_BASE}/download_sub.php?subid=76395&revid=20251204100627")
        self.assertEqual(
            c["pre_url"],
            f"{cli.AVSUB_BASE}/download_page.php?subid=76395&revid=20251204100627")
        self.assertEqual(c["referer"], c["pre_url"])

    def test_process_video_zip_download(self):
        srt = _make_srt(40)
        pre = f"{cli.AVSUB_BASE}/download_page.php?subid=76395&revid=20251204100627"
        url = f"{cli.AVSUB_BASE}/download_sub.php?subid=76395&revid=20251204100627"
        cand = {"source": "AVSubtitles", "name": "IPZZ-508 - Chinese",
                "lang": "zh-CN", "lang_explicit": True, "ext": "srt",
                "url": url, "pre_url": pre, "pre_referer": "https://x/detail",
                "referer": pre, "duration": 7070}
        orig = cli.avsubtitles_search
        cli.avsubtitles_search = lambda http, q: ([dict(cand)], None)
        try:
            with tempfile.TemporaryDirectory() as d:
                video = os.path.join(d, "IPZZ-508.mp4")
                open(video, "wb").close()
                opt = types.SimpleNamespace(
                    out_dir=None, tag_lang=False, keep=1, overwrite=False,
                    no_duration=True, source="avsubtitles",
                    prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                    min_score=90, dry_run=False, tries=3, bom=False, verbose=0)
                fake = FakeHttp({pre: b"<html>download page</html>",
                                 url: _zip_bytes({"IPZZ-508.zh.srt": srt})})
                res = cli.process_video(video, opt, fake)
                out = os.path.join(d, "IPZZ-508.srt")
                self.assertTrue(os.path.isfile(out))
                content = open(out, "rb").read()
        finally:
            cli.avsubtitles_search = orig
        self.assertEqual(res["status"], "OK")
        self.assertLess(fake.calls.index(pre), fake.calls.index(url))  # 先访问下载页再取文件
        self.assertIn("这是中文台词内容用于测试字幕".encode("utf-8"), content)


# ----------------------------------------------------------------------------
# -UC 文件名跳过（机主 2026-12-02 要求）
# ----------------------------------------------------------------------------
class UcSkipTest(unittest.TestCase):
    def test_is_uc_name(self):
        self.assertTrue(cli.is_uc_name("ABC-123-UC.mp4"))
        self.assertTrue(cli.is_uc_name("ABC-123-UC-4K.mp4"))
        self.assertTrue(cli.is_uc_name("abc-123-uc.mkv"))
        self.assertFalse(cli.is_uc_name("ABC-123.mp4"))
        self.assertFalse(cli.is_uc_name("ABC-123-UCA.mp4"))   # -UC 后接字母不算标记
        self.assertFalse(cli.is_uc_name("LUC-123.mp4"))

    def test_process_video_skips_uc(self):
        with tempfile.TemporaryDirectory() as d:
            video = os.path.join(d, "ABC-123-UC.mp4")
            open(video, "wb").close()
            opt = types.SimpleNamespace(
                out_dir=None, tag_lang=False, keep=3, overwrite=False,
                no_duration=True, source="javzimu",
                prefer_langs=["zh-CN", "zh-TW"], probe_limit=6,
                min_score=90, dry_run=False, tries=3, bom=False, verbose=0)
            res = cli.process_video(video, opt, FakeHttp({}))  # 调源即 KeyError
        self.assertEqual(res["status"], "SKIP")
        self.assertIn("-UC", res["detail"])
