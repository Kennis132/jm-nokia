"""Read-only local catalog; the bundled sample contains only generated shapes."""
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
import re
import unicodedata

from PIL import Image, ImageDraw

ID = re.compile(r"[1-9][0-9]{0,11}\Z")
MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Chapter:
    title: str
    pages: tuple
    photo_id: str = ""


@dataclass(frozen=True)
class Work:
    id: str
    title: str
    author: str
    tags: str
    chapters: tuple


def fold(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def search(works, query):
    query = fold(query)
    match = re.fullmatch(r"(?:jm\s*)?([0-9]{1,12})", query)
    if match:
        return tuple(w for w in works if w.id == str(int(match[1])))
    return tuple(w for w in works if all(word in fold(f"{w.title} {w.author} {w.tags}") for word in query.split()))


def demo_works():
    return (Work("101", "纸上远行", "JM Nokia 示例", "原创样图 / 旅行", (
        Chapter("出发", (1, 2)), Chapter("山间长页", (3,)),
    )),)


@lru_cache(maxsize=3)
def demo_page(number):
    height = 5400 if number == 3 else 1200
    im = Image.new("RGB", (900, height), (246, 237, 220))
    draw = ImageDraw.Draw(im)
    for start in range(0, height, 600):
        draw.rectangle((40, start + 25, 860, start + 575), fill=(182, 212, 208))
        dx = 120 * ((start // 600 + number) % 4)
        draw.ellipse((90 + dx, start + 65, 240 + dx, start + 215), fill=(244, 165, 73))
        draw.polygon(((41, start + 574), (330, start + 210), (600, start + 574)), fill=(66, 113, 104))
        draw.polygon(((360, start + 574), (720, start + 235), (859, start + 574)), fill=(94, 133, 153))
        draw.text((60, start + 48), f"DEMO {number} / {start // 600 + 1}", fill=(31, 47, 51))
    out = BytesIO()
    im.save(out, "PNG")
    im.close()
    return out.getvalue()


def read_page(ref):
    if isinstance(ref, int):
        return demo_page(ref)
    if ref.resolve() != ref or not ref.is_file():
        raise ValueError("invalid image path")
    with ref.open("rb") as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("image too large")
    return raw


def load_catalog(path: Path):
    root = path.resolve().parent
    with path.open("rb") as file:
        raw = file.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("catalog too large")
    items = json.loads(raw)
    if not isinstance(items, list) or not 1 <= len(items) <= 500:
        raise ValueError("catalog must contain 1–500 works")

    def text(value, limit):
        if not isinstance(value, str):
            raise ValueError("expected text")
        return " ".join(value.split())[:limit]

    def page(value):
        p = Path(value)
        if not value or p.anchor or ".." in p.parts or ":" in value:
            raise ValueError("image paths must be relative")
        resolved = (root / p).resolve()
        if not resolved.is_relative_to(root) or resolved == root:
            raise ValueError("image outside catalog")
        return resolved

    works = []
    seen = set()
    for item in items:
        wid = item["id"]
        if not isinstance(wid, str) or not ID.fullmatch(wid) or wid in seen:
            raise ValueError("invalid or duplicate work ID")
        seen.add(wid)
        chapters = []
        for ch in item["chapters"]:
            if len(chapters) >= 999 or not isinstance(ch["pages"], list) or not 1 <= len(ch["pages"]) <= 999:
                raise ValueError("invalid chapter/page count")
            chapters.append(Chapter(text(ch["title"], 80), tuple(page(x) for x in ch["pages"])))
        if not chapters:
            raise ValueError("work has no chapters")
        works.append(Work(wid, text(item["title"], 80), text(item.get("author", ""), 60),
                          text(item.get("tags", ""), 100), tuple(chapters)))
    return tuple(works)
