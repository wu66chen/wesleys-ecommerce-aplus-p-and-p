#!/usr/bin/env python3
"""Read-only candidate search over the existing photography CSV index.

Examples (quote each synonym group in PowerShell):
  python search_photo_library.py --purpose full-outfit --terms "针织|毛衣" "长裤|短裤"
  python search_photo_library.py --purpose shoe-detail --terms "袜口|裤脚" "鞋面"
  python search_photo_library.py --library-root "<图库绝对路径>" --ids IMAGE_ID

Terms are whitespace-separated OR groups; | separates synonyms within a group.
Order: purpose tier, number of matched groups, image ID. No similarity score.
Only the index/review records, reviewed entries' metadata and selected paths are read;
MDs/image bytes are not opened, and nothing is written.
"""

import argparse
import csv
import json
from pathlib import Path, PureWindowsPath
import re
import sys

from photo_visibility import VERSION as VISIBILITY_VERSION, SUPPLEMENT_PATH, row_fingerprint
from photo_review import (FRAME_VALUES, LOWER_VALUES, SHOE_VALUES,
                          load_reviews, review_visibility)


DEFAULT_CONFIG = Path.home() / ".agents/config/wesleys-ecommerce-aplus-p-and-p.json"
INDEX_PATH = "识图数据/参考图检索索引.csv"
FIELDS = ("检索摘要", "场景与摄影", "人物与鞋区", "产品摆位", "可借用项", "候选主类")
PURPOSES = ("full-outfit", "shoe-detail", "product", "upper-detail", "scene")
IGNORED = re.compile(r"(?:这是一张|这是一组|一张|一组)?连续照片[。；]?|连续摄影")
CLAUSES = re.compile(r"[\n，,。；;！？!?]|但是|然而|不过")
NEG_BEFORE = re.compile(r"(?:未见|不见|看不到|看不清|无法(?:确认|判断|辨认|观察|看清)|"
                        r"没有(?:穿|显示|露出)?|未(?:穿|显示|露出)|不适用|无明确|无)[^：:]{0,8}$")
NEG_AFTER = re.compile(r"^[^：:]{0,5}(?:不可见|不清晰|无法辨认|无法确认|出框|未入镜|被遮挡|未(?:完全)?(?:可见|显示))")


def clean(value):
    return IGNORED.sub("", value or "").replace("**", "").strip()


def brief(value, length=170):
    value = re.sub(r"\s+", " ", clean(value)).strip(" -，。")
    return value if len(value) <= length else value[:length - 1] + "…"


def negated(clause, start, end):
    # A local heuristic, not a language/vision model. Preserve uncertainty below.
    return bool(NEG_BEFORE.search(clause[:start]) or NEG_AFTER.search(clause[end:]))


def evidence(row, pattern, fields=("检索摘要", "人物与鞋区"), exclude=None):
    regex = re.compile(pattern, re.I)
    for field in fields:
        for clause in CLAUSES.split(row.get(field, "")):
            if exclude and re.search(exclude, clause):
                continue
            for match in regex.finditer(clause):
                if not negated(clause, *match.span()):
                    return f"{field}「{brief(clause, 74)}」"
    return ""


def term_matches(row, groups, confirmed=None):
    fields = [(field, row.get(field, "")) for field in
              ("检索摘要", "人物与鞋区", "产品摆位", "场景与摄影", "可借用项", "候选主类")]
    if confirmed:
        for person in confirmed["_subjects"]:
            for field in ("主体", "取景范围", "下装可见度", "鞋区可见度", "依据"):
                fields.append((f"看图确认/{person['主体']}/{field}", person.get(field, "")))
    hits = []
    for group in groups:
        details = []
        for field, value in fields:
            matched = []
            for term in group:
                for clause in CLAUSES.split(value):
                    if any(not negated(clause, *m.span()) for m in
                           re.finditer(re.escape(term), clause, re.I)):
                        matched.append(term)
                        break
            if matched:
                details.append(f"{field}={','.join(matched)}")
                break
        if details:
            hits.append(f"{'|'.join(group)} → {'；'.join(details)}")
    return hits


def purpose_tier(row, purpose, *, known_person=None):
    text = row.get("检索摘要", "") + "\n" + row.get("人物与鞋区", "")
    upper = evidence(row, r"上衣|衬衫|衬衣|T恤|T-shirt|毛衣|针织衫|卫衣|夹克|外套|开衫|背心|马甲")
    lower = evidence(row, r"长裤|短裤|牛仔裤|背带裤|阔腿裤|下装|半身裙|短裙|长裙|下身.{0,5}裤")
    onepiece = evidence(row, r"连衣裙|连体衣|连体裤|连体服")
    outfit = bool((upper and lower) or onepiece)
    feet = evidence(row, r"双脚(?:均|都)?(?:完整|清晰)?(?:可见|入镜)|双脚完整|两只脚.{0,4}可见|脚部完整")
    shoes = evidence(row, r"脚穿|鞋面|鞋头|鞋底|运动鞋|皮鞋|板鞋|凉鞋|平底鞋|玛丽珍|靴子|短靴|长靴|雨靴|雪地靴|乐福鞋|穿.{0,6}鞋")
    foot_crop = re.search(r"(?:脚部|双脚|脚|足部).{0,4}(?:出框|未入镜)|未显示脚部", text)
    no_shoes = re.search(r"未见.{0,4}鞋|没有穿鞋|看不到鞋|无法.{0,4}鞋|赤脚|仅穿袜", text)
    upper_only = re.search(r"仅(?:显示|可见|展示|拍到|露出)?(?:人物)?(?:的)?(?:上半身|上身)|"
                           r"只(?:显示|可见|展示|拍到|露出)(?:上半身|上身)|"
                           r"(?:下半身|下身).{0,3}(?:出框|未入镜)|面部特写|半身特写", text)
    multi = re.search(r"(?:[两二三四五六七八九十多数]|[2-9])(?:名|个|位)(?:小)?(?:幼童|儿童|幼儿|婴儿|男童|女童|男孩|女孩|小孩|人物|人)|"
                      r"[两三四五六七八九十多]人|另一(?:名|位|个)|人物\s*[2-9二三四]|左侧人物|右侧人物|"
                      r"左侧.{0,8}(?:女孩|男孩|女童|男童)[\s\S]*右侧.{0,8}(?:女孩|男孩|女童|男童)|"
                      r"图[2-9二三四]|九宫格|拼图|拼贴", text)
    warnings = []
    if multi:
        warnings.append("多人/多图线索：须人工指定主体，衣服与脚部线索可能来自不同人物")
    if foot_crop:
        warnings.append("有脚部出框线索；不等于仅上半身，需看图确认裁切")
    if no_shoes:
        warnings.append("有鞋履缺失/不可确认/赤脚线索；不能据关键词认定穿鞋")
    if re.search(r"未见.{0,3}下装|下装.{0,3}(?:不可见|未显示)|无法.{0,4}下装", text):
        warnings.append("下装有否定/未知描述，需看图确认")
    if upper_only and outfit:
        warnings.append("上身裁切与下装文字并存，保留候选并看图核实")
    if purpose == "full-outfit":
        if upper_only and not outfit:
            return None, "明确上半身/面部特写线索", warnings
        if outfit and feet and shoes and not (foot_crop or no_shoes or multi):
            return 0, f"完整穿搭＋双脚＋鞋履文字线索；{feet}；{shoes}", warnings
        if outfit and (feet or shoes) and not (foot_crop or no_shoes):
            return 1, f"穿搭＋脚部/鞋履线索；{feet or shoes}", warnings
        if outfit:
            return 2, f"整套穿搭候选，脚/鞋仍待确认；{lower or onepiece}", warnings
        return 3, "上下装或脚部信息不齐，保留未知候选", warnings
    if purpose == "shoe-detail":
        detail = evidence(row, r"袜口|裤脚|鞋面|鞋头|鞋带|鞋扣|鞋底|脚踝")
        crop = evidence(row, r"(?:下半身|下身|腿部|脚部|足部|鞋履|鞋子|鞋区).{0,14}(?:特写|近景|局部)|"
                        r"(?:特写|近景|聚焦|局部).{0,14}(?:下半身|腿部|脚部|足部|鞋)|"
                        r"(?:仅|只)(?:显示|可见|展示|拍到|露出)?.{0,4}(?:下半身|腿部|脚部)",
                        ("检索摘要", "人物与鞋区", "场景与摄影"), exclude=r"全身|整体穿搭|整体造型")
        if crop and detail and not no_shoes:
            return 0, f"鞋区/下半身近景＋局部细节；{crop}；{detail}", warnings
        if (crop and shoes) or (detail and shoes and not foot_crop):
            return 1, f"鞋区细节候选；{crop or detail}", warnings
        if crop or detail or shoes:
            return 2, f"局部/鞋履文字线索，画幅待确认；{crop or detail or shoes}", warnings
        return 3, "鞋区信息未知，保留候选", warnings
    if purpose == "product":
        layout = evidence(row, r"平铺|挂拍|静物|摆拍|产品特写|单品展示", FIELDS[:-1])
        shoe_product = evidence(row, r"鞋|靴", ("检索摘要", "产品摆位"))
        support = evidence(row, r"支撑面|台面|桌面|木板|石板|地面|凳面|台阶|底座|展示台", ("检索摘要", "产品摆位", "场景与摄影"))
        no_person = evidence(
            row, r"无人(?:物)?|无模特|无明确人物", ("检索摘要", "人物与鞋区", "产品摆位"),
            exclude=r"无人.{0,8}(?:时|才|则)|(?:仅当|如果|若).*无人|(?:非|不是|并非)无人|省略|不适用")
        person = evidence(row, r"身穿|脚穿|人物位置|姿势|(?:一|两|三|数)(?:名|个|位)(?:小)?(?:幼童|儿童|幼儿|婴儿|男童|女童|男孩|女孩)")
        if known_person is not None:
            person = "看图确认有人" if known_person else ""
            no_person = "" if known_person else "看图确认无人"
        mixed_clothing = evidence(row, r"衣物|服装|针织衫|毛衣|衬衫|长裤|短裤|连衣裙|套装", ("检索摘要",))
        if shoe_product and mixed_clothing and not person:
            return 2, f"鞋与服装拼搭，作为组合摆位补充候选；{mixed_clothing}", warnings
        if shoe_product and person:
            return 3, f"有人穿着线索，作为补充候选；{shoe_product}", warnings
        if shoe_product and no_person and (layout or support):
            return 0, f"无人鞋履＋产品摆位/支撑面线索；{layout or support}", warnings
        if shoe_product and (no_person or ((layout or support) and not person)):
            return 1, f"鞋履静物候选；{no_person or layout or support}", warnings
        if shoe_product and not person:
            return 2, f"鞋履产品线索，是否无人待确认；{shoe_product}", warnings
        if layout:
            return 3, f"服装/其他静物摆位补充候选；{layout}", warnings
        return 4, "无人鞋履产品信息未知，保留候选", warnings
    if purpose == "upper-detail":
        detail = evidence(row, r"领口|袖口|纽扣|胸前|领子|刺绣|面料|编织|针织纹理")
        crop = evidence(row, r"上半身|上身|半身特写|胸部特写")
        if upper and detail and crop:
            return 0, f"上身近景＋细节；{crop}；{detail}", warnings
        if upper and (detail or crop):
            return 1, f"上装细节/画幅线索；{detail or crop}", warnings
        return (2 if upper else 3), (f"上装线索；{upper}" if upper else "上装信息未知，保留候选"), warnings
    scene = evidence(row, r"布景|布置|场景|街道|草地|庭院|花园|海滩|摄影棚|室内|户外|背景", ("检索摘要", "场景与摄影"))
    return (0 if scene else 3), (f"环境/布景线索；{scene}" if scene else "场景信息未知，保留候选"), warnings


VISIBILITY_COLUMNS = {"图片编号", "取景范围", "下装可见度", "鞋区可见度", "主体明细JSON",
                      "提取依据", "待核对", "源记录SHA256", "提取版本"}


def load_visibility(root):
    """Optional derived data never prevents the original CSV search."""
    records, seen, duplicates = {}, set(), set()
    invalid = 0
    try:
        path = safe_path(root, SUPPLEMENT_PATH)
        if not path.is_file():
            return {}, "补充索引未建立；沿用主索引文字检索。"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if not VISIBILITY_COLUMNS <= set(reader.fieldnames or []):
                return {}, "补充索引字段不完整；本次沿用主索引。"
            for row in reader:
                ident = row.get("图片编号", "")
                if ident in seen:
                    duplicates.add(ident)
                    records.pop(ident, None)
                    continue
                seen.add(ident)
                try:
                    people = json.loads(row["主体明细JSON"])
                    if not ident or row["提取版本"] != VISIBILITY_VERSION or not isinstance(people, list):
                        raise ValueError("invalid record")
                    for person in people:
                        if not isinstance(person, dict) or not isinstance(person.get("主体"), str):
                            raise ValueError("invalid subject")
                        if any(person.get(key) is not None and not isinstance(person.get(key), str)
                               for key in ("依据", "待核对")):
                            raise ValueError("invalid evidence")
                        if (person.get("取景范围") not in FRAME_VALUES
                                or person.get("下装可见度") not in LOWER_VALUES
                                or person.get("鞋区可见度") not in SHOE_VALUES):
                            raise ValueError("invalid visibility")
                    if (row["取景范围"] not in FRAME_VALUES or row["下装可见度"] not in LOWER_VALUES
                            or row["鞋区可见度"] not in SHOE_VALUES):
                        raise ValueError("invalid aggregate")
                    row["_subjects"] = people
                    records[ident] = row
                except (ValueError, TypeError, KeyError):
                    invalid += 1
    except (OSError, ValueError, UnicodeError, csv.Error):
        return {}, "补充索引无法读取；本次沿用主索引。"
    for ident in duplicates:
        records.pop(ident, None)
    message = f"补充索引：读取 {len(records)} 条"
    if invalid or duplicates:
        message += f"，忽略无效 {invalid} 条、重复编号 {len(duplicates)} 个"
    return records, message + "；仅使用与当前主记录一致的字段。"


def visibility_rank(visibility, purpose, base, row=None):
    """Rank on a single identified subject; unknown subjects remain candidates."""
    tier, reason, warnings = base
    if purpose == "product" and visibility.get("_review_source"):
        subjects = visibility["_subjects"]
        human_frames = {"全身", "仅上半身", "下半身或鞋区近景", "其他局部"}
        if any(person["取景范围"] in human_frames for person in subjects):
            return max(tier if tier is not None else 3, 3), "看图确认有人，作为产品构图的补充候选", warnings
        if row is not None and subjects and all(person["取景范围"] == "无人" for person in subjects):
            tier, reason, _ = purpose_tier(row, purpose, known_person=False)
            return tier, "看图确认无人；" + reason, warnings
        return base
    if purpose not in ("full-outfit", "shoe-detail"):
        return base
    subjects = visibility["_subjects"]
    if not subjects:
        return base
    ranked = []
    for person in subjects:
        frame, lower, shoe = (person[key] for key in ("取景范围", "下装可见度", "鞋区可见度"))
        if purpose == "full-outfit":
            if (frame == "仅上半身" and lower in ("不可见", "未知")
                    and shoe in ("出框或不可见", "未知")):
                grade = None
            elif frame == "全身" and lower == "可见" and shoe == "双鞋可见":
                grade = 0
            elif frame == "全身" and lower == "可见" and shoe == "鞋可见":
                grade = 1
            elif lower in ("可见", "部分可见") and frame not in ("仅上半身", "矛盾"):
                grade = 2
            else:
                grade = 3
        elif frame == "下半身或鞋区近景" and shoe in ("双鞋可见", "鞋可见"):
            grade = 0
        elif shoe in ("双鞋可见", "鞋可见") or (frame == "下半身或鞋区近景" and shoe == "局部或遮挡"):
            grade = 1
        elif shoe == "局部或遮挡":
            grade = 2
        else:
            grade = 3
        ranked.append((grade, person))
    viable = [(grade, person) for grade, person in ranked if grade is not None]
    if not viable:
        return None, "各主体均明确仅上半身，缺少下装及鞋区可见依据", warnings
    grade, person = min(viable, key=lambda item: item[0])
    label = brief(person["主体"], 28)
    origin = "看图确认" if visibility.get("_review_source") else "补充文字字段"
    reason = f"{origin}／{label}：{person['取景范围']}，下装{person['下装可见度']}，鞋区{person['鞋区可见度']}"
    if len(subjects) > 1:
        warnings = warnings + [f"本次用途分档依据「{label}」；其他人物分别核对"]
    return grade, reason, warnings


def visibility_line(visibility):
    subjects = visibility["_subjects"]
    if len(subjects) == 1:
        person = subjects[0]
        return f"{brief(person['主体'], 24)}／{person['取景范围']}／下装{person['下装可见度']}／鞋区{person['鞋区可见度']}"
    return (f"{len(subjects)} 个主体分别记录；{visibility['取景范围']}／"
            f"下装{visibility['下装可见度']}／鞋区{visibility['鞋区可见度']}")


def safe_path(root, relative):
    """Resolve selected paths, rejecting absolute paths, traversal and escapes."""
    if not relative or "\x00" in relative or ":" in relative:
        raise ValueError("空路径或非法路径")
    win = PureWindowsPath(relative)
    if win.drive or win.root or ".." in win.parts:
        raise ValueError("绝对路径或父目录跳转")
    path = (root / Path(*win.parts)).resolve()
    if not path.is_relative_to(root):
        raise ValueError("路径越出图库")
    return path


def library_root(args):
    raw = args.library_root
    if not raw:
        config = Path(args.config).expanduser()
        if not config.is_file():
            raise ValueError(f"配置不存在：{config}；请配置 photography_library_root 或传 --library-root。")
        try:
            settings = json.loads(config.read_text(encoding="utf-8-sig"))
            raw = settings.get("photography_library_root") if isinstance(settings, dict) else None
        except (OSError, ValueError) as exc:
            raise ValueError(f"配置读取失败：{config}（{exc}）") from exc
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"配置缺少有效 photography_library_root：{config}")
    root = Path(raw).expanduser()
    if not root.is_absolute():
        raise ValueError("photography_library_root / --library-root 必须是绝对路径。")
    root = root.resolve()
    if not root.is_dir():
        raise ValueError(f"图库目录不存在：{root}")
    return root


def parse_groups(values):
    groups = []
    for item in values or []:
        for chunk in clean(item).split():
            group = tuple(dict.fromkeys(x.strip() for x in chunk.split("|") if x.strip()))
            if group and group not in groups:
                groups.append(group)
    return groups


def parser():
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument("--config", default=str(DEFAULT_CONFIG), help="本机 JSON 配置路径")
    result.add_argument("--library-root", help="本次临时覆盖图库根目录，优先于配置")
    result.add_argument("--purpose", choices=PURPOSES, help="检索用途；按编号查看时可省略")
    result.add_argument("--terms", nargs="+", default=[], help="空白分组、| 同义项；组间 OR 召回")
    result.add_argument("--limit", type=int, default=25, help="结果数，1–30，默认 25")
    result.add_argument("--ids", nargs="+", help="精确编号查询，最多 10 个，可用逗号分隔")
    result.add_argument("--without-visibility", action="store_true", help="跳过自动字段和看图确认，仅用主索引对照")
    return result


def run(args):
    if not 1 <= args.limit <= 30:
        raise ValueError("--limit 必须为 1–30。")
    ids = list(dict.fromkeys(x for item in (args.ids or []) for x in re.split(r"[,，\s]+", item) if x))
    if len(ids) > 10:
        raise ValueError("--ids 每次最多 10 个编号。")
    if not ids and not args.purpose:
        raise ValueError("请提供 --purpose，或用 --ids 查看已选编号。")
    groups = parse_groups(args.terms)
    root = library_root(args)
    index = safe_path(root, INDEX_PATH)
    if not index.is_file():
        raise ValueError(f"检索索引不存在：{index}")
    visibility, visibility_status = ({}, "本次仅用主索引。") if args.without_visibility else load_visibility(root)
    reviews, review_status = ({}, "") if args.without_visibility else load_reviews(root)
    visibility_stale = 0
    review_stale = 0
    candidates, seen = [], set()
    excluded = duplicates = 0
    with index.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        required = {"图片编号", "原图", "描述", *FIELDS}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError("索引缺少字段：" + "、".join(sorted(missing)))
        for source in reader:
            row = {key: (clean(value) if key in FIELDS else (value or "").strip())
                   for key, value in source.items() if key}
            identifier = row.get("图片编号", "")
            if not identifier:
                continue
            if identifier in seen:
                duplicates += 1
                continue
            seen.add(identifier)
            if ids and identifier not in ids:
                continue
            confirmed = None
            if identifier in reviews:
                confirmed = review_visibility(root, source, reviews[identifier])
            hits = term_matches(row, groups, confirmed)
            if not ids and groups and not hits:
                continue
            tier, reason, warnings = purpose_tier(row, args.purpose or "scene")
            derived = visibility.get(identifier)
            if derived:
                if derived["源记录SHA256"] == row_fingerprint(source):
                    row["_visibility"] = derived
                else:
                    visibility_stale += 1
            if identifier in reviews:
                if confirmed:
                    row["_visibility"] = confirmed
                    warnings = ["主索引旧线索（以看图确认字段为准）：" + warning for warning in warnings]
                else:
                    review_stale += 1
                    warnings.append("原图状态变化，看图确认待重新核对；本次沿用自动字段/主索引")
            if args.purpose and row.get("_visibility"):
                tier, reason, warnings = visibility_rank(row["_visibility"], args.purpose, (tier, reason, warnings), row)
            if not args.purpose:
                tier, reason = 3, "按编号查看；未指定用途"
            if tier is None:
                if not ids:
                    excluded += 1
                    continue
                tier = 4
                warnings.append("此项在 full-outfit 普通查询中默认排除")
            candidates.append((tier, -len(hits), identifier, row, hits, reason, warnings))
    candidates.sort(key=lambda item: (ids.index(item[2]),) if ids else item[:3])
    selected, invalid = [], []
    for item in candidates:
        try:
            original = safe_path(root, item[3]["原图"])
            if not original.is_file():
                raise ValueError("原图不存在")
            description = item[3]["描述"]
            if description:
                doc = safe_path(root, description)
                if not doc.is_file():
                    item[6].append("索引描述文件不存在")
            else:
                item[6].append("索引未提供描述路径")
            selected.append(item)
        except (OSError, ValueError) as exc:
            invalid.append(f"{item[2]}（{exc}）")
        if len(selected) >= args.limit:
            break
    print(f"图库根目录：{root}")
    print(f"索引：{INDEX_PATH}；用途：{args.purpose or '按编号查看'}")
    print(visibility_status)
    if review_status:
        print(review_status)
    if visibility_stale:
        print(f"本次命中中有 {visibility_stale} 条自动补充记录过期，已忽略；有效看图确认或主索引仍可使用。")
    if review_stale:
        print(f"本次命中中有 {review_stale} 条看图确认过期，已忽略；打开当前原图后再回填。")
    order = "请求编号顺序" if ids else "用途分档 → 命中特征组数 → 编号"
    print(f"顺序：{order}；分类仅作粗线索，允许跨类和待定。")
    print("提醒：文本只能召回候选，不能保证上下装可辨、双脚入镜或鞋履清晰；请逐张看图确认主体与裁切。")
    print(f"返回 {len(selected)} / {len(candidates)} 个文本候选；明确上身裁切排除 {excluded}；重复编号忽略 {duplicates}。")
    for tier, negative_count, identifier, row, hits, reason, warnings in selected:
        print(f"\n编号：{identifier}  [用途档 {tier}；命中 {-negative_count} 组；粗类：{row['候选主类'] or '待定'}]")
        print(f"原图：{row['原图']}\n描述：{row['描述'] or '未知'}")
        print(f"摘要：{brief(row['检索摘要'], 90) or '未知'}")
        hit_text = "； ".join(hits[:3]) if hits else "按用途/编号召回；未限制文字特征"
        print("命中依据：" + brief(hit_text, 120))
        print(f"用途线索：{brief(reason, 90)}")
        if row.get("_visibility"):
            print("可见度：" + visibility_line(row["_visibility"]))
            if row["_visibility"].get("_review_source"):
                print("确认来源：" + row["_visibility"]["_review_source"] + "；" + row["_visibility"]["_confirmed_at"])
        if warnings:
            print("待看图：" + "；".join(warnings))
        if ids:
            derived = row.get("_visibility")
            if derived:
                for person in derived["_subjects"]:
                    print(f"主体 {brief(person['主体'], 32)}：{person['取景范围']}；下装{person['下装可见度']}；鞋区{person['鞋区可见度']}")
                    if person.get("依据"):
                        print("字段依据：" + brief(person["依据"], 160))
                    if person.get("待核对"):
                        print("字段待核对：" + brief(person["待核对"], 140))
            for field in ("场景与摄影", "人物与鞋区", "产品摆位", "可借用项"):
                print(f"{field}：{brief(row[field], 360) or '未知'}")
            sources = [value.strip() for value in row.get("Pin 来源", "").split("|") if value.strip()]
            print("Pin 来源：" + (" | ".join(sources[:2]) if sources else "未知"))
    if ids:
        missing_ids = [identifier for identifier in ids if identifier not in seen]
        if missing_ids:
            print("\n索引未找到编号：" + "、".join(missing_ids))
    if invalid:
        print("\n候选路径无效/越界，已跳过：" + "、".join(invalid))
    if args.terms and not groups:
        print("\n所给词仅含被忽略的连续照片/连续摄影标签，已按用途检索。")
    return 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        return run(parser().parse_args())
    except (OSError, ValueError, csv.Error) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
