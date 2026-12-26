"""jmcomic metadata/image source plus bounded metadata and cover caches; no transport is created here."""
from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
import re
from threading import Event, Lock
from time import monotonic

from PIL import Image, ImageOps

import catalog
import images

UPSTREAM_PAGE_SIZE = 80
COVER_TTL = 3600
COVER_SIZE = 64
COVER_BYTES = 24 * 1024 * 1024
TAG_AUTHOR_TEXT_LIMIT = 80
AUTHOR_TEXT_BUDGET = 200
TAG_TEXT_BUDGET = 300
ACCOUNT_PAGE_SIZE = 20


class SourceError(Exception):
    """The supplied source failed or returned unsupported metadata."""


class AccountNotConfigured(SourceError):
    """No online account is logged in."""


class AccountLoginError(SourceError):
    """The online account could not be logged in."""


def work_id(query):
    match = re.fullmatch(r"(?:jm\s*)?([0-9]{1,12})", catalog.fold(query))
    return str(int(match[1])) if match and int(match[1]) else None


def label(value, limit):
    if not isinstance(value, str):
        raise ValueError("invalid label")
    return " ".join(value.split())[:limit]


def _safe_label(value, limit):
    if isinstance(value, str):
        return label(value, limit)
    if isinstance(value, (list, tuple)):
        return label(" / ".join(item for item in value if isinstance(item, str)), limit)
    return ""


def _link_labels(value, limit, budget):
    """Keep complete, safe metadata items within a total character budget."""
    if isinstance(value, str):
        value = (value,)
    if not isinstance(value, (list, tuple)):
        return ()
    items = []
    used = 0
    for raw in value:
        if not isinstance(raw, str):
            continue
        item = label(raw, limit)
        if not item or item in items or any(ord(c) < 32 or ord(c) == 127 for c in item):
            continue
        extra = len(item) + (3 if items else 0)
        if used + extra > budget:
            break
        items.append(item)
        used += extra
    return tuple(items)


@dataclass(frozen=True)
class SearchPage:
    works: tuple
    total: int


@dataclass(frozen=True)
class AccountPage:
    works: tuple
    total: int
    folders: tuple = ()


@dataclass(frozen=True)
class JmWork(catalog.Work):
    authors: tuple = ()
    tag_items: tuple = ()


class _Flight:
    __slots__ = ("done", "value", "error")

    def __init__(self):
        self.done = Event()
        self.value = None
        self.error = None


class _Cache:
    """Small thread-safe TTL cache with single-flight loads and an optional byte budget."""

    def __init__(self, ttl, size, *, max_weight=None, weigher=None, timeout="metadata timeout"):
        self.ttl = float(ttl)
        self.size = max(1, int(size))
        self.max_weight = max_weight
        self.weigher = weigher
        self.timeout = timeout
        self.items = OrderedDict()
        self.weight = 0
        self.inflight = {}
        self.lock = Lock()

    def load(self, key, loader):
        with self.lock:
            now = monotonic()
            row = self.items.get(key)
            if row is not None and row[0] > now and self.ttl > 0:
                self.items.move_to_end(key)
                return row[1]
            if row is not None:
                del self.items[key]
                self.weight -= row[2]
            flight = self.inflight.get(key)
            owner = flight is None
            if owner:
                flight = _Flight()
                self.inflight[key] = flight
        if not owner:
            if not flight.done.wait(25):
                raise SourceError(self.timeout)
            if flight.error is not None:
                raise flight.error
            return flight.value
        try:
            value = loader()
        except BaseException as exc:
            flight.error = exc
            raise
        else:
            flight.value = value
            with self.lock:
                if self.ttl > 0:
                    weight = self.weigher(value) if self.weigher is not None else 0
                    if self.max_weight is None or weight <= self.max_weight:
                        old = self.items.pop(key, None)
                        if old is not None:
                            self.weight -= old[2]
                        self.items[key] = (monotonic() + self.ttl, value, weight)
                        self.items.move_to_end(key)
                        self.weight += weight
                        while (len(self.items) > self.size or (
                                self.max_weight is not None and self.weight > self.max_weight)):
                            _, (_, _, dropped) = self.items.popitem(last=False)
                            self.weight -= dropped
            return value
        finally:
            with self.lock:
                self.inflight.pop(key, None)
            flight.done.set()


class LazyClient:
    """Construct the jmcomic client only when an online request first touches it."""

    def __init__(self, factory):
        self.factory = factory
        self.client = None
        self.lock = Lock()

    def _get(self):
        client = self.client
        if client is None:
            with self.lock:
                if self.client is None:
                    self.client = self.factory()
                client = self.client
        return client

    def __getattr__(self, name):
        return getattr(self._get(), name)


def make_online_source(domains=None, timeout=8.0, retry_times=1):
    """Create lazily constructed jmcomic source; importing this module remains offline."""
    import jmcomic

    import jm_net

    def factory():
        return jm_net.create_client(domains=domains, timeout=timeout, retry_times=retry_times)

    return JmSource(
        LazyClient(factory),
        not_found=(jmcomic.MissingAlbumPhotoException,),
        cover_url=jmcomic.JmcomicText.get_album_cover_url,
        auth_expired=(jmcomic.AuthExpiredException,),
    )


ONLINE_TYPES = ("JPEG", "PNG", "WEBP", "GIF")


def _check_online_image(raw):
    """Reject non-single-frame or oversized payloads before jmcomic decodes them."""
    with Image.open(BytesIO(raw), formats=ONLINE_TYPES) as image:
        if (image.width * image.height > images.MAX_PIXELS
                or getattr(image, "n_frames", 1) != 1):
            raise ValueError("unsupported online image")


def _to_jpeg(decoded):
    oriented = ImageOps.exif_transpose(decoded)
    try:
        if oriented.mode == "RGB":
            rgb = oriented
            owned = False
        elif oriented.mode in ("RGBA", "LA") or "transparency" in oriented.info:
            rgba = oriented.convert("RGBA")
            try:
                rgb = Image.new("RGB", rgba.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
                owned = True
            finally:
                rgba.close()
        else:
            rgb = oriented.convert("RGB")
            owned = True
        try:
            for quality in (92, 84, 75, 65):
                out = BytesIO()
                rgb.save(out, "JPEG", quality=quality, optimize=False, progressive=False)
                data = out.getvalue()
                if len(data) <= catalog.MAX_BYTES:
                    return data
            raise SourceError("image too large")
        finally:
            if owned:
                rgb.close()
    finally:
        if oriented is not decoded:
            oriented.close()


class JmSource:
    def __init__(
        self,
        client,
        *,
        not_found=(),
        cache_ttl=300,
        cache_size=32,
        cover_url=None,
        cover_ttl=COVER_TTL,
        cover_size=COVER_SIZE,
        cover_bytes=COVER_BYTES,
        auth_expired=(),
    ):
        self.auth_expired = tuple(auth_expired)
        self._account_lock = Lock()
        self._credentials = None
        self._logged_in = False
        self._login_generation = 0
        self.client = client
        self.not_found = tuple(not_found)
        self.cache = _Cache(cache_ttl, cache_size)
        self.cover_url = cover_url
        self.covers = _Cache(
            cover_ttl, cover_size, max_weight=cover_bytes, weigher=len,
            timeout="cover timeout")

    @property
    def logged_in(self):
        with self._account_lock:
            return self._logged_in and self._credentials is not None

    def login(self, username, password):
        """Log in with credentials entered on the website; retain only process memory."""
        if (not isinstance(username, str) or not isinstance(password, str)
                or not username.strip() or not password):
            raise AccountLoginError("invalid account credentials")
        username = username.strip()
        with self._account_lock:
            try:
                self.client.login(username, password)
            except Exception as exc:
                raise AccountLoginError("account login failed") from exc
            self._credentials = (username, password)
            self._logged_in = True
            self._login_generation += 1

    def forget_account(self):
        """Drop the process-memory login state after the browser logs out."""
        with self._account_lock:
            self._credentials = None
            self._logged_in = False
            self._login_generation += 1

    def _login(self, force=False, stale_generation=None):
        with self._account_lock:
            if self._logged_in and (not force or (
                    stale_generation is not None
                    and stale_generation != self._login_generation)):
                return self._login_generation
            if self._credentials is None:
                raise AccountNotConfigured("account login required")
            try:
                self.client.login(*self._credentials)
            except Exception as exc:
                if force:
                    self._logged_in = False
                raise AccountLoginError("account login failed") from exc
            self._logged_in = True
            self._login_generation += 1
            return self._login_generation

    def _account_call(self, loader):
        generation = self._login()
        try:
            return loader()
        except self.auth_expired:
            self._login(force=True, stale_generation=generation)
            return loader()

    @staticmethod
    def _parse_account_page(raw, *, folders):
        try:
            total = int(raw.total)
            if total < 0:
                raise ValueError("invalid account total")
            works = []
            seen = set()
            for aid, name in raw.iter_id_title():
                wid = str(aid)
                if not catalog.ID.fullmatch(wid) or wid in seen:
                    raise ValueError("invalid account work ID")
                seen.add(wid)
                works.append(catalog.Work(
                    wid, _safe_label(name, 80) or f"JM{wid}", "", "", ()))
        except Exception as exc:
            raise SourceError("invalid account metadata") from exc
        folder_items = []
        if folders:
            try:
                seen_folders = set()
                for fid, name in raw.iter_folder_id_name():
                    fid = str(fid)
                    if (not re.fullmatch(r"[0-9]{1,12}", fid) or int(fid) == 0
                            or fid in seen_folders):
                        continue
                    seen_folders.add(fid)
                    folder_items.append((fid, _safe_label(name, 40) or f"文件夹 {fid}"))
            except Exception:
                folder_items = []
        return AccountPage(tuple(works), total, tuple(folder_items))

    def favorites(self, page=1, folder_id="0"):
        if (not isinstance(page, int) or isinstance(page, bool) or page < 1
                or not isinstance(folder_id, str)
                or not re.fullmatch(r"[0-9]{1,12}", folder_id)):
            raise ValueError("invalid favorites page")
        try:
            raw = self._account_call(
                lambda: self.client.favorite_folder(page=page, folder_id=folder_id))
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("favorites unavailable") from exc
        return self._parse_account_page(raw, folders=True)

    def history(self, page=1):
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            raise ValueError("invalid history page")
        try:
            raw = self._account_call(lambda: self.client.watch_list(page=page))
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("history unavailable") from exc
        return self._parse_account_page(raw, folders=False)

    def lookup(self, wid):
        if not catalog.ID.fullmatch(wid):
            return None
        try:
            album = self.cache.load(("album", wid), lambda: self.client.get_album_detail(wid))
        except self.not_found:
            return None
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("metadata unavailable") from exc
        try:
            if str(album.id) != wid:
                raise ValueError("invalid work ID")
            episodes = album.episode_list
            if not isinstance(episodes, (list, tuple)) or not 1 <= len(episodes) <= 999:
                raise ValueError("invalid work metadata")
            chapters = []
            for i, row in enumerate(episodes, 1):
                if not isinstance(row, (list, tuple)) or len(row) < 3:
                    raise ValueError("invalid chapter metadata")
                photo_id = str(row[0])
                if not catalog.ID.fullmatch(photo_id):
                    raise ValueError("invalid chapter ID")
                chapters.append(catalog.Chapter(
                    _safe_label(row[2], 80) or f"第 {i} 章", (), photo_id))
            authors = _link_labels(
                getattr(album, "authors", ()), TAG_AUTHOR_TEXT_LIMIT, AUTHOR_TEXT_BUDGET)
            if not authors:
                authors = _link_labels(
                    getattr(album, "author", ()), TAG_AUTHOR_TEXT_LIMIT, AUTHOR_TEXT_BUDGET)
            tags = getattr(album, "tags", ())
            return JmWork(
                wid,
                _safe_label(album.title, 80) or f"JM{wid}",
                " / ".join(authors) or _safe_label(getattr(album, "author", ""), 60),
                _safe_label(tags, 100),
                tuple(chapters),
                authors,
                _link_labels(tags, TAG_AUTHOR_TEXT_LIMIT, TAG_TEXT_BUDGET),
            )
        except Exception as exc:
            raise SourceError("invalid work metadata") from exc

    def search(self, query, page, page_size=8, *, by="site"):
        if by not in ("site", "tag", "author"):
            raise ValueError("invalid search mode")
        if not isinstance(query, str) or not query:
            raise ValueError("invalid search query")
        if not isinstance(page, int) or page < 1 or not isinstance(page_size, int) or page_size < 1:
            raise ValueError("invalid search page")
        if by == "site":
            wid = work_id(query)
            if wid:
                work = self.lookup(wid)
                return SearchPage((work,) if work else (), 1 if work else 0)
        offset = (page - 1) * page_size
        upstream_page = offset // UPSTREAM_PAGE_SIZE + 1
        start = offset % UPSTREAM_PAGE_SIZE

        def load():
            if by == "site":
                return self.client.search_site(query, page=upstream_page)
            if by == "tag":
                return self.client.search_tag(query, page=upstream_page)
            return self.client.search_author(query, page=upstream_page)

        try:
            result = self.cache.load(
                ("search", by, query, upstream_page),
                load,
            )
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("search unavailable") from exc
        try:
            total = int(result.total)
            if total < 0:
                raise ValueError("invalid search total")
            pairs = list(result.iter_id_title())
            works = []
            for aid, name in pairs[start:start + page_size]:
                result_id = str(aid)
                if not catalog.ID.fullmatch(result_id):
                    raise ValueError("invalid search result ID")
                works.append(catalog.Work(
                    result_id, _safe_label(name, 80) or f"JM{result_id}", "", "", ()))
            return SearchPage(tuple(works), total)
        except Exception as exc:
            raise SourceError("invalid search metadata") from exc

    def cover(self, wid):
        if not catalog.ID.fullmatch(wid) or self.cover_url is None:
            raise SourceError("cover unavailable")
        try:
            return self.covers.load(("cover", wid), lambda: self._load_cover(wid))
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("cover unavailable") from exc

    def _load_cover(self, wid):
        try:
            url = self.cover_url(wid)
            response = self.client.get_jm_image(url)
            response.require_success()
            raw = response.content
            if not raw or len(raw) > catalog.MAX_BYTES:
                raise ValueError("invalid cover size")
            _check_online_image(bytes(raw))
            decoded = response.to_decoded_image(
                scramble_id=None, decode_image=False, img_url=url)
            try:
                return _to_jpeg(decoded)
            finally:
                decoded.close()
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("cover unavailable") from exc

    def _photo(self, photo_id):
        if not catalog.ID.fullmatch(photo_id):
            raise SourceError("invalid chapter")
        try:
            photo = self.cache.load(
                ("photo", photo_id),
                lambda: self.client.get_photo_detail(photo_id, fetch_album=False),
            )
        except self.not_found as exc:
            raise SourceError("chapter unavailable") from exc
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("chapter unavailable") from exc
        pages = getattr(photo, "page_arr", None)
        if (str(getattr(photo, "photo_id", "")) != photo_id
                or not isinstance(pages, (list, tuple)) or not 1 <= len(pages) <= 999):
            raise SourceError("invalid chapter metadata")
        return photo

    def page_count(self, photo_id):
        return len(self._photo(photo_id).page_arr)

    def read_page(self, photo_id, number):
        photo = self._photo(photo_id)
        if not isinstance(number, int) or not 1 <= number <= len(photo.page_arr):
            raise SourceError("invalid page")
        try:
            image = photo.create_image_detail(number - 1)
            url = image.download_url
            response = self.client.get_jm_image(url)
            response.require_success()
            raw = response.content
            if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > catalog.MAX_BYTES:
                raise ValueError("invalid image size")
            _check_online_image(bytes(raw))
            decoded = response.to_decoded_image(
                scramble_id=image.scramble_id, decode_image=True, img_url=url)
            try:
                return _to_jpeg(decoded)
            finally:
                decoded.close()
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("image unavailable") from exc
