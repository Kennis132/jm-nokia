"""Loopback-only, read-only Nokia reader with optional guarded HTTPS online source."""
import argparse
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import socket
import sys
from threading import BoundedSemaphore, Lock, Timer
from time import monotonic
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from PIL import Image
import catalog
import images
import jm_source

BUDGET = 25
PAGE_SIZE = 8
READ_PART = 100
MAX_HTML = 15_000
SESSION_TTL = 8 * 60 * 60
SESSION_COOKIE = "jm_session"
LOGIN_USERNAME_LIMIT = 128
LOGIN_PASSWORD_LIMIT = 256
SEARCH_KEYS = ("q", "tag", "author")
SEARCH_LIMITS = {"q": 64, "tag": jm_source.TAG_AUTHOR_TEXT_LIMIT,
                 "author": jm_source.TAG_AUTHOR_TEXT_LIMIT}
SEARCH_TITLES = {"q": "搜索结果", "tag": "标签搜索结果", "author": "作者搜索结果"}
SEARCH_NAMES = {"q": "", "tag": "标签", "author": "作者"}
IMAGE_ERRORS = (OSError, ValueError, SyntaxError, IndexError, Image.DecompressionBombError)
IMAGE_FAILURES = IMAGE_ERRORS + (jm_source.SourceError,)
CSS = ('body{width:234px;padding:3px;margin:0;color:#202b31;background:#fff;font-size:15px}'
       'h1{font-size:19px;margin:6px 0}p{margin:7px 0}a{color:#075471}'
       '.bar{background:#eaf1f2;padding:6px}.list{border-bottom:1px solid #ccd5d9;padding:6px 0}'
       '.note{color:#43545a;font-size:13px}input{margin:3px 0}img{display:block;margin:4px 0}'
       '.flow img{max-width:220px;height:auto;margin:0}')


def url(path, **args):
    return path + ("?" + urlencode(args, quote_via=quote) if args else "")


def link(href, label):
    return f'<a href="{href}">{escape(label)}</a>'


def text(value):
    return escape(re.sub(r"\S{36}(?=\S)", r"\g<0> ", value))


def html(title, body):
    raw = (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=240"><title>{escape(title)}</title>'
           f'<style>{CSS}</style></head><body><div class="bar">'
           f'{link("/", "JM Nokia")}　只读</div><h1>{text(title)}</h1>{body}</body></html>').encode()
    if len(raw) >= MAX_HTML:
        raise ValueError("HTML budget exceeded")
    return raw


class PageError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


class Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port, works, *, source=None):
        self.source = source
        self.works = works
        self.by_id = {w.id: w for w in works}
        self.slots = BoundedSemaphore(8)
        self.sessions = {}
        self.session_lock = Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def create_session(self):
        token = secrets.token_urlsafe(32)
        with self.session_lock:
            self.sessions.clear()
            self.sessions[token] = monotonic() + SESSION_TTL
        return token

    def session_valid(self, token):
        now = monotonic()
        with self.session_lock:
            deadline = self.sessions.get(token)
            if deadline is None:
                return False
            if deadline <= now:
                del self.sessions[token]
                return False
            return True

    def drop_sessions(self):
        with self.session_lock:
            self.sessions.clear()

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                # Avoid a TCP reset that would hide the response if headers are already queued.
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nRetry-After: 2\r\nContent-Type: text/plain\r\nContent-Length: 4\r\n\r\nBusy")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "JM-Nokia/0.1"

    def setup(self):
        self.started = monotonic()
        self.request.settimeout(5)
        super().setup()

    def handle(self):
        timer = Timer(BUDGET, self.expire)
        timer.daemon = True
        timer.start()
        try:
            super().handle()
        finally:
            timer.cancel()

    def expire(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def log_message(self, format, *args):
        pass  # Do not log URLs or searches.

    def emit(self, status, kind, body=b"", **headers):
        remaining = BUDGET - (monotonic() - self.started)
        if remaining <= 0 and status != 504:
            status, kind = 504, "text/html; charset=utf-8"
            body, headers = html("请求超时", '<p>请返回后重试。</p>'), {}
        self.connection.settimeout(min(5, max(0.1, remaining)))
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def page(self, title, body, status=200):
        self.emit(status, "text/html; charset=utf-8", html(title, body))

    def error_page(self, error):
        self.page("无法打开", f'<p>{escape(error.message)}</p><p>{link("/", "返回首页")}</p>', error.status)

    def do_POST(self):
        try:
            if len(self.path) > 2048 or not self.path.startswith("/") or self.path.startswith("//"):
                raise PageError(400, "地址格式不正确。")
            path = urlsplit(self.path).path
            if path == "/logout":
                if self.server.source is None:
                    raise PageError(404, "没有这个页面。")
                if not self.same_origin():
                    raise PageError(403, "请从本站页面提交。")
                self.logout()
                return
            if path == "/login":
                if self.server.source is None:
                    raise PageError(404, "没有这个页面。")
                if not self.same_origin():
                    raise PageError(403, "请从本站页面提交。")
                self.login_post(self.read_form())
                return
            if path != "/search":
                raise PageError(404, "没有这个页面。")
            fields = self.read_form()
            query = self.query(fields)
            self.emit(302, "text/plain; charset=utf-8", Location=url("/search", q=query))
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        except PageError as e:
            self.error_page(e)
        except jm_source.AccountLoginError:
            self.error_page(PageError(502, "登录 JM 账户失败，请稍后重试。"))
        except jm_source.SourceError:
            self.error_page(PageError(502, "账号服务暂不可用。"))
        except (UnicodeError, ValueError):
            self.error_page(PageError(400, "请求格式不正确。"))

    def read_form(self):
        if (self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or self.headers.get("Transfer-Encoding")):
            raise PageError(415, "请使用网页表单提交。")
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,4}", length) or not 0 < int(length) <= 2048:
            raise PageError(400, "请填写网页表单。")
        return parse_qs(self.rfile.read(int(length)).decode("ascii"),
                        max_num_fields=8, errors="strict")

    def same_origin(self):
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = self.headers.get("Host", "")
        return bool(host) and origin == f"http://{host}"

    def session_token(self):
        raw = self.headers.get("Cookie")
        if not raw or len(raw) > 4096:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except CookieError:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else None

    def session_valid(self):
        token = self.session_token()
        return token is not None and self.server.session_valid(token)

    def logged_in(self):
        return (self.session_valid() and self.server.source is not None
                and self.server.source.logged_in)

    @staticmethod
    def session_cookie(token, max_age):
        return (f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                f"Max-Age={max_age}")

    def redirect(self, location, status=303, cookie=None):
        headers = {"Location": location}
        if cookie is not None:
            headers["Set-Cookie"] = cookie
        self.emit(status, "text/plain; charset=utf-8", **headers)

    @staticmethod
    def next_target(value):
        if not isinstance(value, str) or not value or len(value) > 512:
            return "/"
        if any(ord(c) < 33 or ord(c) > 126 or c == "\\" for c in value):
            return "/"
        decoded = unquote(value)
        if (decoded.startswith("//") or any(
                ord(c) < 33 or ord(c) > 126 or c == "\\" for c in decoded)):
            return "/"
        if not value.startswith("/") or value.startswith("//"):
            return "/"
        target = urlsplit(value)
        if target.scheme or target.netloc:
            return "/"
        path = unquote(target.path)
        if (path.startswith("//") or path in ("/login", "/logout")
                or any(part in (".", "..") for part in path.split("/"))):
            return "/"
        return value

    def require_login(self):
        if self.logged_in():
            return True
        self.redirect(url("/login", next=self.next_target(self.path)), 302)
        return False

    def login_form(self, error="", next_path="/", status=200):
        next_path = self.next_target(next_path)
        message = f'<p class="note">{escape(error)}</p>' if error else ""
        body = (
            f'{message}<p>登录后可以查看 JM 收藏夹和观看历史。凭证只保存在服务进程内存，'
            '不写入页面或磁盘；退出登录会清除。</p>'
            '<form method="post" action="/login">'
            '<label for="username">账号</label><br>'
            f'<input id="username" name="username" type="text" size="15" '
            f'maxlength="{LOGIN_USERNAME_LIMIT}">'
            '<br><label for="password">密码</label><br>'
            f'<input id="password" name="password" type="password" size="15" '
            f'maxlength="{LOGIN_PASSWORD_LIMIT}">'
            f'<input type="hidden" name="next" value="{escape(next_path)}">'
            '<br><input type="submit" value="登录"></form>'
        )
        self.page("登录 JM 账号", body, status)

    def login_get(self, args):
        if self.server.source is None:
            raise PageError(404, "登录只支持在线模式。")
        next_path = self.next_target(args.get("next", ["/"])[0])
        if self.logged_in():
            self.redirect(next_path, 302)
            return
        self.login_form(next_path=next_path)

    def login_post(self, fields):
        username = fields.get("username", [""])[0].strip()
        password = fields.get("password", [""])[0]
        next_path = self.next_target(fields.get("next", ["/"])[0])
        if not username or not password:
            self.login_form("请输入账号和密码。", next_path, 400)
            return
        if (len(username) > LOGIN_USERNAME_LIMIT or len(password) > LOGIN_PASSWORD_LIMIT
                or any(ord(c) < 32 or ord(c) == 127 for c in username + password)):
            self.login_form("账号或密码格式不正确。", next_path, 400)
            return
        if self.logged_in():
            self.redirect(next_path, 303)
            return
        try:
            self.server.source.login(username, password)
        except jm_source.AccountLoginError:
            self.login_form("登录失败，请检查账号和密码后重试。", next_path, 401)
            return
        token = self.server.create_session()
        self.redirect(next_path, 303, cookie=self.session_cookie(token, SESSION_TTL))

    def logout(self):
        if self.server.source is None:
            raise PageError(404, "没有这个页面。")
        self.server.drop_sessions()
        self.server.source.forget_account()
        self.redirect("/", 303, cookie=self.session_cookie("", 0))

    @staticmethod
    def query(fields, key="q"):
        limit = SEARCH_LIMITS.get(key, 64)
        q = fields.get(key, [""])[0].strip()
        if not q or len(q) > limit or any(ord(c) < 32 or ord(c) == 127 for c in q):
            if key == "q":
                raise PageError(400, "请输入 1–64 字的关键词或作品编号。")
            raise PageError(400, f"请输入 1–{limit} 字的标签或作者。")
        return q

    @staticmethod
    def search_url(key, value, page):
        params = {key: value, "p": page}
        return url("/search", **params)

    @classmethod
    def search_trail(cls, args):
        present = [key for key in SEARCH_KEYS if key in args]
        if len(present) > 1:
            raise PageError(400, "一次只能使用一种搜索条件。")
        if not present:
            return {}, None
        key = present[0]
        value = cls.query(args, key)
        rp = cls.number(args, "rp", 1, 100)
        return {key: value, "rp": rp}, (key, value, rp)

    @staticmethod
    def number(args, key, default, maximum):
        n = args.get(key, [str(default)])[0]
        if not re.fullmatch(r"[1-9][0-9]{0,5}", n) or int(n) > maximum:
            raise PageError(404, "没有这个页码或章节。")
        return int(n)

    def do_GET(self):
        try:
            if len(self.path) > 2048 or not self.path.startswith("/") or self.path.startswith("//"):
                raise PageError(400, "地址格式不正确。")
            target = urlsplit(self.path)
            args = parse_qs(target.query, max_num_fields=12, errors="strict")
            self.dispatch(target.path, args)
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        except PageError as e:
            self.error_page(e)
        except (jm_source.AccountNotConfigured, jm_source.AccountLoginError):
            self.server.drop_sessions()
            if self.server.source is not None:
                self.server.source.forget_account()
            self.require_login()
        except jm_source.SourceError:
            self.error_page(PageError(502, "作品资料暂不可用。"))
        except (ValueError, UnicodeError):
            self.error_page(PageError(400, "请求格式不正确。"))

    def dispatch(self, path, args):
        if path == "/":
            return self.home()
        if path == "/search":
            return self.search(args)
        if path == "/cover":
            return self.cover(args)
        if path == "/login":
            return self.login_get(args)
        if path == "/logout":
            if self.server.source is None:
                raise PageError(404, "没有这个页面。")
            raise PageError(405, "请使用退出登录按钮。")
        if path in ("/favorites", "/history"):
            if self.server.source is None:
                raise PageError(404, "收藏夹和历史记录只支持在线模式。")
            if not self.require_login():
                return
            return self.favorites(args) if path == "/favorites" else self.history(args)
        if path not in ("/work", "/read", "/image"):
            raise PageError(404, "没有这个页面。")
        source = self.server.source
        if source is None:
            work = self.server.by_id.get(args.get("id", [""])[0])
        else:
            work = source.lookup(args.get("id", [""])[0])
        if work is None:
            raise PageError(404, "未找到作品。")
        if path == "/work":
            return self.work(work, args)
        c = self.number(args, "c", 1, len(work.chapters))
        chapter = work.chapters[c-1]
        count = source.page_count(chapter.photo_id) if source is not None else len(chapter.pages)
        if count < 1:
            raise PageError(404, "没有这个页码或章节。")
        mode = args.get("m", ["small"])[0]
        if mode not in ("small", "original", "flow"):
            raise PageError(400, "不支持的看图模式。")
        if path == "/image":
            n = self.number(args, "n", 1, count)
            segment = self.number(args, "s", 1, 999999)
            return self.image_page(chapter, n, mode, segment)
        if mode == "flow":
            mode = "small"
        return self.reader(work, chapter, c, mode, count, args)

    def home(self):
        if self.server.source is not None:
            note = "来源：JM 在线（jmcomic）。只读取在线数据；作品页的作者和标签可点击搜索。"
            items = (f'<p>{link(url("/favorites"), "收藏夹")}　'
                     f'{link(url("/history"), "历史记录")}</p>')
            if self.logged_in():
                items += ('<p class="note">已登录 JM 账号。</p>'
                          '<form method="post" action="/logout">'
                          '<input type="submit" value="退出登录"></form>')
            else:
                items += ('<p class="note">登录后可查看收藏夹和历史记录。</p>'
                          f'<p>{link(url("/login"), "登录 JM 账号")}</p>')
        else:
            source = ("内置原创样例" if self.server.works == catalog.demo_works()
                      else "本地只读目录")
            note = f"来源：{source}。未连接 JM 在线站点。"
            items = "".join(f'<div class="list">{link(url("/work", id=w.id), w.title)}</div>'
                            for w in self.server.works[:PAGE_SIZE])
        form = ('<form method="post" action="/search"><label for="q">关键词或作品编号</label><br>'
                '<input id="q" name="q" size="15" maxlength="64" type="text"> '
                '<input type="submit" value="搜索"></form>')
        return self.page("漫画阅读", f'<p class="note">{note}</p>{form}{items}')

    def search(self, args):
        present = [key for key in SEARCH_KEYS if key in args]
        if len(present) > 1:
            raise PageError(400, "一次只能使用一种搜索条件。")
        if not present:
            self.query(args)  # raise the existing empty-query error
        key = present[0]
        q = self.query(args, key)
        source = self.server.source
        if source is None:
            if key != "q":
                raise PageError(400, "按标签或作者搜索只支持在线模式。")
            items = catalog.search(self.server.works, q)
            total = len(items)
            count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            n = self.number(args, "p", 1, count)
            found = items[(n-1)*PAGE_SIZE:n*PAGE_SIZE]
        else:
            by = "site" if key == "q" else key
            first = source.search(q, 1, PAGE_SIZE, by=by)
            total = first.total
            if not isinstance(total, int) or total < 0:
                raise jm_source.SourceError("invalid search metadata")
            count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            n = self.number(args, "p", 1, count)
            result = first if n == 1 else source.search(q, n, PAGE_SIZE, by=by)
            found = result.works
        trail = {key: q}
        rows = ''.join(self.result_row(w, trail, n) for w in found)
        nav = self.pager(n, count, lambda k: self.search_url(key, q, k))
        name = SEARCH_NAMES[key]
        head = f'{name}：{text(q)}　{total} 项' if name else f'{text(q)}：{total} 项'
        return self.page(SEARCH_TITLES[key], f'<p>{head}</p>{rows or "<p>没有匹配作品。</p>"}{nav}')

    def cover_image(self, work, width):
        if self.server.source is None:
            return ""
        return f'<img src="{url("/cover", id=work.id)}" width="{width}" alt="封面">'

    def result_row(self, work, trail, n):
        cover = self.cover_image(work, 96)
        params = {"id": work.id}
        params.update(trail)
        params["rp"] = n
        return (f'<div class="list">{cover}'
                f'{link(url("/work", **params), work.title)}'
                f'<br>JM{work.id}</div>')

    @staticmethod
    def account_count(total):
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            raise jm_source.SourceError("invalid account metadata")
        return max(1, (total + jm_source.ACCOUNT_PAGE_SIZE - 1) // jm_source.ACCOUNT_PAGE_SIZE)

    def account_row(self, work):
        cover = self.cover_image(work, 96)
        return (f'<div class="list">{cover}'
                f'{link(url("/work", id=work.id), work.title)}'
                f'<br>JM{work.id}</div>')

    def favorites(self, args):
        source = self.server.source
        folder = args.get("folder", ["0"])[0]
        if not re.fullmatch(r"[0-9]{1,12}", folder):
            raise PageError(400, "收藏夹参数不正确。")
        folder = str(int(folder))
        wanted = self.number(args, "p", 1, 999999)
        try:
            first = source.favorites(1, folder)
            count = self.account_count(first.total)
            if wanted > count:
                raise PageError(404, "没有这个页码。")
            result = first if wanted == 1 else source.favorites(wanted, folder)
        except (jm_source.AccountNotConfigured, jm_source.AccountLoginError):
            raise
        except jm_source.SourceError as exc:
            raise PageError(502, "收藏夹暂不可用。") from exc
        folders = [("0", "全部")]
        for fid, name in first.folders:
            if fid != "0":
                folders.append((fid, name))
        current = next((name for fid, name in folders if fid == folder), None)
        if current is None:
            current = f"文件夹 {folder}"
            folders.append((folder, current))
        links = []
        for fid, name in folders:
            if fid == folder:
                links.append(f'<strong>{escape(name)}</strong>')
            else:
                href = "/favorites" if fid == "0" else url("/favorites", folder=fid)
                links.append(link(href, name))
        folder_nav = '<p>收藏夹：' + '　'.join(links) + '</p>'
        rows = ''.join(self.account_row(w) for w in result.works)

        def favorite_url(page_number):
            params = {"p": page_number}
            if folder != "0":
                params["folder"] = folder
            return url("/favorites", **params)

        nav = self.pager(wanted, count, favorite_url)
        body = (folder_nav + f'<p>{escape(current)}　{first.total} 项</p>'
                + (rows or '<p>没有收藏。</p>') + nav)
        return self.page("收藏夹", body)

    def history(self, args):
        source = self.server.source
        wanted = self.number(args, "p", 1, 999999)
        try:
            first = source.history(1)
            count = self.account_count(first.total)
            if wanted > count:
                raise PageError(404, "没有这个页码。")
            result = first if wanted == 1 else source.history(wanted)
        except (jm_source.AccountNotConfigured, jm_source.AccountLoginError):
            raise
        except jm_source.SourceError as exc:
            raise PageError(502, "历史记录暂不可用。") from exc
        rows = ''.join(self.account_row(w) for w in result.works)
        nav = self.pager(wanted, count, lambda k: url("/history", p=k))
        return self.page("历史记录", f'<p>{first.total} 项</p>{rows or "<p>没有历史记录。</p>"}{nav}')

    def cover(self, args):
        source = self.server.source
        wid = args.get("id", [""])[0]
        if source is None or not catalog.ID.fullmatch(wid):
            raise PageError(404, "未找到封面。")
        try:
            raw = source.cover(wid)
        except IMAGE_FAILURES:
            return self.emit(200, "image/png", images.PLACEHOLDER, **{"X-Image-Fallback": "1"})
        return self.emit(200, "image/jpeg", raw)

    def image_page(self, chapter, n, mode, segment):
        try:
            raw = self.page_bytes(chapter, n)
            if mode == "flow":
                return self.emit(200, "image/jpeg", images.flow(raw))
            if mode == "original" and segment == 1:
                return self.emit(200, images.inspect(raw)[0], raw)
            if mode == "small":
                return self.emit(200, "image/jpeg", images.small(raw, segment))
        except IMAGE_FAILURES:
            pass
        return self.emit(200, "image/png", images.PLACEHOLDER, **{"X-Image-Fallback": "1"})

    def page_bytes(self, chapter, n):
        if self.server.source is not None:
            return self.server.source.read_page(chapter.photo_id, n)
        return catalog.read_page(chapter.pages[n-1])

    @staticmethod
    def pager(n, count, href):
        parts = [link(href(n-1), "上一页")] if n > 1 else []
        parts.append(f"{n}/{count}")
        if n < count:
            parts.append(link(href(n+1), "下一页"))
        return '<p>' + '　'.join(parts) + '</p>'

    def work(self, work, args):
        trail, back_info = self.search_trail(args)
        back = ""
        if back_info:
            key, value, rp = back_info
            back = f'<p>{link(self.search_url(key, value, rp), "返回搜索结果")}</p>'
        cover = self.cover_image(work, 220)
        if self.server.source is not None:
            authors = getattr(work, "authors", ())
            tags = getattr(work, "tag_items", ())
            author_html = " / ".join(link(url("/search", author=item), item) for item in authors)
            tag_html = " / ".join(link(url("/search", tag=item), item) for item in tags)
            author_html = author_html or text(work.author)
            tag_html = tag_html or text(work.tags)
        else:
            author_html, tag_html = text(work.author), text(work.tags)
        count = (len(work.chapters) + PAGE_SIZE - 1) // PAGE_SIZE
        n = self.number(args, "p", 1, count)
        start = (n-1) * PAGE_SIZE
        rows = ''.join(f'<div class="list">{link(url("/read", id=work.id, c=i, **trail), ch.title)}</div>'
                       for i, ch in enumerate(work.chapters[start:start+PAGE_SIZE], start+1))
        nav = self.pager(n, count, lambda k: url("/work", id=work.id, p=k, **trail))
        return self.page(work.title, f'{cover}<p>JM{work.id}　{author_html}</p>'
                                      f'<p>{tag_html}</p>{back}{rows}{nav}')

    def reader(self, work, chapter, c, mode, count, args):
        trail, _ = self.search_trail(args)
        online = self.server.source is not None
        part_count = max(1, (count + READ_PART - 1) // READ_PART)
        part = self.number(args, "p", 1, part_count)
        start = (part - 1) * READ_PART + 1
        stop = min(count, part * READ_PART)

        def read_url(**extra):
            params = dict(id=work.id, c=c)
            params.update(trail)
            params.update(extra)
            return url("/read", **params)

        alternate = "original" if mode == "small" else "small"
        if mode == "small":
            label = "试用较大图" if online else "试用原图"
        else:
            label = "切回瀑布流"
        switch = {"m": alternate}
        if part_count > 1:
            switch["p"] = part
        mode_link = link(read_url(**switch), label)
        back = link(url("/work", id=work.id, p=(c-1)//PAGE_SIZE+1, **trail), "回章节")
        parts = []
        if part_count > 1:
            if part > 1:
                parts.append(link(read_url(m=mode, p=part-1), "上一段"))
            parts.append(f"第 {part}/{part_count} 段")
            if part < part_count:
                parts.append(link(read_url(m=mode, p=part+1), "下一段"))
        part_nav = '<p>' + '　'.join(parts) + '</p>' if parts else ""
        image_mode = "flow" if mode == "small" else "original"
        flow = ''.join(
            f'<img src="{url("/image", id=work.id, c=c, n=page, m=image_mode)}" '
            f'loading="lazy" alt="第 {page} 页">'
            for page in range(start, stop + 1)
        )
        if mode == "small":
            note = ('直线瀑布流：单列连续显示；每页缩至最多 220 px 宽，整页连续，'
                    '单张 JPEG 目标不超过 60 KiB。')
        elif online:
            note = '较大图模式：单列连续显示；服务端已解码并转为 JPEG，Opera Mini 仍可能重新压缩。'
        else:
            note = '原图模式：单列连续显示；服务端不改图，Opera Mini 仍可能重新压缩。'
        controls = f'<p>{mode_link}　{back}</p>'
        pages_note = f'<p>第 {start}–{stop} 页 / 共 {count} 页</p>'
        return self.page(chapter.title, f'{controls}{pages_note}<p class="note">{note}</p>'
                                      f'{part_nav}<div class="flow">{flow}</div>{part_nav}{controls}')


def main():
    parser = argparse.ArgumentParser(description="Loopback-only read-only Nokia comic reader")
    parser.add_argument("--port", type=int, default=8800)
    parser.add_argument("--catalog", type=Path, help="local JSON catalog; otherwise use built-in demo")
    parser.add_argument("--online", action="store_true", help="read from JM online service through jmcomic")
    parser.add_argument("--jm-domain", action="append", default=[], metavar="URL",
                        help="explicit HTTPS JM API domain for --online; repeatable")
    args = parser.parse_args()
    if args.online and args.catalog:
        parser.error("--online cannot be combined with --catalog")
    if args.jm_domain and not args.online:
        parser.error("--jm-domain requires --online")
    source = None
    try:
        if args.online:
            works = ()
            source = jm_source.make_online_source(domains=args.jm_domain or None)
        else:
            works = catalog.load_catalog(args.catalog) if args.catalog else catalog.demo_works()
        with Server(args.port, works, source=source) as server:
            state = "online JM via jmcomic" if source is not None else "local only"
            print(f"JM Nokia: http://127.0.0.1:{server.server_port}/ ({state})", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ImportError) as e:
        print(f"Startup failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
