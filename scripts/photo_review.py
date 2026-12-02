#!/usr/bin/env python3
"""Save a small, explicit visual review; never infer facts or read the whole gallery.

--subjects-json is a UTF-8 JSON file, or - to read it from stdin, containing the
complete subject list. Include unreviewed subjects with unknown fields and an explanation.
Only use after opening the original image or receiving an explicit correction.
"""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sys
import tempfile

from photo_visibility import DEFAULT_CONFIG, INDEX_PATH

REVIEW_PATH = "识图数据/参考图看图确认.json"
VERSION = 1
FRAME_VALUES = {"全身", "仅上半身", "下半身或鞋区近景", "其他局部", "未知", "矛盾", "无人", "多人不一"}
LOWER_VALUES = {"可见", "部分可见", "不可见", "未知", "矛盾", "不适用", "多人不一"}
SHOE_VALUES = {"双鞋可见", "鞋可见", "局部或遮挡", "出框或不可见", "赤脚或仅袜", "未知", "矛盾", "不适用", "多人不一"}
SOURCES = {"agent-viewed", "user-confirmed"}


def safe_path(root, relative):
    if not isinstance(relative, str) or not relative or "\x00" in relative or ":" in relative:
        raise ValueError("非法相对路径")
    win = PureWindowsPath(relative)
    if win.drive or win.root or ".." in win.parts:
        raise ValueError("仅允许图库内的相对路径")
    path = (root / Path(*win.parts)).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("路径越出图库")
    return path


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("JSON 包含重复键")
        obj[key] = value
    return obj


def decode_json(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)


def validate_subjects(people):
    if not isinstance(people, list) or not people:
        raise ValueError("主体明细必须是非空列表；无人图也记录一个无人主体")
    labels = set()
    for person in people:
        if not isinstance(person, dict):
            raise ValueError("主体必须是对象")
        label = person.get("主体")
        if not isinstance(label, str) or not label.strip() or label.strip() in labels:
            raise ValueError("主体定位须非空且不重复")
        labels.add(label.strip())
        for field, values in (("取景范围", FRAME_VALUES), ("下装可见度", LOWER_VALUES), ("鞋区可见度", SHOE_VALUES)):
            value = person.get(field)
            if not isinstance(value, str) or value not in values or value == "多人不一":
                raise ValueError("主体字段必须逐人记录：" + field)
        if not isinstance(person.get("依据"), str) or not person["依据"].strip():
            raise ValueError("每个主体须写可见依据；未核对的写明原因")
        if person.get("待核对") is not None and not isinstance(person["待核对"], str):
            raise ValueError("待核对必须是文字")
    if len(people) > 1 and any(p["取景范围"] == "无人" for p in people):
        raise ValueError("无人不能与人物主体并存")
    return people


def validate_record(ident, record):
    if not isinstance(ident, str) or not ident.strip() or not isinstance(record, dict):
        raise ValueError("无效编号或记录")
    if record.get("source") not in SOURCES:
        raise ValueError("确认来源无效")
    if not isinstance(record.get("image"), str) or not record["image"]:
        raise ValueError("缺少原图路径")
    if not isinstance(record.get("image_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", record["image_sha256"]):
        raise ValueError("原图指纹无效")
    for key in ("size", "mtime_ns"):
        if type(record.get(key)) is not int or record[key] < 0:
            raise ValueError("原图文件状态无效")
    timestamp = record.get("confirmed_at")
    if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).tzinfo is None:
        raise ValueError("确认时间须为带时区的 ISO 时间")
    validate_subjects(record.get("subjects"))
    return record


def _document(raw):
    doc = decode_json(raw)
    if not isinstance(doc, dict) or doc.get("version") != VERSION or not isinstance(doc.get("records"), dict):
        raise ValueError("看图确认文件结构/版本无效")
    return doc


def load_reviews(root):
    """Read optional records; a malformed individual record cannot block search."""
    try:
        path = safe_path(root, REVIEW_PATH)
        if not path.exists():
            return {}, "看图确认：尚无记录。"
        doc = _document(path.read_bytes())
    except (OSError, ValueError, UnicodeError, TypeError):
        return {}, "看图确认无法读取；仍使用自动字段和主索引。"
    records, invalid = {}, 0
    for ident, record in doc["records"].items():
        try:
            records[ident] = validate_record(ident, record)
        except (ValueError, TypeError, KeyError):
            invalid += 1
    return records, f"看图确认：读取 {len(records)} 条，忽略无效 {invalid} 条；仅核对已有确认项的原图状态。"


def review_visibility(root, row, record):
    """Validate only this recalled image's metadata; no image bytes during search."""
    try:
        image = safe_path(root, record["image"])
        if image != safe_path(root, row["原图"]):
            return None
        stat = image.stat()
        if not image.is_file() or (stat.st_size, stat.st_mtime_ns) != (record["size"], record["mtime_ns"]):
            return None
    except (OSError, ValueError, KeyError):
        return None
    people = record["subjects"]
    result = {"_subjects": people, "_review_source": record["source"], "_confirmed_at": record["confirmed_at"]}
    for key in ("取景范围", "下装可见度", "鞋区可见度"):
        values = {person[key] for person in people}
        result[key] = next(iter(values)) if len(values) == 1 else "多人不一"
    return result


def _atomic_write(path, data):
    fd, temporary = tempfile.mkstemp(prefix=".photo-review-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_review(root, ident, people, source, replace_user_confirmed=False):
    """Record an explicit observation; no image recognition and no main-table edits."""
    validate_subjects(people)
    if source not in SOURCES:
        raise ValueError("确认来源无效")
    root = root.resolve()
    with safe_path(root, INDEX_PATH).open(encoding="utf-8-sig", newline="") as stream:
        matches = [r for r in csv.DictReader(stream) if r.get("图片编号") == ident]
    if len(matches) != 1:
        raise ValueError("图片编号须在主索引中唯一存在")
    row = matches[0]
    image = safe_path(root, row["原图"])
    path = safe_path(root, REVIEW_PATH)
    previous = path.read_bytes() if path.exists() else None
    doc = _document(previous) if previous is not None else {"version": VERSION, "records": {}}
    # Writes reject any damaged record rather than silently erasing it.
    for key, record in doc["records"].items():
        validate_record(key, record)
    existing = doc["records"].get(ident)
    if existing and existing["source"] == "user-confirmed" and source == "agent-viewed" and not replace_user_confirmed:
        raise ValueError("已有用户确认；要明确替换才可加 --replace-user-confirmed")
    before = image.stat()
    digest = hashlib.sha256()
    with image.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    after = image.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("读图期间原图变化，请重新打开后再记录")
    record = {
        "image": row["原图"], "image_sha256": digest.hexdigest(),
        "size": after.st_size, "mtime_ns": after.st_mtime_ns,
        "source": source, "confirmed_at": datetime.now(timezone.utc).isoformat(),
        "subjects": people,
    }
    validate_record(ident, record)
    doc["records"][ident] = record
    payload = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    try:
        lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise ValueError("另一个写入仍在进行或遗留锁待检查；本次不覆盖")
    try:
        os.close(lock_fd)
        current = path.read_bytes() if path.exists() else None
        if current != previous:
            raise ValueError("看图确认文件已被其他进程修改，请重读后再记录")
        latest = image.stat()
        if (latest.st_size, latest.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("原图已变化，请重看后记录")
        if previous is not None:
            _atomic_write(path.with_suffix(path.suffix + ".bak"), previous)
        _atomic_write(path, payload)
    finally:
        lock.unlink()
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library-root")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--id", required=True, help="主索引中的唯一图片编号")
    parser.add_argument("--subjects-json", required=True, help="完整主体列表 UTF-8 JSON 文件或 - 从 stdin 读；未核对主体填未知")
    parser.add_argument("--source", required=True, choices=sorted(SOURCES))
    parser.add_argument("--replace-user-confirmed", action="store_true", help="仅在明确要求替换已有用户确认时使用")
    args = parser.parse_args(argv)
    raw = args.library_root
    if not raw:
        settings = decode_json(Path(args.config).expanduser().read_bytes())
        raw = settings.get("photography_library_root") if isinstance(settings, dict) else None
    if not isinstance(raw, str) or not Path(raw).expanduser().is_absolute():
        raise ValueError("图库根目录须为绝对路径")
    root = Path(raw).expanduser().resolve()
    raw_subjects = sys.stdin.buffer.read() if args.subjects_json == "-" else Path(args.subjects_json).expanduser().read_bytes()
    people = decode_json(raw_subjects)
    save_review(root, args.id, people, args.source, args.replace_user_confirmed)
    print(f"已保存 {args.id} 的 {len(people)} 个主体看图记录；原图、描述、自动补充表和主索引未改。")
    print(root / REVIEW_PATH)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, csv.Error) as exc:
        raise SystemExit(f"错误：{exc}")

