#!/usr/bin/env python3
"""Derive conservative visibility hints from the existing text CSV, without images.

Run explicitly to create/update the supplementary CSV. Importing is read-only.
The hints are text-derived candidates, not visual ground truth.
"""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

VERSION = "1"
INDEX_PATH = "识图数据/参考图检索索引.csv"
SUPPLEMENT_PATH = "识图数据/参考图可见度补充索引.csv"
DEFAULT_CONFIG = Path.home() / ".agents/config/wesleys-ecommerce-aplus-p-and-p.json"
SOURCE_FIELDS = ("图片编号", "原图", "描述", "候选主类", "检索摘要", "场景与摄影",
                 "人物与鞋区", "产品摆位", "可借用项", "Pin 来源")
OUTPUT_FIELDS = ("图片编号", "取景范围", "下装可见度", "鞋区可见度", "主体明细JSON",
                 "提取依据", "待核对", "源记录SHA256", "提取版本")
PERSON = r"(?:人物|幼童|儿童|幼儿|婴儿|男童|女童|男孩|女孩|小孩|男性|女性|成人|男子|女子|母亲|父亲)"
MULTI = re.compile(r"(?:[两二三四五六七八九十多数]|[2-9])(?:名|个|位)?" + PERSON +
                   r"|[两三四五六七八九十多]人|另一(?:名|位|个)|人物\s*[2-9二三四]|拼图|拼贴|九宫格")
SUBJECT = re.compile(r"^(?:[-*+]\s*|\d+[.、]\s*)?(?:人物\s*[0-9一二三四五六七八九十]+[^：:\n]*|"
                     r"(?:左侧|右侧|中间|中央|左边|右边|前景|背景|前排|后排|中部|左方|右方|左|右)"
                     r"[^：:\n]{0,15}" + PERSON + r"[^：:\n]{0,20})(?:[：:]|$)")


def row_fingerprint(row):
    """Exact source values; edits to a source row invalidate its derived hints."""
    values = [row.get(key, "") or "" for key in SOURCE_FIELDS]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def clean(text):
    return (text or "").replace("**", "").replace("__", "").strip()


def short(text, limit=180):
    text = re.sub(r"\s+", " ", clean(text)).strip(" -")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def hit(text, pattern):
    return bool(re.search(pattern, text, re.I))


def useful_lines(text, pattern):
    return [line for line in clean(text).splitlines() if hit(line, pattern)]


def _positive(text, pattern):
    """Avoid reading a nearby explicit absence as positive evidence."""
    for clause in re.split(r"[\n，,。；;]", text):
        for match in re.finditer(pattern, clause, re.I):
            before, after = clause[:match.start()], clause[match.end():]
            if hit(before[-9:], r"未见|看不到|无法(?:确认|判断|看清)|没有|未穿|不见|不可见|不适用"):
                continue
            if re.match(r".{0,5}(?:不可见|出框|未入镜|无法确认|不确定)", after):
                continue
            return True
    return False


def split_subjects(people, summary):
    """Only explicit subject headings permit combining evidence for one person."""
    people = clean(people)
    lines = people.splitlines()
    starts = [(i, SUBJECT.match(line.strip())) for i, line in enumerate(lines)]
    starts = [(i, match) for i, match in starts if match]
    multi = bool(MULTI.search(people + "\n" + summary)) or len(starts) > 1
    if multi and len(starts) < 2:
        return [("多人（未分清）", "")], True, "多人描述未能按主体拆开，需看原图指定人物"
    if len(starts) > 1:
        subjects = []
        for n, (i, match) in enumerate(starts):
            end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
            label = re.split(r"[：:]", match.group(0), maxsplit=1)[0].lstrip("-*+ ").strip()
            subjects.append((short(label, 70), "\n".join(lines[i:end])))
        return subjects, True, "多人各自提取，推荐前仍须指定主体"
    return [("单一主体", people)], False, ""


def derive_subject(label, people, context=""):
    text = clean(people)
    combined = text + ("\n" + clean(context) if context else "")
    notes = []
    evidence = []
    foot_lines = useful_lines(text, r"feet_view|鞋区|脚部|双脚|两脚|脚穿|鞋|靴|赤足|赤脚|袜")
    foot = "\n".join(foot_lines)
    head_out = hit(text, r"(?:头部|头顶|面部).{0,7}(?:出框|被裁|未入镜)|未显示头部")
    head_in = _positive(text, r"头部.{0,5}(?:完整|入镜|可见)|面部.{0,5}(?:清晰|可见)")
    foot_out = hit(foot, r"(?:双脚|两脚|脚部|足部|鞋(?:子|履|区)?).{0,8}(?:出框|未入镜|不可见)|未显示脚部")
    foot_both = _positive(foot, r"(?:双脚|两脚|双鞋|双靴|两只鞋|两只脚)(?:均|都)?(?:完整|清晰)?(?:可见|入镜)")
    worn = _positive(foot, r"(?:穿(?:着)?|脚上|搭配)[^。；;\n]{0,28}(?:鞋|靴)|可辨原鞋|(?:鞋面|鞋头|鞋底|鞋带|鞋扣).{0,5}(?:可见|清晰)|(?:仅见|可见|露出|仅露).{0,5}鞋(?:跟|头|面)")
    # An explicit shoe-area label plus a definite shoe type is evidence even
    # when the description omits 'wearing'. Require both feet here; do not
    # promote guesses such as 'possibly Mary Janes' or 'shoe type unclear'.
    shoe_types = r"玛丽珍鞋|乐福鞋|皮鞋|运动鞋|帆布鞋|板鞋|凉鞋|拖鞋|洞洞鞋|平底鞋|布鞋|袜鞋|短靴|长靴|雪地靴"
    labelled_shoe = any(
        _positive(clause, shoe_types)
        for line in useful_lines(text, r"鞋区\s*[：:]")
        if not hit(line, r"可能|疑似|似乎|是否|无法|不确定|未见|不明|不清|未穿|没穿|没有穿|不是|并非")
        for clause in re.split(r"[，,。；;]", line)
    )
    worn = worn or (foot_both and labelled_shoe)
    barefoot = hit(foot, r"赤脚|赤足|光脚|未穿鞋|没有穿鞋|没穿鞋|仅(?:穿|着)?袜(?!鞋)|只(?:穿|着)袜(?!鞋)")
    uncertain_wear = hit(foot, r"赤(?:脚|足)或|是否穿鞋|有无鞋|无法.{0,6}(?:确认|判断).{0,5}(?:鞋履|穿鞋)|"
                         r"(?:可能|疑似).{0,6}(?:穿.{0,6}鞋|鞋子)|未见(?:明确)?鞋履")
    unknown_shoe = hit(foot, r"(?:鞋款|鞋型|鞋履).{0,7}(?:不可判断|无法判断|无法确认|不确定)|无法.{0,6}(?:判断|确认).{0,5}(?:鞋款|鞋型)")
    obstructed = hit(foot, r"(?:鞋[^，。；;\n]{0,16}|脚[^，。；;\n]{0,16})(?:遮挡|仅露|只露|局部可见|部分可见)|"
                    r"(?:局部|部分).{0,10}(?:鞋|靴)|(?:仅见|仅露|只露).{0,5}鞋|鞋区.{0,8}(?:模糊|不清)")
    separate_foot = hit(foot, r"左脚|右脚|一只脚|另一只脚|一只鞋")
    count_conflict = foot_both and hit(foot, r"(?:仅|只|单脚|一只脚).{0,3}(?:可见|入镜)|(?:仅|只).{0,3}(?:左脚|右脚|一只鞋)")
    if count_conflict:
        shoe = "矛盾"
        notes.append("双脚与单脚可见描述冲突")
    elif foot_out and not worn and not foot_both:
        shoe = "出框或不可见"
    elif uncertain_wear:
        shoe = "未知"
        notes.append("是否穿鞋不明确")
    elif barefoot and worn:
        shoe = "矛盾"
        notes.append("穿鞋与赤脚/仅袜描述冲突")
    elif barefoot:
        shoe = "赤脚或仅袜"
    elif foot_out and (foot_both or worn):
        shoe = "局部或遮挡" if separate_foot or obstructed else "矛盾"
        notes.append("脚/鞋出框与可见描述并存")
    elif foot_out:
        shoe = "出框或不可见"
    elif worn and obstructed:
        shoe = "局部或遮挡"
    elif worn and foot_both:
        shoe = "双鞋可见"
    elif worn:
        shoe = "鞋可见"
    else:
        shoe = "未知"
    if unknown_shoe and worn:
        notes.append("有穿鞋线索，鞋款结构仍不明确")

    upper_lines = useful_lines(combined, r"上半身|半身特写|面部特写|上身近景")
    only_upper = any(hit(line, r"(?:仅|只)(?:显示|可见|见|拍到|展示)?.{0,5}(?:上半身|上身)|"
                        r"上半身.{0,8}(?:特写|近景)|面部特写")
                     and not hit(line, r"(?:及|与|和).{0,8}(?:腿部|下半身|下身)|下半身特写") for line in upper_lines)
    lower_close = hit(combined, r"(?:仅|只)(?:显示|可见|见|拍到|展示)?(?:人物的|人物|其|的)?(?:下半身|腿部|脚部|足部)|"
                      r"(?:下半身|腿部|脚部|足部|鞋区|鞋履).{0,8}(?:特写|近景)|"
                      r"(?:特写|聚焦|近景).{0,6}(?:小腿|膝盖|脚部|鞋履|鞋区)")
    full = _positive(combined, r"全身(?:入镜|照|站立|展示|构图)|全人(?:入镜|[。\n]|$)|focus\s*[:：]\s*全人")
    inferred_full = head_in and foot_both and not head_out and not foot_out and not lower_close and not only_upper
    upper_shoe_conflict = only_upper and shoe in {"双鞋可见", "鞋可见", "局部或遮挡", "赤脚或仅袜"}
    if (full and (only_upper or lower_close or head_out or foot_out)) or (only_upper and lower_close) or count_conflict or upper_shoe_conflict:
        framing = "矛盾"
        notes.append("全身/局部/裁切描述冲突")
    elif only_upper:
        framing = "仅上半身"
    elif lower_close:
        framing = "下半身或鞋区近景"
    elif full or inferred_full:
        framing = "全身"
    elif head_out or foot_out or hit(combined, r"身体部分可见|裁切至|裁到|局部特写"):
        framing = "其他局部"
    else:
        framing = "未知"

    lower_lines = useful_lines(text, r"下装|下身|下半身|裤|裙|连体|裙摆|裤脚|腿部")
    lower_text = "\n".join(lower_lines)
    lower_absent = hit(lower_text, r"(?:下装|下半身|下身|裙摆|裤子).{0,6}(?:不可见|未显示|未入镜|出框)|"
                       r"(?:未见|看不到|无法确认|未显示).{0,4}(?:下装|下半身|下身)")
    lower_partial = hit(lower_text, r"(?:下装|下半身|下身|裤|裙摆|腿部)[^。；;\n]{0,10}(?:部分|局部|遮挡|裁切)|"
                        r"(?:部分|局部|仅露出|只露出).{0,8}(?:裙摆|裤|下装)")
    garment = _positive(lower_text, r"裤|裙|连体衣|连体服")
    explicit_lower = _positive(lower_text, r"下(?:半身|身|装).{0,8}(?:穿|着|为|可见|清楚)|"
                               r"(?:裤脚|裙摆|裤腿).{0,12}(?:褶皱|刺绣|卷边|可见|露出|拼接)|"
                               r"(?:可见|露出).{0,8}(?:下装|裙摆|裤脚)")
    lower_positive = garment and (framing in {"全身", "下半身或鞋区近景"} or explicit_lower)
    if lower_absent and lower_positive or only_upper and explicit_lower:
        lower = "矛盾"
        notes.append("下装可见性描述冲突")
    elif lower_absent:
        lower = "不可见"
    elif lower_partial:
        lower = "部分可见"
    elif only_upper:
        lower = "不可见" if not garment else "未知"
    elif lower_positive:
        lower = "可见"
    else:
        lower = "未知"
    if lower == "矛盾" and framing == "仅上半身":
        framing = "矛盾"
    # Include only compact provenance; readers can open the original description.
    relevant = foot_lines[:2] + useful_lines(combined, r"全身|全人|上半身|下半身|head_view|头部")[:2] + lower_lines[:1]
    for line in relevant:
        line = short(line, 100)
        if line and line not in evidence:
            evidence.append(line)
    if "未知" in (framing, lower, shoe):
        notes.append("部分可见性未写明")
    return {"主体": label, "取景范围": framing, "下装可见度": lower, "鞋区可见度": shoe,
            "依据": short("；".join(evidence), 260), "待核对": "；".join(dict.fromkeys(notes))}


def derive_row(row):
    people = clean(row.get("人物与鞋区", ""))
    summary = clean(row.get("检索摘要", ""))
    no_person = bool(re.fullmatch(r"[-*\s]*(?:无明确人物|无人(?:物)?|不适用|无)(?=$|[。！!;；,，、:：\s（(])[^\n]*", people))
    no_person = no_person or (not people and hit(summary, r"无人|无人物"))
    if no_person:
        records = [{"主体": "无人", "取景范围": "无人", "下装可见度": "不适用", "鞋区可见度": "不适用",
                    "依据": short(people or summary), "待核对": "无人产品/场景按摆位与摄影用途另行检索"}]
        warning = ""
    else:
        subjects, multi, warning = split_subjects(people, summary)
        records = []
        for label, block in subjects:
            context = "" if multi else summary + "\n" + clean(row.get("场景与摄影", ""))
            records.append(derive_subject(label, block, context))
    def aggregate(field):
        values = {item[field] for item in records}
        return next(iter(values)) if len(values) == 1 else "多人不一"
    notes = [warning] + [record["待核对"] for record in records]
    return {"图片编号": row.get("图片编号", ""), "取景范围": aggregate("取景范围"),
            "下装可见度": aggregate("下装可见度"), "鞋区可见度": aggregate("鞋区可见度"),
            "主体明细JSON": json.dumps(records, ensure_ascii=False, separators=(",", ":")),
            "提取依据": short("；".join(record["主体"] + "：" + record["依据"] for record in records), 300),
            "待核对": short("；".join(dict.fromkeys(note for note in notes if note)), 240),
            "源记录SHA256": row_fingerprint(row), "提取版本": VERSION}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library-root", help="图库根目录，临时覆盖配置")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="共享 JSON 配置")
    parser.add_argument("--output", help="补充 CSV 输出位置，默认在图库识图数据目录")
    args = parser.parse_args(argv)
    raw = args.library_root
    if not raw:
        settings = json.loads(Path(args.config).expanduser().read_text(encoding="utf-8-sig"))
        raw = settings.get("photography_library_root")
    if not isinstance(raw, str) or not raw.strip() or not Path(raw).expanduser().is_absolute():
        raise ValueError("需要有效的图库绝对路径")
    root = Path(raw).expanduser().resolve()
    source = root / INDEX_PATH
    output = Path(args.output).expanduser().resolve() if args.output else root / SUPPLEMENT_PATH
    if output == source.resolve() or output.suffix.lower() != ".csv":
        raise ValueError("只可写补充 CSV，不能覆盖主索引、原图或 Markdown")
    if output.exists():
        with output.open(encoding="utf-8-sig", newline="") as handle:
            if next(csv.reader(handle), None) != list(OUTPUT_FIELDS):
                raise ValueError("输出位置已有其他文件，不予覆盖")
    with source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not set(SOURCE_FIELDS).issubset(reader.fieldnames or []):
            raise ValueError("主索引字段不完整")
        rows = list(reader)
    ids = [row.get("图片编号") for row in rows]
    if any(not identifier for identifier in ids) or len(ids) != len(set(ids)):
        raise ValueError("主索引包含空编号或重复编号")
    derived = [derive_row(row) for row in rows]
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".visibility-", suffix=".tmp", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS)
            writer.writeheader()
            writer.writerows(derived)
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print(f"已提取 {len(derived)} 条文字可见度记录：{output}")
    print("原图、描述与主索引未改；未知/矛盾须按入选原图核对。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, csv.Error) as exc:
        raise SystemExit(f"错误：{exc}")
