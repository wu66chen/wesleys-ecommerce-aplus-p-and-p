"""Locate embedded Office images and copy a chosen original without re-encoding."""
import argparse
import filecmp
import hashlib
import json
import os
import posixpath
import re
import tempfile
from collections import defaultdict
from itertools import count
from pathlib import Path, PurePosixPath
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


def local(name):
    return name.rsplit("}", 1)[-1]


def attribute(element, key):
    return next((v for k, v in element.attrib.items() if local(k) == key), "")


def package_relationships(package):
    members = set(package.namelist())
    relationships = defaultdict(dict)
    external_images = []
    for relpart in members:
        part = PurePosixPath(relpart)
        if part.parent.name != "_rels" or not part.name.endswith(".rels"):
            continue
        owner = "" if relpart == "_rels/.rels" else str(part.parent.parent / part.name[:-5])
        for item in ET.fromstring(package.read(relpart)):
            kind = item.get("Type", "").rsplit("/", 1)[-1]
            rid, target = item.get("Id"), item.get("Target", "")
            if item.get("TargetMode", "").lower() == "external":
                if kind == "image":
                    external_images.append({"part": owner, "id": rid, "target": target})
                continue
            target = target.partition("#")[0]
            path = posixpath.normpath(posixpath.join(posixpath.dirname(owner), target)).lstrip("/")
            if path not in members:
                path = unquote(path)
            if path in members:
                relationships[owner][rid] = (kind, path)
    return relationships, external_images


def image_targets(container, relationships):
    for elem in container.iter():
        if local(elem.tag) not in {"blip", "svgBlip", "imagedata"}:
            continue
        for key, rid in elem.attrib.items():
            if local(key) in {"embed", "link", "id"} and rid in relationships:
                kind, path = relationships[rid]
                if kind == "image":
                    yield path


def anchor_cell(anchor):
    origin = next((e for e in anchor if local(e.tag) == "from"), None)
    if origin is None:
        return ""
    values = {local(e.tag): e.text for e in origin}
    if "col" not in values or "row" not in values:
        return ""
    column = int(values["col"]) + 1
    letters = ""
    while column > 0:
        column, digit = divmod(column - 1, 26)
        letters = chr(65 + digit) + letters
    return letters + str(int(values["row"]) + 1)


def excel_locations(package, links, locations):
    workbook = "xl/workbook.xml"
    cell_images = {}
    for owner in links:
        if PurePosixPath(owner).name.lower() != "cellimages.xml":
            continue
        for pic in ET.fromstring(package.read(owner)).iter():
            if local(pic.tag) != "pic":
                continue
            name = next((e.get("name") for e in pic.iter() if local(e.tag) == "cNvPr"), None)
            if name:
                cell_images[name] = set(image_targets(pic, links[owner]))

    for sheet in ET.fromstring(package.read(workbook)).iter():
        if local(sheet.tag) != "sheet":
            continue
        kind, part = links[workbook].get(attribute(sheet, "id"), ("", ""))
        if kind != "worksheet":
            continue
        title = sheet.get("name", part)
        tree = ET.fromstring(package.read(part))
        for drawing in tree:
            if local(drawing.tag) != "drawing":
                continue
            kind, target = links[part].get(attribute(drawing, "id"), ("", ""))
            if kind != "drawing":
                continue
            for anchor in ET.fromstring(package.read(target)):
                cell = anchor_cell(anchor)
                for media in image_targets(anchor, links[target]):
                    locations[media].add(f"{title}!{cell}" if cell else title)
        if cell_images:
            for cell in tree.iter():
                if local(cell.tag) != "c":
                    continue
                for value in cell:
                    if local(value.tag) not in {"f", "v"}:
                        continue
                    match = re.search(r'\bDISPIMG\(\s*"([^"]+)"', value.text or "", re.I)
                    if match:
                        for media in cell_images.get(match[1], ()):
                            locations[media].add(f"{title}!{cell.get('r', '')}")


def inventory(package):
    names = set(package.namelist())
    if not {"xl/workbook.xml", "word/document.xml"} & names:
        raise ValueError("该文件未识别为 Word 或 Excel 的 OOXML 包")
    links, external = package_relationships(package)
    media = {n for n in names if n.startswith(("xl/media/", "word/media/")) and not n.endswith("/")}
    owners, locations = defaultdict(set), defaultdict(set)
    for part, refs in links.items():
        for rid, (kind, target) in refs.items():
            if kind == "image":
                media.add(target)
                owners[target].add(f"{part}#{rid}")
        if part.startswith("word/") and part.endswith(".xml") and any(v[0] == "image" for v in refs.values()):
            tree = ET.fromstring(package.read(part))
            paragraphs = (e for e in tree.iter() if local(e.tag) == "p")
            for index, para in enumerate(paragraphs, 1):
                for target in image_targets(para, refs):
                    locations[target].add(f"{part} · 段落 {index}")
    if "xl/workbook.xml" in names:
        excel_locations(package, links, locations)
    images = {m: {"bytes": package.getinfo(m).file_size, "locations": sorted(locations[m]),
                  "parts": sorted(owners[m])} for m in sorted(media)}
    return {"images": images, "external_image_refs": sorted(external, key=lambda e: (e["part"], e["id"]))}


def save_original(data, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".aplus-", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_bytes(data)
        for index in count(1):
            candidate = output if index == 1 else output.with_name(f"{output.stem}_{index}{output.suffix}")
            if candidate.exists():
                if candidate.is_file() and filecmp.cmp(temporary, candidate, shallow=False):
                    return candidate
                continue
            try:
                if os.name == "nt":
                    temporary.rename(candidate)  # Windows rename never replaces an existing file.
                else:
                    os.link(temporary, candidate)
                return candidate
            except FileExistsError:
                if candidate.is_file() and filecmp.cmp(temporary, candidate, shallow=False):
                    return candidate
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="列出 Word/Excel 包内图片，按选定的媒体成员无损提取。")
    parser.add_argument("document", type=Path)
    parser.add_argument("--member", help="清单中的媒体路径，例如 xl/media/image5.png")
    parser.add_argument("--output", type=Path, help="带原图片扩展名的输出文件名")
    args = parser.parse_args()
    if bool(args.member) != bool(args.output):
        parser.error("--member 和 --output 配套使用")
    try:
        with ZipFile(args.document) as package:
            report = inventory(package)
            if not args.member:
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return
            if args.member not in report["images"]:
                raise ValueError("所选成员不在包内图片清单中")
            suffix = PurePosixPath(args.member).suffix.lower()
            extensions = {suffix}
            if suffix in {".jpeg", ".jpg"}:
                extensions.update({".jpeg", ".jpg"})
            if args.output.suffix.lower() not in extensions:
                raise ValueError("输出文件名须保留原图扩展名")
            data = package.read(args.member)
        saved = save_original(data, args.output)
        digest = hashlib.sha256(data).hexdigest()
        if hashlib.sha256(saved.read_bytes()).hexdigest() != digest:
            raise ValueError("写出文件与原始媒体字节不一致")
        print(json.dumps({"path": str(saved.resolve()), "member": args.member, "sha256": digest},
                         ensure_ascii=False))
    except (BadZipFile, ET.ParseError, OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"未能读取或提取图片：{exc}\n")


if __name__ == "__main__":
    main()
