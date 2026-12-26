"""Build a Nokia Web catalog for one local work without modifying its images."""
import argparse
import json
from pathlib import Path
import re
import sys

SUFFIXES = {".jpg", ".jpeg", ".png"}
MAX_ITEMS = 999
MAX_CATALOG_BYTES = 1024 * 1024


def natural_key(path):
    parts = re.split(r"([0-9]+)", path.name.casefold())
    return tuple(int(x) if i % 2 else x for i, x in enumerate(parts)), path.name


def linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def label(value, limit):
    return " ".join(value.split())[:limit]


def chapter(root, folder, title):
    pages = []
    for path in sorted(folder.iterdir(), key=natural_key):
        if linked(path) or path.suffix.lower() not in SUFFIXES or not path.is_file():
            continue
        rel = path.relative_to(root)
        if ":" in rel.as_posix() or path.resolve() != path:
            raise ValueError(f"不支持的图片路径：{rel}")
        pages.append(rel.as_posix())
        if len(pages) > MAX_ITEMS:
            raise ValueError(f"单章图片超过 {MAX_ITEMS} 张：{title}")
    return {"title": title, "pages": pages} if pages else None


def build(root, work_id, title, author="", tags=""):
    match = re.fullmatch(r"(?:JM)?([1-9][0-9]{0,11})", work_id.strip(), re.IGNORECASE | re.ASCII)
    if not match:
        raise ValueError("编号须为 1–12 位正整数，可加 JM 前缀，不可有前导零。")
    chapters = []
    top = chapter(root, root, "正文")
    if top:
        chapters.append(top)
    for folder in sorted(root.iterdir(), key=natural_key):
        if linked(folder) or not folder.is_dir() or folder.resolve() != folder:
            continue
        item = chapter(root, folder, label(folder.name, 80) or "未命名章节")
        if item:
            chapters.append(item)
            if len(chapters) > MAX_ITEMS:
                raise ValueError(f"章节超过 {MAX_ITEMS} 个。")
    if not chapters:
        raise ValueError("未找到 JPEG/PNG；仅扫描根目录及一级子目录。")
    work = {"id": match[1], "title": label(title, 80) or label(root.name, 80) or f"JM{match[1]}",
            "author": label(author, 60), "tags": label(tags, 100), "chapters": chapters}
    payload = (json.dumps([work], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(payload) > MAX_CATALOG_BYTES:
        raise ValueError("生成的目录超过阅读器 1 MiB 上限。")
    return payload, len(chapters), sum(len(ch["pages"]) for ch in chapters)


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本地 JPEG/PNG 生成 Nokia Web 目录；不修改原图。")
    parser.add_argument("directory", type=Path, help="作品根目录（只扫描根目录和一级子目录）")
    parser.add_argument("--id", required=True, help="作品编号，如 201 或 JM201")
    parser.add_argument("--title", default="", help="作品标题，默认取目录名")
    parser.add_argument("--author", default="")
    parser.add_argument("--tags", default="")
    parser.add_argument("--name", default="catalog.json", help="根目录内的输出文件名，默认 catalog.json")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.json", args.name, re.IGNORECASE | re.ASCII):
        parser.error("--name 必须是简单 JSON 文件名，例如 catalog-v2.json。")
    # Windows treats these names as devices, even with a .json suffix.
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", Path(args.name).stem, re.IGNORECASE | re.ASCII):
        parser.error("--name 不能使用 Windows 保留设备名。")
    try:
        root = args.directory.resolve(strict=True)
        if not root.is_dir() or root == Path(root.anchor):
            raise ValueError("请指定一个作品目录，而非文件或整个磁盘。")
        out = root / args.name
        if out.exists() or linked(out):
            raise FileExistsError(out)
        payload, chapters, pages = build(root, args.id, args.title, args.author, args.tags)
        with out.open("xb") as file:
            file.write(payload)
    except FileExistsError as exc:
        print(f"输出已存在，未覆盖：{exc.filename or exc}；可用 --name 指定新文件名。", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"导入失败：{exc}", file=sys.stderr)
        return 1
    print(f"已生成：{out}（{chapters} 章，{pages} 页）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
