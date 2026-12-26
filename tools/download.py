#!/usr/bin/env python3
"""Download one JM work as local JPEG pages without inspecting image content.

This is a targeted command-line helper for the project, not a web download feature.
It reuses the project's guarded online source, skips already saved pages, and only
writes decoded JPEG bytes under the requested output directory.
"""
import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import jm_source

DEFAULT_OUTPUT = ROOT / "data" / "images"
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class Result:
    root: Path
    chapters: int
    pages: int
    downloaded: int
    skipped: int
    failed: tuple


def safe_name(value, fallback):
    """Make one safe, predictable cross-platform directory component."""
    name = " ".join(value.split()) if isinstance(value, str) else ""
    name = _ILLEGAL.sub("_", name).strip(" .")
    if len(name) > 60:
        name = name[:60].rstrip(" .")
    return name or fallback


def chapter_folders(work):
    """Return (chapter, folder) pairs in source order, with stable prefixes."""
    pairs = []
    for index, chapter in enumerate(work.chapters, 1):
        fallback = chapter.photo_id or f"chapter-{index}"
        pairs.append((chapter, f"{index:02d}_{safe_name(chapter.title, fallback)}"))
    return pairs


def download_work(source, wid, output, force=False, say=print):
    """Fetch one work into ``output/<id>/<chapter>/NNN.jpg`` and return counts."""
    wid = jm_source.work_id(str(wid))
    if not wid:
        raise ValueError("作品编号须为 1–12 位正整数，可加 JM 前缀。")

    work = source.lookup(wid)
    if work is None:
        raise LookupError(f"未找到作品：JM{wid}")
    if not work.chapters:
        raise ValueError("作品没有章节。")

    plans = []
    for chapter, folder in chapter_folders(work):
        count = source.page_count(chapter.photo_id)
        if not isinstance(count, int) or not 1 <= count <= 999:
            raise ValueError("章节页数无效。")
        plans.append((chapter.photo_id, folder, count))

    root = Path(output) / wid
    root.mkdir(parents=True, exist_ok=True)
    probe = root / ".jm-nokia-download-test"
    try:
        probe.write_bytes(b"")
    finally:
        try:
            probe.unlink()
        except FileNotFoundError:
            pass

    total = sum(count for _, _, count in plans)
    say(f"开始下载 JM{wid}：{len(plans)} 章，{total} 页 -> {root}")
    downloaded = skipped = 0
    failures = []
    for photo_id, folder, count in plans:
        chapter_dir = root / folder
        chapter_dir.mkdir(exist_ok=True)
        for page in range(1, count + 1):
            target = chapter_dir / f"{page:03d}.jpg"
            if not force and target.is_file() and target.stat().st_size > 0:
                skipped += 1
                say(f"  跳过 {folder}/{target.name}")
                continue
            try:
                raw = source.read_page(photo_id, page)
                payload = bytes(raw)
                if not payload.startswith(b"\xff\xd8"):
                    raise ValueError("非 JPEG 数据")
                part = target.with_name(f".{target.name}.part")
                try:
                    part.write_bytes(payload)
                    os.replace(part, target)
                finally:
                    if part.exists():
                        part.unlink()
                downloaded += 1
                say(f"  已保存 {folder}/{target.name}")
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                failures.append((folder, target.name, message))
                say(f"  失败 {folder}/{target.name}：{message}")

    return Result(root, len(plans), total, downloaded, skipped, tuple(failures))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="下载单个 JM 作品到项目图片目录；只写文件，不显示或审阅图片。")
    parser.add_argument("work_id", help="作品编号，如 350234 或 jm350234")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT,
                        help=f"输出根目录，默认：{DEFAULT_OUTPUT}")
    parser.add_argument("--force", action="store_true", help="重新下载已有页面")
    parser.add_argument("--jm-domain", action="append", default=[], metavar="URL",
                        help="可重复指定 JM 域名；默认使用项目内置 HTTPS 域名")
    parser.add_argument("--timeout", type=float, default=8.0, help="单次请求超时秒数")
    parser.add_argument("--retry-times", type=int, default=1,
                        help="失败后的额外重试次数，默认 1")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0。")
    if args.retry_times < 0:
        parser.error("--retry-times 不能为负数。")
    try:
        source = jm_source.make_online_source(
            domains=args.jm_domain or None,
            timeout=args.timeout,
            retry_times=args.retry_times,
        )
        result = download_work(source, args.work_id, args.out, force=args.force)
    except ImportError as exc:
        print(f"下载失败：缺少在线依赖（{exc}）。请先安装 requirements.txt。", file=sys.stderr)
        return 1
    except (OSError, ValueError, LookupError, RuntimeError, jm_source.SourceError) as exc:
        print(f"下载失败：{exc}", file=sys.stderr)
        return 1
    if result.failed:
        print(f"下载未完成：{result.root}，新增 {result.downloaded} 页，跳过 "
              f"{result.skipped} 页，失败 {len(result.failed)} 页。", file=sys.stderr)
        print("可用相同命令重试；已有页面会跳过。", file=sys.stderr)
        return 1
    print(f"下载完成：{result.root}（{result.chapters} 章，{result.pages} 页，"
          f"新增 {result.downloaded}，跳过 {result.skipped}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
