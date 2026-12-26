"""Validated original bytes and size-limited, segmented reading images."""
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageOps

WIDTH, SEGMENT_HEIGHT = 220, 640
TARGET_BYTES = 60 * 1024
MAX_PIXELS = 12_000_000
TYPES = {"JPEG": "image/jpeg", "PNG": "image/png"}


@lru_cache(maxsize=4)
def inspect(raw):
    with Image.open(BytesIO(raw), formats=list(TYPES)) as im:
        if im.width * im.height > MAX_PIXELS or getattr(im, "n_frames", 1) != 1:
            raise ValueError("unsupported image dimensions or frames")
        w, h = im.size
        if im.getexif().get(274) in (5, 6, 7, 8):
            w, h = h, w
        im.load()  # Reject truncated data before either mode serves it.
        return TYPES[im.format], w, h


def segments(raw):
    _, w, h = inspect(raw)
    height = max(1, round(h * min(w, WIDTH) / w))
    return (height + SEGMENT_HEIGHT - 1) // SEGMENT_HEIGHT


def _jpeg(image):
    if image.mode in ("RGBA", "LA", "P") or "transparency" in image.info:
        alpha = image.convert("RGBA")
        flat = Image.new("RGB", image.size, "white")
        flat.paste(alpha, mask=alpha.getchannel("A"))
        image = flat
    else:
        image = image.convert("RGB")
    for quality in (78, 64, 48, 32):
        out = BytesIO()
        image.save(out, "JPEG", quality=quality, optimize=True, progressive=False)
        if out.tell() <= TARGET_BYTES:
            return out.getvalue()
    raise ValueError("thumbnail budget exceeded")


@lru_cache(maxsize=4)
def small(raw, segment):
    count = segments(raw)
    if not 1 <= segment <= count:
        raise IndexError("invalid image segment")
    with Image.open(BytesIO(raw), formats=list(TYPES)) as source:
        im = ImageOps.exif_transpose(source)
        w, h = im.size
        width = min(w, WIDTH)
        height = max(1, round(h * width / w))
        top, bottom = (segment - 1) * SEGMENT_HEIGHT, min(height, segment * SEGMENT_HEIGHT)
        image = im.resize((width, bottom - top), Image.Resampling.LANCZOS,
                          box=(0, top * h / height, w, bottom * h / height))
        return _jpeg(image)


@lru_cache(maxsize=4)
def flow(raw):
    """Fit one whole page to the column width for a continuous vertical reader."""
    inspect(raw)
    with Image.open(BytesIO(raw), formats=list(TYPES)) as source:
        im = ImageOps.exif_transpose(source)
        w, h = im.size
        width = min(w, WIDTH)
        height = max(1, round(h * width / w))
        image = im.resize((width, height), Image.Resampling.LANCZOS)
        return _jpeg(image)


def placeholder():
    out = BytesIO()
    Image.new("RGB", (16, 16), (225, 225, 225)).save(out, "PNG")
    return out.getvalue()


PLACEHOLDER = placeholder()
