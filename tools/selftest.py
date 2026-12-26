"""Loopback HTTP acceptance; no remote JM content is fetched by the test suite."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import http.client
import importlib.util
from io import BytesIO
from pathlib import Path
import re
import socket
import sys
from threading import Thread
from time import monotonic
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import app
import catalog
import images
import jm_source
from types import SimpleNamespace
from PIL import Image

OFFLINE_IMPORT = not ({"jmcomic", "jm_net"} & set(sys.modules))
HAS_ONLINE_DEPS = all(importlib.util.find_spec(name) is not None for name in ("jmcomic", "curl_cffi"))

spec = importlib.util.spec_from_file_location("probe", ROOT.parent / "gallery-nokia/tools/operamini_probe.py")
probe = importlib.util.module_from_spec(spec) if spec.origin and Path(spec.origin).is_file() else None
if probe:
    spec.loader.exec_module(probe)
UA = "Opera/9.80 (SpreadTrum; Opera Mini/4.4.34891/191.396) Presto/2.12.423"


def encode_image(fmt, width=64, height=96, color=(31, 79, 105), frames=1):
    if fmt == "GIF" and frames > 1:
        pictures = [Image.new("RGB", (width, height), color if index % 2 == 0 else (210, 220, 225))
                    for index in range(frames)]
        try:
            out = BytesIO()
            pictures[0].save(out, format="GIF", save_all=True, append_images=pictures[1:], duration=30)
            return out.getvalue()
        finally:
            for picture in pictures:
                picture.close()
    with Image.new("RGB", (width, height), color) as picture:
        out = BytesIO()
        picture.save(out, format=fmt)
        return out.getvalue()


PAGE_SHORT = encode_image("PNG", 900, 1200)
PAGE_LONG = encode_image("PNG", 900, 5400)
PUBLIC_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


class FakeImageResponse:
    def __init__(self, raw, fail=False):
        self.content = raw
        self.fail = fail

    def require_success(self):
        if self.fail:
            raise OSError("fixture image response failed")
        return self

    def to_decoded_image(self, **kwargs):
        with Image.open(BytesIO(self.content)) as image:
            image.load()
            return image.copy()


class FakeAuthExpired(Exception):
    pass


class FakeAccountPage:
    def __init__(self, items, total, folders=()):
        self.total = total
        self._items = items
        self._folders = folders

    def iter_id_title(self):
        return iter(self._items)

    def iter_folder_id_name(self):
        return iter(self._folders)


class FakeJmClient:
    def __init__(self):
        self.calls = []
        self.albums = {}
        self.photos = {}
        self.media = {}
        self.favorites = {}
        self.favorite_totals = {}
        self.folders = []
        self.history = {}
        self.history_total = 0
        self.login_fail = False
        self.favorite_fail = False
        self.history_fail = False
        self.expire_favorites = False
        self.expire_history = False

    def login(self, username, password):
        self.calls.append(("login", username, password))
        if self.login_fail:
            raise OSError("private login detail")

    def favorite_folder(self, page=1, folder_id="0"):
        self.calls.append(("favorite", page, folder_id))
        if self.expire_favorites:
            self.expire_favorites = False
            raise FakeAuthExpired()
        if self.favorite_fail:
            raise OSError("private favorites detail")
        items = self.favorites.get((folder_id, page), ())
        return FakeAccountPage(items, self.favorite_totals.get(folder_id, 0), self.folders)

    def watch_list(self, page=1):
        self.calls.append(("history", page))
        if self.expire_history:
            self.expire_history = False
            raise FakeAuthExpired()
        if self.history_fail:
            raise OSError("private history detail")
        return FakeAccountPage(self.history.get(page, ()), self.history_total)

    def add_album(self, wid, title, chapters, *, authors=None, tags=None):
        authors = list(authors) if authors is not None else ["作者 & 测试", "第二作者"]
        tags = list(tags) if tags is not None else ["标签", "<x>"]
        self.albums[wid] = SimpleNamespace(
            id=wid, title=title, author=authors[0] if authors else "", authors=authors, tags=tags,
            episode_list=[(photo_id, str(index), label, "")
                          for index, (photo_id, label) in enumerate(chapters, 1)],
        )

    def add_photo(self, photo_id, raw_pages):
        pages = []
        for index, item in enumerate(raw_pages, 1):
            if isinstance(item, tuple):
                raw, fail = item
            else:
                raw, fail = item, False
            page_url = f"https://example.test/media/photos/{photo_id}/{index}.jpg?fixture={index}"
            self.media[page_url] = (raw, fail)
            pages.append(SimpleNamespace(download_url=page_url, scramble_id="0"))
        self.photos[photo_id] = SimpleNamespace(
            photo_id=photo_id, page_arr=pages,
            create_image_detail=lambda index, pages=pages: pages[index],
        )

    def add_cover(self, wid, raw):
        cover_url = f"https://example.test/media/albums/{wid}.jpg"
        self.media[cover_url] = (raw, False)

    def get_album_detail(self, wid):
        self.calls.append(("album", wid))
        if wid == "502":
            raise OSError("private fixture detail")
        if wid in self.albums:
            return self.albums[wid]
        if wid in ("999", "404"):
            raise LookupError()
        if wid.startswith("4") and len(wid) == 3:
            return SimpleNamespace(id=wid, title=f"结果 {wid}", author="", tags=(),
                                   episode_list=[("301", "1", "第 1 章", "")])
        raise LookupError()

    def _search_result(self, marker, query, page, pairs=()):
        self.calls.append((marker, query, page))
        if query == "bad":
            raise OSError("private search detail")
        pairs = tuple(pairs)
        return SimpleNamespace(total=len(pairs), iter_id_title=lambda: iter(pairs))

    def search_site(self, query, page=1):
        pairs = (tuple((str(400 + index), f"结果 {index}") for index in range(1, 10))
                 if query == "分页" else ())
        return self._search_result("search", query, page, pairs)

    def search_tag(self, query, page=1):
        pairs = (tuple((str(400 + index), f"结果 {index}") for index in range(1, 10))
                 if query == "标签" else ())
        return self._search_result("search_tag", query, page, pairs)

    def search_author(self, query, page=1):
        pairs = (tuple((str(410 + index), f"作者结果 {index}") for index in (1, 2))
                 if query == "作者 & 测试" else ())
        return self._search_result("search_author", query, page, pairs)

    def get_photo_detail(self, photo_id, fetch_album=False):
        self.calls.append(("photo", photo_id, fetch_album))
        if photo_id not in self.photos:
            raise LookupError()
        return self.photos[photo_id]

    def get_jm_image(self, page_url):
        self.calls.append(("image", page_url))
        raw, fail = self.media[page_url]
        return FakeImageResponse(raw, fail=fail)


class FakeCurlResponse:
    encoding = "utf-8"

    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = dict(headers or {})
        self.cookies = {"AVS": "fixture"}
        self.iterated = False

    def iter_content(self):
        self.iterated = True
        yield self.content


class FakeCurlSession:
    def __init__(self, response, **kwargs):
        self.response = response
        self.init_kwargs = kwargs
        self.requests = []
        self.closed = False

    def request(self, method, page_url, **kwargs):
        self.requests.append((method, page_url, kwargs))
        return self.response

    def close(self):
        self.closed = True


class Smoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        demo = catalog.demo_works()[0]
        works = [demo, catalog.Work("102", "损坏样图", "", "", (catalog.Chapter("坏图", (ROOT / "data" / "missing.png",)),))]
        works.extend(replace(demo, id=str(i), title=f"分页测试 {i}") for i in range(103, 112))
        works.append(catalog.Work("112", "长章测试", "", "",
                                  (catalog.Chapter("长章", (1,) * 105),)))
        cls.server = app.Server(0, tuple(works))
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, path, method="GET", body=None, **extra):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            start = monotonic()
            conn.request(method, path, body, {"User-Agent": UA, "X-OperaMini-Features": "advanced", **extra})
            resp = conn.getresponse()
            data = resp.read()
            self.assertEqual(int(resp.getheader("Content-Length")), len(data))
            self.assertLess(monotonic() - start, 25)
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def page(self, path, code=200, cookie=None):
        extra = {"Cookie": cookie} if cookie else {}
        status, headers, raw = self.request(path, **extra)
        self.assertEqual(status, code)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertLess(len(raw), 15_000)
        txt = raw.decode()
        self.assertIn("body{width:234px;padding:3px", txt)
        self.assertNotRegex(txt, r"(?i)<script\b| javascript:|\son[a-z]+=|&amp;[a-z]+=|<link\b")
        if probe:
            self.assertFalse([x for x in probe.audit(txt) if x[0] == "违规"])
        return txt

    def test_home_and_errors(self):
        home = self.page("/")
        self.assertIn('method="post"', home)
        self.assertNotIn('href="/favorites"', home)
        self.assertNotIn('href="/history"', home)
        self.assertNotIn('href="/login"', home)
        self.page("/favorites", 404)
        self.page("/history", 404)
        self.page("/login", 404)
        self.page("/missing", 404)
        self.page("/read?id=101&c=3", 404)
        self.page("/read?id=101&m=other", 400)
        self.page("/search?q=%FF", 400)
        self.page("/search?" + urlencode({"tag": "旅行"}), 400)

    def test_app_import_stays_offline(self):
        self.assertTrue(OFFLINE_IMPORT)

    def test_unicode_prg(self):
        status, headers, raw = self.request("/search", "POST", urlencode({"q": "纸上远行"}),
                                            **{"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((status, raw), (302, b""))
        self.assertTrue(headers["Location"].isascii())
        self.assertIn("JM101", self.page(headers["Location"]))

    def test_id_and_pagination(self):
        found = self.page("/search?q=JM101")
        self.assertIn("JM101", found)
        self.assertNotIn("/cover?", found)
        self.assertIn("没有匹配", self.page("/search?q=JM999"))
        q = urlencode({"q": "分页测试"})
        self.assertIn("下一页", self.page("/search?" + q))
        self.assertNotIn("下一页", self.page("/search?" + q + "&p=2"))
        self.assertIn("返回搜索结果", self.page("/work?id=101&q=JM101&rp=1"))
        work = self.page("/work?id=101")
        self.assertNotIn("/search?tag=", work)
        self.assertNotIn("/search?author=", work)
        self.assertNotIn("/cover?", work)

    def test_waterfall_reader_and_modes(self):
        txt = self.page("/read?id=101&c=1")
        self.assertIn("直线瀑布流", txt)
        self.assertIn('src="/image?id=101&c=1&n=1&m=flow"', txt)
        self.assertIn('src="/image?id=101&c=1&n=2&m=flow"', txt)
        self.assertIn("第 1–2 页 / 共 2 页", txt)
        self.assertIn("回章节", txt)
        self.assertIn("试用原图", txt)
        self.assertNotIn("上一页", txt)
        self.assertNotIn("下一页", txt)
        self.assertNotIn("分段", txt)
        self.assertIn('href="/read?id=101&c=1&m=original"', txt)
        alt = self.page("/read?id=101&c=1&m=original")
        self.assertIn("原图模式", alt)
        self.assertIn('src="/image?id=101&c=1&n=1&m=original"', alt)
        self.assertNotIn("分段", alt)
        self.assertIn('href="/read?id=101&c=1&m=small"', alt)

    def test_flow_and_legacy_segments(self):
        status, headers, raw = self.request("/image?id=101&c=1&n=1&m=flow")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        with Image.open(BytesIO(raw)) as im:
            self.assertEqual(im.size, (220, 293))
        self.assertLessEqual(len(raw), 60 * 1024)
        status, headers, raw = self.request("/image?id=101&c=2&n=1&m=flow")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        with Image.open(BytesIO(raw)) as im:
            self.assertEqual(im.size, (220, 1320))
        self.assertLessEqual(len(raw), 60 * 1024)
        with patch.object(images, "flow", side_effect=AssertionError("original invoked flow")):
            status, headers, raw = self.request("/image?id=101&c=1&n=1&m=original")
        self.assertEqual((status, headers["Content-Type"], raw),
                         (200, "image/png", catalog.demo_page(1)))
        status, headers, raw = self.request("/image?id=101&c=2&n=1&m=small&s=2")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        with Image.open(BytesIO(raw)) as im:
            self.assertEqual((im.width, im.height), (220, 640))
        self.assertLessEqual(len(raw), 60 * 1024)

    def test_reader_page_chunking(self):
        first = self.page("/read?id=112&c=1")
        self.assertIn("直线瀑布流", first)
        self.assertIn("第 1–100 页 / 共 105 页", first)
        self.assertIn("下一段", first)
        self.assertIn("n=100&m=flow", first)
        self.assertNotIn("n=101&m=flow", first)
        second = self.page("/read?id=112&c=1&p=2")
        self.assertIn("第 101–105 页 / 共 105 页", second)
        self.assertIn("上一段", second)
        self.assertNotIn("下一段", second)
        self.assertIn("n=101&m=flow", second)
        self.page("/read?id=112&c=1&p=3", 404)

    def test_failure_does_not_redirect_or_embed(self):
        txt = self.page("/read?id=102&c=1")
        self.assertIn('src="/image?id=102&c=1&n=1&m=flow"', txt)
        self.assertIn("试用原图", txt)
        _, headers, raw = self.request("/image?id=102&c=1&n=1&m=flow")
        self.assertEqual(headers["X-Image-Fallback"], "1")
        self.assertNotIn("Location", headers)
        self.assertEqual(raw, images.PLACEHOLDER)

    def test_decoding_limits(self):
        with self.assertRaises(OSError):
            images.inspect(b"<html>not an image</html>")
        raw = catalog.demo_page(1)
        with self.assertRaises(OSError):
            images.inspect(raw[:len(raw)//2])
        with patch.object(images, "MAX_PIXELS", 10):
            images.inspect.cache_clear()
            with self.assertRaises(ValueError):
                images.inspect(raw)

    def test_no_duplicate_bind(self):
        with self.assertRaises(OSError):
            with app.Server(self.server.server_port, ()):
                pass

    def test_waterfall_eight_parallel_images(self):
        def fetch(n):
            conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
            try:
                conn.request("GET", f"/image?id=112&c=1&n={n}&m=flow", headers={"User-Agent": UA})
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(fetch, range(1, 9))), [200] * 8)

    def test_deadline_timer(self):
        with patch.object(app, "BUDGET", 0.2):
            with patch.object(catalog, "search", side_effect=lambda *_: self.wait_search()):
                start = monotonic()
                with self.assertRaises(http.client.RemoteDisconnected):
                    self.request("/search?q=JM101")
                self.assertLess(monotonic() - start, 0.9)

    @staticmethod
    def wait_search():
        from threading import Event
        Event().wait(0.45)
        return ()


class OnlineSmoke(unittest.TestCase):
    request = Smoke.request
    page = Smoke.page

    def setUp(self):
        self.client = FakeJmClient()
        self.client.add_album(
            "201", "自制 <联调>",
            [(str(300 + index), f"第 {index} 章" + (" <样例>" if index == 1 else ""))
             for index in range(1, 10)],
        )
        self.client.add_photo("301", [PAGE_SHORT, PAGE_LONG])
        self.client.add_photo("302", [b"not an image"])
        self.source = jm_source.JmSource(
            self.client, not_found=(LookupError,),
            cover_url=lambda wid: f"https://example.test/media/albums/{wid}.jpg")
        self.server = app.Server(0, (), source=self.source)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_home_number_search_and_cache(self):
        self.assertIn("JM 在线", self.page("/"))
        status, headers, _ = self.request(
            "/search", "POST", urlencode({"q": "ＪＭ０２０１"}),
            **{"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].isascii())
        result = self.page(headers["Location"])
        self.assertIn("JM201", result)
        self.assertIn('<img src="/cover?id=201" width="96" alt="封面">', result)
        work = self.page("/work?id=201")
        self.assertIn("自制 &lt;联调&gt;", work)
        self.assertIn("第 1 章 &lt;样例&gt;", work)
        self.assertNotIn("第 9 章", work)
        self.assertIn("1/2", work)
        self.assertIn('<img src="/cover?id=201" width="220" alt="封面">', work)
        self.assertIn("第 9 章", self.page("/work?id=201&p=2"))
        self.assertEqual([call for call in self.client.calls if call[0] == "album"], [("album", "201")])
        self.assertEqual([call for call in self.client.calls if call[0] == "image"], [])

    def test_keyword_search_pagination(self):
        query = urlencode({"q": "分页"})
        first = self.page("/search?" + query)
        self.assertIn("9 项", first)
        self.assertIn("结果 1", first)
        self.assertIn("结果 8", first)
        self.assertNotIn("结果 9", first)
        self.assertIn("1/2", first)
        self.assertIn("下一页", first)
        second = self.page("/search?" + query + "&p=2")
        self.assertIn("结果 9", second)
        self.assertNotIn("结果 8", second)
        self.assertIn("2/2", second)
        self.assertNotIn("下一页", second)
        self.assertEqual([call for call in self.client.calls if call[0] == "search"], [("search", "分页", 1)])

    def test_tag_author_search_and_preview_links(self):
        work = self.page("/work?id=201")
        for author in ("作者 & 测试", "第二作者"):
            author_link = app.url("/search", author=author)
            self.assertIn(f'href="{author_link}"', work)
        for tag in ("标签", "<x>"):
            tag_link = app.url("/search", tag=tag)
            self.assertIn(f'href="{tag_link}"', work)

        # The same text must not hit the site-search cache entry for tag searches.
        self.assertIn("没有匹配", self.page("/search?" + urlencode({"q": "标签"})))

        tag = "标签"
        tag_base = "/search?" + urlencode({"tag": tag})
        first = self.page(tag_base)
        self.assertIn("标签搜索结果", first)
        self.assertIn("标签：标签", first)
        self.assertIn("9 项", first)
        self.assertIn("结果 1", first)
        self.assertIn("结果 8", first)
        self.assertNotIn("结果 9", first)
        self.assertIn('<img src="/cover?id=401" width="96" alt="封面">', first)
        work_link = app.url("/work", id="401", tag=tag, rp=1)
        self.assertIn(f'href="{work_link}"', first)
        self.assertIn("下一页", first)
        second = self.page(tag_base + "&p=2")
        self.assertIn("结果 9", second)
        self.assertNotIn("结果 8", second)
        self.assertIn("2/2", second)
        self.assertNotIn("下一页", second)
        self.assertEqual([call for call in self.client.calls if call[0] == "search_tag"],
                         [("search_tag", tag, 1)])

        # A numeric tag is still a tag search, not a work-ID lookup.
        self.assertIn("没有匹配", self.page("/search?" + urlencode({"tag": "201"})))
        self.assertIn(("search_tag", "201", 1), self.client.calls)

        author = "作者 & 测试"
        author_page = self.page("/search?" + urlencode({"author": author}))
        self.assertIn("作者搜索结果", author_page)
        self.assertIn("2 项", author_page)
        self.assertIn("作者结果 1", author_page)
        self.assertIn("作者结果 2", author_page)
        self.assertNotIn("下一页", author_page)
        self.assertIn(f'href="{app.url("/work", id="411", author=author, rp=1)}"', author_page)
        self.assertEqual([call for call in self.client.calls if call[0] == "search_author"],
                         [("search_author", author, 1)])

        back_page = self.page(app.url("/work", id="201", author=author, rp=1))
        self.assertIn("返回搜索结果", back_page)
        self.assertIn(f'href="{app.url("/search", author=author, p=1)}"', back_page)
        self.page("/search?" + urlencode({"tag": tag, "q": "分页"}), 400)

    def test_search_covers_cached_without_thumbnail(self):
        self.client.add_cover("401", encode_image("JPEG", 64, 96))
        self.client.add_cover("402", encode_image("PNG", 80, 120))
        txt = self.page("/search?" + urlencode({"q": "分页"}))
        self.assertIn('<img src="/cover?id=401" width="96" alt="封面">', txt)
        self.assertNotIn("example.test", txt)
        with patch.object(images, "small", side_effect=AssertionError("cover used thumbnail")):
            status, headers, raw = self.request("/cover?id=401")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertNotIn("Location", headers)
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual((image.format, image.width, image.height), ("JPEG", 64, 96))
        status, headers, again = self.request("/cover?id=401")
        self.assertEqual((status, headers["Content-Type"], again), (200, "image/jpeg", raw))
        status, headers, png = self.request("/cover?id=402")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        with Image.open(BytesIO(png)) as image:
            self.assertEqual((image.format, image.width, image.height), ("JPEG", 80, 120))
        covers = [call for call in self.client.calls
                  if call[0] == "image" and "/media/albums/" in call[1]]
        self.assertEqual(covers, [
            ("image", "https://example.test/media/albums/401.jpg"),
            ("image", "https://example.test/media/albums/402.jpg"),
        ])
        status, headers, fallback = self.request("/cover?id=403")
        self.assertEqual((status, headers["X-Image-Fallback"]), (200, "1"))
        self.assertNotIn("Location", headers)
        self.assertEqual(fallback, images.PLACEHOLDER)

    def test_search_and_metadata_errors(self):
        self.assertIn("没有匹配", self.page("/search?" + urlencode({"q": "空"})))
        self.page("/search?" + urlencode({"q": "空"}) + "&p=2", 404)
        self.page("/work?id=999", 404)
        self.page("/work?id=201&p=3", 404)
        self.assertNotIn("private fixture detail", self.page("/work?id=502", 502))
        self.assertNotIn("private search detail", self.page("/search?" + urlencode({"q": "bad"}), 502))
        self.assertEqual([call for call in self.client.calls if call == ("album", "502")], [("album", "502")])
        self.assertEqual([call for call in self.client.calls if call == ("search", "bad", 1)],
                         [("search", "bad", 1)])

    def test_waterfall_reader_and_modes(self):
        txt = self.page("/read?id=201&c=1")
        self.assertIn("直线瀑布流", txt)
        self.assertIn('src="/image?id=201&c=1&n=1&m=flow"', txt)
        self.assertIn('src="/image?id=201&c=1&n=2&m=flow"', txt)
        self.assertIn("第 1–2 页 / 共 2 页", txt)
        self.assertIn("试用较大图", txt)
        self.assertIn("回章节", txt)
        self.assertNotIn("分段", txt)
        self.assertNotIn("上一页", txt)
        self.assertNotIn("下一页", txt)
        self.assertNotIn("example.test", txt)
        self.assertEqual([call for call in self.client.calls if call[0] == "image"], [])
        status, headers, raw = self.request("/image?id=201&c=1&n=2&m=flow")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertNotIn("Location", headers)
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual((image.width, image.height), (220, 1320))
        self.assertLessEqual(len(raw), 60 * 1024)

    def test_larger_mode_uses_decoded_jpeg(self):
        txt = self.page("/read?id=201&c=1&m=original")
        self.assertIn("较大图模式", txt)
        self.assertIn("切回瀑布流", txt)
        self.assertIn('src="/image?id=201&c=1&n=1&m=original"', txt)
        self.assertNotIn("分段", txt)
        status, headers, raw = self.request("/image?id=201&c=1&n=1&m=original")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertNotIn("Location", headers)
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual((image.format, image.width, image.height), ("JPEG", 900, 1200))

    def test_bad_image_falls_back_in_reader_and_image(self):
        txt = self.page("/read?id=201&c=2")
        self.assertIn('src="/image?id=201&c=2&n=1&m=flow"', txt)
        self.assertIn("试用较大图", txt)
        _, headers, raw = self.request("/image?id=201&c=2&n=1&m=flow")
        self.assertEqual(headers["X-Image-Fallback"], "1")
        self.assertNotIn("Location", headers)
        self.assertEqual(raw, images.PLACEHOLDER)

    def test_online_image_formats_and_limits(self):
        client = FakeJmClient()
        client.add_photo("901", [
            encode_image("JPEG"), encode_image("PNG"), encode_image("WEBP"), encode_image("GIF"),
            encode_image("GIF", 8, 8, frames=2),
        ])
        source = jm_source.JmSource(client, not_found=(LookupError,))
        for number in range(1, 5):
            with self.subTest(number=number):
                data = source.read_page("901", number)
                self.assertTrue(data.startswith(b"\xff\xd8"))
                with Image.open(BytesIO(data)) as image:
                    self.assertEqual(image.format, "JPEG")
        with self.assertRaises(jm_source.SourceError):
            source.read_page("901", 5)
        client = FakeJmClient()
        client.add_photo("902", [encode_image("PNG", 64, 64)])
        source = jm_source.JmSource(client, not_found=(LookupError,))
        with patch.object(images, "MAX_PIXELS", 10):
            with self.assertRaises(jm_source.SourceError):
                source.read_page("902", 1)

    @unittest.skipUnless(importlib.util.find_spec("jmcomic"), "optional jmcomic dependency not installed")
    def test_installed_album_entity_over_loopback(self):
        from jmcomic import JmAlbumDetail

        self.client.albums["201"] = JmAlbumDetail(
            album_id="201", scramble_id="0", name="自制实体",
            episode_list=[("301", "1", "实体章节", "")], page_count=1,
            pub_date="", update_date="", likes="0", views="0", comment_count="0",
            works=[], actors=[], authors=[], tags=[])
        self.assertIn("自制实体", self.page("/search?q=JM201"))
        self.assertIn("实体章节", self.page("/work?id=201"))


class AccountSmoke(unittest.TestCase):
    request = Smoke.request
    page = Smoke.page

    def setUp(self):
        self.client = FakeJmClient()
        self.client.favorites = {
            ("0", 1): [(str(600 + index), f"收藏 {index}") for index in range(1, 21)],
            ("0", 2): [("621", "收藏 21")],
            ("7", 1): [("701", "文件夹作品")],
        }
        self.client.favorite_totals = {"0": 21, "7": 1}
        self.client.folders = [("7", "稍后再看"), ("8", "文件夹 <x>")]
        self.client.history = {
            1: [(str(700 + index), f"历史 {index}") for index in range(1, 21)],
            2: [("721", "历史 21")],
        }
        self.client.history_total = 21
        self.source = jm_source.JmSource(
            self.client, not_found=(LookupError,), auth_expired=(FakeAuthExpired,))
        self.server = app.Server(0, (), source=self.source)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def login(self, *, username="fixture-user", password="fixture-password",
              next_path="/favorites", origin=None):
        extra = {"Content-Type": "application/x-www-form-urlencoded"}
        if origin is not None:
            extra["Origin"] = origin
        return self.request(
            "/login", "POST",
            urlencode({"username": username, "password": password, "next": next_path}),
            **extra)

    def test_home_gate_and_login_form(self):
        home = self.page("/")
        self.assertIn("JM 在线", home)
        self.assertIn('href="/favorites"', home)
        self.assertIn('href="/history"', home)
        self.assertIn('href="/login"', home)
        self.assertIn("登录后可查看收藏夹和历史记录", home)
        self.assertNotIn('href="/logout"', home)
        self.assertNotIn("JM_USERNAME", home)
        self.assertNotIn("JM_PASSWORD", home)
        self.assertEqual(self.client.calls, [])

        for path, location in (
            ("/favorites", "/login?next=%2Ffavorites"),
            ("/history?p=2", "/login?next=%2Fhistory%3Fp%3D2"),
        ):
            with self.subTest(path=path):
                status, headers, raw = self.request(path)
                self.assertEqual(status, 302)
                self.assertEqual(headers["Location"], location)
                self.assertEqual(raw, b"")
        self.assertEqual(self.client.calls, [])

        form = self.page("/login?next=%2Ffavorites")
        self.assertIn('method="post"', form)
        self.assertIn('action="/login"', form)
        self.assertIn('name="username"', form)
        self.assertIn('name="password"', form)
        self.assertIn('type="password"', form)
        self.assertIn('value="/favorites"', form)
        self.assertIn("登录后可以查看", form)
        self.assertNotIn("private login detail", form)

        form = self.page("/login?next=%2F%2Fevil.example")
        self.assertIn('value="/"', form)
        self.assertNotIn("evil.example", form)

    def test_web_login_and_favorites(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        status, headers, raw = self.login(next_path="/favorites", origin=origin)
        self.assertEqual((status, raw), (303, b""))
        self.assertEqual(headers["Location"], "/favorites")
        cookie = headers["Set-Cookie"]
        for part in ("HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={app.SESSION_TTL}"):
            self.assertIn(part, cookie)
        self.assertNotIn("Secure", cookie)
        jar = cookie.split(";", 1)[0]
        self.assertTrue(jar.startswith("jm_session="))
        self.assertTrue(self.source.logged_in)
        self.assertEqual(self.client.calls, [("login", "fixture-user", "fixture-password")])

        first = self.page("/favorites", cookie=jar)
        self.assertIn("<strong>全部</strong>", first)
        self.assertIn("21 项", first)
        self.assertIn("收藏 1", first)
        self.assertIn("收藏 20", first)
        self.assertNotIn("收藏 21", first)
        self.assertIn("1/2", first)
        self.assertIn("下一页", first)
        self.assertIn('href="/favorites?folder=7"', first)
        self.assertIn("文件夹 &lt;x&gt;", first)
        self.assertIn('<img src="/cover?id=601" width="96" alt="封面">', first)
        self.assertIn('<img src="/cover?id=620" width="96" alt="封面">', first)
        self.assertEqual(first.count('<img src="/cover?id='), 20)
        self.assertNotIn("cover?id=621", first)
        self.assertEqual([call for call in self.client.calls if call[0] == "login"], [
            ("login", "fixture-user", "fixture-password"),
        ])

        second = self.page("/favorites?p=2", cookie=jar)
        self.assertIn("收藏 21", second)
        self.assertNotIn("收藏 20", second)
        self.assertIn("2/2", second)
        self.assertIn("上一页", second)
        self.assertIn('<img src="/cover?id=621" width="96" alt="封面">', second)
        self.assertEqual([call for call in self.client.calls if call[0] == "favorite"], [
            ("favorite", 1, "0"), ("favorite", 1, "0"), ("favorite", 2, "0"),
        ])

        folder = self.page("/favorites?folder=7", cookie=jar)
        self.assertIn("文件夹作品", folder)
        self.assertIn('<img src="/cover?id=701" width="96" alt="封面">', folder)
        self.assertIn("<strong>稍后再看</strong>", folder)
        self.assertIn("1/1", folder)
        self.assertNotIn("下一页", folder)
        self.assertEqual(self.client.calls[-1], ("favorite", 1, "7"))
        self.assertEqual([call for call in self.client.calls if call[0] == "login"], [
            ("login", "fixture-user", "fixture-password"),
        ])
        self.assertEqual([call for call in self.client.calls if call[0] == "image"], [])

        status, headers, raw = self.request("/login?next=%2Fhistory", **{"Cookie": jar})
        self.assertEqual((status, headers["Location"]), (302, "/history"))

        logged_home = self.page("/", cookie=jar)
        self.assertIn("已登录 JM 账号", logged_home)
        self.assertIn('action="/logout"', logged_home)
        self.assertNotIn('href="/login"', logged_home)

        self.page("/favorites?folder=bad", 400, cookie=jar)
        self.page("/favorites?p=3", 404, cookie=jar)

    def test_history_pagination(self):
        status, headers, raw = self.login(next_path="/history")
        self.assertEqual((status, raw), (303, b""))
        jar = headers["Set-Cookie"].split(";", 1)[0]

        first = self.page("/history", cookie=jar)
        self.assertIn("历史记录", first)
        self.assertIn("21 项", first)
        self.assertIn("历史 1", first)
        self.assertIn("历史 20", first)
        self.assertNotIn("历史 21", first)
        self.assertIn("1/2", first)
        self.assertIn("下一页", first)
        self.assertIn('<img src="/cover?id=701" width="96" alt="封面">', first)
        self.assertIn('<img src="/cover?id=720" width="96" alt="封面">', first)
        self.assertEqual(first.count('<img src="/cover?id='), 20)
        self.assertNotIn("cover?id=721", first)

        second = self.page("/history?p=2", cookie=jar)
        self.assertIn("历史 21", second)
        self.assertIn("2/2", second)
        self.assertIn("上一页", second)
        self.assertIn('<img src="/cover?id=721" width="96" alt="封面">', second)
        self.assertEqual([call for call in self.client.calls if call[0] == "login"], [
            ("login", "fixture-user", "fixture-password"),
        ])
        self.assertEqual([call for call in self.client.calls if call[0] == "history"], [
            ("history", 1), ("history", 1), ("history", 2),
        ])
        self.assertEqual([call for call in self.client.calls if call[0] == "image"], [])

    def test_login_failure_origin_and_bad_form(self):
        self.client.login_fail = True
        status, headers, raw = self.login()
        self.assertEqual(status, 401)
        txt = raw.decode()
        self.assertIn('name="password"', txt)
        self.assertIn("登录失败", txt)
        self.assertNotIn("fixture-password", txt)
        self.assertNotIn("private login detail", txt)
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.client.calls, [("login", "fixture-user", "fixture-password")])
        self.assertFalse(self.source.logged_in)

        self.client.calls.clear()
        self.client.login_fail = False
        status, headers, raw = self.login(origin="http://evil.example")
        self.assertEqual(status, 403)
        self.assertIn("请从本站页面提交", raw.decode())
        self.assertEqual(self.client.calls, [])

        body = urlencode({"username": "fixture-user", "next": "/favorites"})
        status, headers, raw = self.request(
            "/login", "POST", body, **{"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 400)
        self.assertEqual(self.client.calls, [])

    def test_logout_and_single_session(self):
        status, headers, raw = self.login()
        self.assertEqual(status, 303)
        jar1 = headers["Set-Cookie"].split(";", 1)[0]
        status, headers, raw = self.login()
        self.assertEqual(status, 303)
        jar2 = headers["Set-Cookie"].split(";", 1)[0]
        self.assertNotEqual(jar1, jar2)

        status, headers, raw = self.request("/favorites", **{"Cookie": jar1})
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/login?next=%2Ffavorites")
        self.page("/favorites", cookie=jar2)

        origin = f"http://127.0.0.1:{self.server.server_port}"
        status, headers, raw = self.request(
            "/logout", "POST", "",
            **{"Cookie": jar2, "Origin": origin,
               "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/")
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertFalse(self.source.logged_in)

        status, headers, raw = self.request("/favorites", **{"Cookie": jar2})
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/login?next=%2Ffavorites")

    def test_expired_login_relogin_and_clear(self):
        status, headers, raw = self.login()
        self.assertEqual(status, 303)
        jar = headers["Set-Cookie"].split(";", 1)[0]
        self.client.expire_favorites = True
        txt = self.page("/favorites", cookie=jar)
        self.assertIn("收藏 1", txt)
        self.assertEqual([call for call in self.client.calls if call[0] == "login"], [
            ("login", "fixture-user", "fixture-password"),
            ("login", "fixture-user", "fixture-password"),
        ])
        self.assertEqual([call for call in self.client.calls if call[0] == "favorite"], [
            ("favorite", 1, "0"), ("favorite", 1, "0"),
        ])
        self.assertTrue(self.source.logged_in)

        self.client.calls.clear()
        self.client.login_fail = True
        self.client.expire_favorites = True
        status, headers, raw = self.request("/favorites", **{"Cookie": jar})
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/login?next=%2Ffavorites")
        self.assertFalse(self.source.logged_in)
        self.assertEqual([call[0] for call in self.client.calls], ["favorite", "login"])
        form = self.page("/login?next=%2Ffavorites")
        self.assertIn('value="/favorites"', form)

    def test_safe_next(self):
        status, headers, raw = self.login(next_path="https://evil.example")
        self.assertEqual((status, raw), (303, b""))
        self.assertEqual(headers["Location"], "/")
        jar = headers["Set-Cookie"].split(";", 1)[0]
        status, headers, raw = self.request("/login?next=%2Fhistory", **{"Cookie": jar})
        self.assertEqual((status, headers["Location"]), (302, "/history"))

        status, headers, raw = self.login(next_path="/%2F%2Fevil.example")
        self.assertEqual((status, raw), (303, b""))
        self.assertEqual(headers["Location"], "/")


@unittest.skipUnless(HAS_ONLINE_DEPS, "optional jmcomic/curl_cffi dependencies not installed")
class TransportSmoke(unittest.TestCase):
    def test_url_policy(self):
        import jm_net

        bad_urls = (
            "http://example.com/",
            "https://user:password@example.com/",
            "https://example.com:8443/",
            "https://localhost/",
            "https://127.0.0.1/",
            "https://[::1]/",
            "https://10.0.0.1/",
            "https://169.254.169.254/",
        )
        for page_url in bad_urls:
            with self.subTest(url=page_url):
                with self.assertRaises(jm_net.NetworkPolicyError):
                    jm_net.validate_url(page_url, resolve=False)
        with patch.object(jm_net.socket, "getaddrinfo", return_value=PUBLIC_DNS):
            jm_net.validate_url("https://example.com")
        with patch.object(jm_net.socket, "getaddrinfo",
                          return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]):
            with self.assertRaises(jm_net.NetworkPolicyError):
                jm_net.validate_url("https://example.com")
        with patch.object(jm_net.socket, "getaddrinfo", side_effect=OSError("dns")):
            with self.assertRaises(jm_net.NetworkPolicyError):
                jm_net.validate_url("https://example.com")

    def test_postman_redirect_contract(self):
        import jm_net

        created = []
        responses = [FakeCurlResponse(302, b"", {"location": "/final"}),
                     FakeCurlResponse(200, b"ok")]

        def factory(**kwargs):
            session = FakeCurlSession(responses.pop(0), **kwargs)
            created.append(session)
            return session

        with patch.object(jm_net.curl_requests, "Session", side_effect=factory), \
             patch.object(jm_net.socket, "getaddrinfo", return_value=PUBLIC_DNS):
            response = jm_net.GuardedPostman({"timeout": 3, "proxies": {}}).get("https://example.com/start")
        self.assertEqual((response.status_code, response.url, response.redirect_count, response.content),
                         (200, "https://example.com/final", 1, b"ok"))
        self.assertEqual(len(created), 2)
        self.assertTrue(all(session.closed for session in created))
        self.assertEqual(created[0].init_kwargs, {"impersonate": "chrome", "trust_env": False})
        self.assertFalse(created[0].requests[0][2]["allow_redirects"])
        self.assertIs(created[0].requests[0][2]["verify"], True)
        self.assertIs(created[0].requests[0][2]["stream"], True)
        self.assertEqual(created[0].requests[0][2]["proxies"], {})
        self.assertEqual(created[0].requests[0][2]["timeout"], 3)
        self.assertFalse(created[0].response.iterated)
        self.assertTrue(created[1].response.iterated)

    def test_postman_response_and_redirect_limits(self):
        import jm_net

        created = []

        def factory_for(response):
            def factory(**kwargs):
                session = FakeCurlSession(response, **kwargs)
                created.append(session)
                return session
            return factory

        with patch.object(jm_net.curl_requests, "Session", side_effect=factory_for(FakeCurlResponse(200, b"12345"))), \
             patch.object(jm_net.socket, "getaddrinfo", return_value=PUBLIC_DNS), \
             patch.object(jm_net, "MAX_METADATA_BYTES", 4):
            with self.assertRaises(jm_net.NetworkPolicyError):
                jm_net.GuardedPostman({"timeout": 3, "proxies": {}}).get("https://example.com/")
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

        created.clear()
        with patch.object(jm_net.curl_requests, "Session",
                          side_effect=factory_for(FakeCurlResponse(302, b"", {"location": "https://127.0.0.1/"}))), \
             patch.object(jm_net.socket, "getaddrinfo", return_value=PUBLIC_DNS):
            with self.assertRaises(jm_net.NetworkPolicyError):
                jm_net.GuardedPostman({"timeout": 3, "proxies": {}}).get("https://example.com/")
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

        created.clear()
        redirects = [FakeCurlResponse(302, b"", {"location": "/next"}) for _ in range(4)]

        def redirect_factory(**kwargs):
            session = FakeCurlSession(redirects.pop(0), **kwargs)
            created.append(session)
            return session

        with patch.object(jm_net.curl_requests, "Session", side_effect=redirect_factory), \
             patch.object(jm_net.socket, "getaddrinfo", return_value=PUBLIC_DNS):
            with self.assertRaises(jm_net.NetworkPolicyError):
                jm_net.GuardedPostman({"timeout": 3, "proxies": {}}).get("https://example.com/")
        self.assertEqual(len(created), 4)
        self.assertTrue(all(session.closed for session in created))

    def test_client_configuration_and_lazy_source(self):
        import jm_net

        with patch.object(jm_net, "disable_jm_log") as disable, \
             patch.object(jm_net.JmModuleConfig, "FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN", True), \
             patch.object(jm_net.JmModuleConfig, "DEFAULT_PROXIES",
                          {"http": "http://proxy.invalid:3128", "https": "http://proxy.invalid:3128"}), \
             patch.object(jm_net.JmOption, "new_jm_client", lambda self: self):
            option = jm_net.create_client(["https://example.com/"], timeout=3, retry_times=2)
            self.assertFalse(jm_net.JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN)
        disable.assert_called_once()
        self.assertEqual(option.client.impl, "api")
        self.assertEqual(option.client.domain, ["https://example.com"])
        self.assertEqual(option.client.retry_times, 2)
        self.assertEqual(option.client.postman.type, jm_net.POSTMAN_KEY)
        self.assertEqual(option.client.postman.meta_data["timeout"], 3.0)
        self.assertEqual(dict(option.client.postman.meta_data["proxies"]), {})

        with patch.object(jm_net.JmModuleConfig, "DOMAIN_API_LIST", ["example.com", "https://already.example"]), \
             patch.object(jm_net.JmOption, "new_jm_client", lambda self: self):
            default_option = jm_net.create_client(timeout=3, retry_times=1)
        self.assertEqual(default_option.client.domain, ["https://example.com", "https://already.example"])

        with patch.object(jm_net, "create_client", side_effect=AssertionError("eager client")):
            source = jm_source.make_online_source(domains=["https://example.com"])
            self.assertFalse(source.logged_in)
            self.assertIsNone(source.client.client)


class DownloadSmoke(unittest.TestCase):
    def test_download_layout_resume_and_failure(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import download

        class FakeSource:
            def __init__(self):
                self.fail = True

            def lookup(self, wid):
                return catalog.Work(wid, "标题", "", "", (
                    catalog.Chapter("第 1 话", (), "11"),
                    catalog.Chapter("a/b", (), "12"),
                ))

            def page_count(self, photo_id):
                return 2 if photo_id == "11" else 1

            def read_page(self, photo_id, page):
                if self.fail and photo_id == "12":
                    raise jm_source.SourceError("image unavailable")
                return b"\xff\xd8\xff\xe0" + bytes([page])

        files = {}
        dirs = {()}

        class FakePath:
            def __init__(self, value):
                if isinstance(value, FakePath):
                    self.parts = value.parts
                elif isinstance(value, tuple):
                    self.parts = value
                else:
                    self.parts = (str(value),)

            def __truediv__(self, other):
                return FakePath(self.parts + (str(other),))

            @property
            def name(self):
                return self.parts[-1]

            def with_name(self, name):
                return FakePath(self.parts[:-1] + (name,))

            def mkdir(self, parents=False, exist_ok=False):
                if parents:
                    for index in range(1, len(self.parts) + 1):
                        dirs.add(self.parts[:index])
                else:
                    if self.parts[:-1] not in dirs:
                        raise FileNotFoundError(self.parts)
                    if self.parts in dirs and not exist_ok:
                        raise FileExistsError(self.parts)
                    dirs.add(self.parts)

            def write_bytes(self, data):
                if self.parts[:-1] not in dirs:
                    raise FileNotFoundError(self.parts)
                files[self.parts] = bytes(data)

            def is_file(self):
                return self.parts in files

            def exists(self):
                return self.parts in files or self.parts in dirs

            def stat(self):
                return SimpleNamespace(st_size=len(files[self.parts]))

            def unlink(self):
                try:
                    del files[self.parts]
                except KeyError as exc:
                    raise FileNotFoundError(self.parts) from exc

        def replace(source, target):
            files[target.parts] = files.pop(source.parts)

        with patch.object(download, "Path", FakePath), patch.object(download.os, "replace", replace):
            source = FakeSource()
            result = download.download_work(source, "jm350234", "内存输出", say=lambda _: None)
            self.assertEqual((result.chapters, result.pages, result.downloaded,
                              result.skipped, len(result.failed)), (2, 3, 2, 0, 1))
            first = result.root / "01_第 1 话"
            second = result.root / "02_a_b"
            self.assertEqual(files[first.parts + ("001.jpg",)][-1], 1)
            self.assertEqual(files[first.parts + ("002.jpg",)][-1], 2)
            self.assertNotIn(second.parts + ("001.jpg",), files)

            source.fail = False
            result = download.download_work(source, "350234", "内存输出", say=lambda _: None)
            self.assertEqual((result.downloaded, result.skipped, len(result.failed)),
                             (1, 2, 0))
            self.assertEqual(files[second.parts + ("001.jpg",)][-1], 1)
            self.assertEqual(len([part for part in files if part[-1].endswith(".jpg")]), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
