"""Calculate a page and exact-aspect request sizes. No network calls."""
import argparse
import json
import re
from fractions import Fraction
from itertools import accumulate
from math import gcd, isqrt


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return number


def section(value):
    match = re.fullmatch(r"([1-9][0-9]*)(?:[xX×]([1-9][0-9]*))?", value)
    if not match:
        raise argparse.ArgumentTypeError("使用单屏高度或高度x屏数，例如 600x4")
    return int(match[1]), int(match[2] or 1)


def page_sizes(width, sections, multiple, max_width=None, max_height=None, max_pixels=None):
    boundaries = [0, *accumulate(height for height, count in sections for _ in range(count))]
    height = boundaries[-1]
    divisor = gcd(width, height)
    ratio_w, ratio_h = width // divisor, height // divisor
    # The reduced ratio has coprime sides, so a valid common scale is a multiple of the grid.
    unit_w, unit_h = ratio_w * multiple, ratio_h * multiple
    lower, remainder = divmod(divisor, multiple)
    limits = []
    if max_width is not None:
        limits.append(max_width // unit_w)
    if max_height is not None:
        limits.append(max_height // unit_h)
    if max_pixels is not None:
        limits.append(isqrt(max_pixels // (unit_w * unit_h)))
    limit = min(limits) if limits else lower + 1

    scales = []
    smaller = min(lower, limit)
    if smaller > 0:
        scales.append(smaller)
    if remainder and lower + 1 <= limit:
        scales.append(lower + 1)

    options = []
    for scale in scales:
        native_w, native_h = unit_w * scale, unit_h * scale
        positions = [Fraction(y * native_h, height) for y in boundaries]
        options.append({
            "size": [native_w, native_h],
            "to_target_factor": str(Fraction(width, native_w)),
            "screen_edges_y": [round(y) for y in positions],
            "screen_edges_rounded": any(y.denominator != 1 for y in positions),
        })
    return {
        "target": [width, height],
        "ratio": f"{ratio_w}:{ratio_h}",
        "target_screen_edges_y": boundaries,
        "arithmetic_options": options,
    }


def main():
    parser = argparse.ArgumentParser(description="计算已确认的等宽分屏和同比例原生候选尺寸。只检验所给算术限制。")
    parser.add_argument("width", type=positive)
    parser.add_argument("sections", type=section, nargs="+", metavar="HEIGHT[xCOUNT]")
    parser.add_argument("--multiple", type=positive, default=1, help="已核实的宽高步长")
    parser.add_argument("--max-width", type=positive)
    parser.add_argument("--max-height", type=positive)
    parser.add_argument("--max-pixels", type=positive)
    args = parser.parse_args()
    result = page_sizes(args.width, args.sections, args.multiple, args.max_width,
                        args.max_height, args.max_pixels)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
